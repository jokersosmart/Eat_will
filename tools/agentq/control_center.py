"""Read-only Agent Control Center local server & standalone HTML view (018 T001).

Provides a read-only Git Graph home view alongside the existing board without modifying
``cli.py``, ``engine.py``, ``store.py``, ``git_ops.py``, ``mfmt/``, or governance state.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from datetime import datetime, timezone
import html
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import socket
import tarfile
import threading
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from tools.agentq.commit_graph import (
    UNKNOWN,
    GitReadOnlyError,
    build_card_preview,
    build_commit_graph,
    compute_merge_base_sha,
    get_side_by_side_diff,
    list_worktree_dirty_status,
    reconcile_card_and_node,
    resolve_card_merge_base,
    resolve_governance_ref,
    run_git_readonly_bytes,
    validate_git_ref,
)

_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
GovernanceLoader = Callable[[], tuple[str, list[dict[str, Any]]]]
_CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "connect-src 'self'; img-src 'self' data:"
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _safe_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _safe_json_for_script(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, ensure_ascii=False)
    return (
        raw.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _esc(value: Any) -> str:
    return html.escape(str(value if value is not None else UNKNOWN), quote=True)


def _format_ahead_behind(ahead: Any, behind: Any) -> str:
    if ahead is None and behind is None:
        return UNKNOWN
    a = "?" if ahead is None else str(ahead)
    b = "?" if behind is None else str(behind)
    return f"+{a}/-{b}"


def _load_governance_cards(
    repo: Path,
    governance_ref: str,
    remote: str,
) -> tuple[str, str, list[dict[str, Any]]]:
    gov_source, gov_sha = resolve_governance_ref(repo, governance_ref, remote)
    if not gov_sha or not gov_source:
        raise GitReadOnlyError(f"Governance ref not found: {governance_ref}")

    tar_bytes = run_git_readonly_bytes(repo, "archive", "--format=tar", gov_sha, "cards")
    cards: list[dict[str, Any]] = []
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:*") as tf:
        for member in tf.getmembers():
            if not member.isfile() or not member.name.endswith(".json"):
                continue
            extracted = tf.extractfile(member)
            if extracted is None:
                continue
            data = json.loads(extracted.read().decode("utf-8"))
            if isinstance(data, dict) and data.get("id"):
                cards.append(data)
    cards.sort(key=lambda c: (-_safe_int(c.get("bounty")), str(c.get("id") or "")))
    return gov_sha, gov_source, cards


class ControlCenterStore:
    """Thread-safe read-only snapshot cache with pinned governance SHA & stale fallback."""

    def __init__(
        self,
        repo: Path,
        *,
        main_ref: str = "main",
        governance_ref: str = "governance",
        remote: str = "origin",
        limit: int = 200,
        governance_loader: GovernanceLoader | None = None,
    ) -> None:
        self.repo = Path(repo)
        self.main_ref = validate_git_ref(main_ref)
        self.governance_ref = validate_git_ref(governance_ref)
        self.remote = validate_git_ref(remote)
        self.limit = max(1, min(int(limit), 1000))
        self._governance_loader: GovernanceLoader | None = governance_loader
        self._lock = threading.RLock()
        self._gov_sha: str | None = None
        self._gov_source: str | None = None
        self._cards: list[dict[str, Any]] = []
        self._synced_at: str | None = None
        self._stale: bool = False
        self._stale_reason: str | None = None
        self._worktrees: list[dict[str, Any]] = []
        self._worktrees_stale: bool = False

    def _refresh_locked(self) -> None:
        try:
            if self._governance_loader is not None:
                gov_sha, cards = self._governance_loader()
                gov_source = "injected"
            else:
                gov_sha, gov_source, cards = _load_governance_cards(self.repo, self.governance_ref, self.remote)
            self._gov_sha = gov_sha
            self._gov_source = gov_source
            self._cards = cards
            self._synced_at = _utc_now_iso()
            self._stale = False
            self._stale_reason = None
        except Exception as exc:  # noqa: BLE001 — preserve last good snapshot on any read error
            self._stale = True
            self._stale_reason = str(exc)
        self._read_worktrees_locked()

    def _read_worktrees_locked(self) -> None:
        try:
            self._worktrees = list_worktree_dirty_status(self.repo)
            self._worktrees_stale = False
        except GitReadOnlyError:
            self._worktrees_stale = True

    def _board_moved_locked(self) -> bool:
        """True when the cached cards are not those of the local governance ref any more.

        Only the ref is read, so an ordinary reload stays cheap and never fetches.
        """
        if self._gov_sha is None or self._stale:
            return True
        if self._governance_loader is not None:
            return False
        try:
            _, sha = resolve_governance_ref(self.repo, self.governance_ref, self.remote)
        except GitReadOnlyError:
            return True
        return sha != self._gov_sha

    def _build_ref_to_node(self, nodes: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """Map branch names to nodes: local refs first, then preferred remote, then other remotes."""
        ref_to_node: dict[str, dict[str, Any]] = {}
        for node in nodes:
            for label in node["local_refs"]:
                ref_to_node.setdefault(label, node)
        preferred_prefix = f"{self.remote}/"
        for want_preferred in (True, False):
            for node in nodes:
                for label in sorted(node["remote_refs"]):
                    if label.startswith(preferred_prefix) != want_preferred:
                        continue
                    short = label.split("/", 1)[-1] if "/" in label else label
                    ref_to_node.setdefault(label, node)
                    ref_to_node.setdefault(short, node)
        return ref_to_node

    def snapshot(
        self,
        *,
        scope: str = "main",
        search: str | None = None,
        refresh: bool = False,
    ) -> dict[str, Any]:
        if scope not in ("main", "governance"):
            raise ValueError(f"Unsupported scope: {scope!r}")
        with self._lock:
            if refresh or self._board_moved_locked():
                self._refresh_locked()
            else:
                self._read_worktrees_locked()  # files change without any commit
            gov_sha = self._gov_sha
            gov_source = self._gov_source
            cards = list(self._cards)
            synced_at = self._synced_at or UNKNOWN
            stale = self._stale
            stale_reason = self._stale_reason
            worktrees = list(self._worktrees)
            worktrees_stale = self._worktrees_stale

        # Build unfiltered graph first to resolve card-to-SHA bindings for card-ID search.
        base_graph = build_commit_graph(
            self.repo,
            scope=scope,
            main_ref=self.main_ref,
            governance_ref=self.governance_ref,
            remote=self.remote,
            limit=self.limit,
            search=None,
        )
        ref_to_node = self._build_ref_to_node(base_graph["nodes"])
        wt_by_branch = {w["branch"]: w["path"] for w in worktrees if w.get("branch") and w["branch"] != UNKNOWN}

        by_card: dict[str, dict[str, Any]] = {}
        by_sha: dict[str, list[str]] = {}
        ab_by_card: dict[str, dict[str, int | None]] = {}
        for card in cards:
            cid = str(card["id"])
            branch = str(card.get("branch") or "")
            node = ref_to_node.get(branch) if branch else None
            if card.get("status") == "draft":
                compare_base: str | None = "未量測"
            else:
                main_r, br_r, _ = resolve_card_merge_base(
                    self.repo, branch, main_ref=self.main_ref, remote=self.remote
                )
                compare_base = compute_merge_base_sha(self.repo, main_r, br_r)
            linked = reconcile_card_and_node(
                card,
                node,
                worktree=wt_by_branch.get(branch),
                compare_base=compare_base,
            )
            by_card[cid] = linked
            ab_by_card[cid] = {
                "ahead": node.get("ahead") if node is not None else None,
                "behind": node.get("behind") if node is not None else None,
            }
            if node is not None:
                by_sha.setdefault(node["sha"], []).append(cid)

        if search and str(search).strip():
            graph = build_commit_graph(
                self.repo,
                scope=scope,
                main_ref=self.main_ref,
                governance_ref=self.governance_ref,
                remote=self.remote,
                limit=self.limit,
                search=search,
                card_ids_by_sha=by_sha,
            )
        else:
            graph = base_graph

        graph_source = graph.get("source_ref") or UNKNOWN
        if scope == "main":
            main_source = graph_source
        else:
            resolved_main, _, _ = resolve_card_merge_base(
                self.repo, "", main_ref=self.main_ref, remote=self.remote
            )
            main_source = resolved_main or UNKNOWN

        return {
            "readonly": True,
            "scope": scope,
            "search": str(search or ""),
            "governance_sha": gov_sha or UNKNOWN,
            "governance_source": gov_source or UNKNOWN,
            "graph_source": graph_source,
            "main_source": main_source,
            "synced_at": synced_at,
            "stale": stale,
            "stale_reason": stale_reason,
            "worktrees_stale": worktrees_stale,
            "card_count": len(cards),
            "cards": cards,
            "worktrees": worktrees,
            "graph": graph,
            "by_card": by_card,
            "ahead_behind_by_card": ab_by_card,
            "by_sha": by_sha,
        }

    def card_detail(self, card_id: str, *, refresh: bool = False) -> dict[str, Any] | None:
        with self._lock:
            if refresh or self._board_moved_locked():
                self._refresh_locked()
            card = next((c for c in self._cards if str(c.get("id")) == card_id), None)
            gov_sha = self._gov_sha
            worktrees = list(self._worktrees)
        if card is None:
            return None
        return build_card_preview(
            self.repo,
            card,
            main_ref=self.main_ref,
            remote=self.remote,
            governance_sha=gov_sha,
            worktrees=worktrees,
        )


def _render_svg_graph(graph: dict[str, Any], by_sha: dict[str, list[str]]) -> str:
    nodes = graph.get("nodes") or []
    edges = graph.get("edges") or []
    lane_w = 24
    row_h = 34
    pad_x = 24
    pad_y = 22
    lane_count = max(1, int(graph.get("lane_count") or 1))
    svg_w = max(680, pad_x * 2 + lane_count * lane_w + 520)
    svg_h = max(160, pad_y * 2 + max(1, len(nodes)) * row_h)
    palette = ("#38bdf8", "#a78bfa", "#34d399", "#fbbf24", "#fb7185", "#60a5fa")

    parts: list[str] = [
        f'<svg id="cc-svg" xmlns="http://www.w3.org/2000/svg" width="{svg_w}" height="{svg_h}" '
        f'viewBox="0 0 {svg_w} {svg_h}" role="img" aria-label="Git commit graph">'
    ]
    for edge in edges:
        x1 = pad_x + int(edge["from_lane"]) * lane_w
        y1 = pad_y + int(edge["from_row"]) * row_h
        x2 = pad_x + int(edge["to_lane"]) * lane_w
        y2 = pad_y + int(edge["to_row"]) * row_h
        color = palette[int(edge["to_lane"]) % len(palette)]
        dash = ' stroke-dasharray="4 3"' if edge.get("kind") == "merge-parent" else ""
        mid_y = (y1 + y2) / 2
        parts.append(
            f'<path d="M {x1} {y1} C {x1} {mid_y:.1f}, {x2} {mid_y:.1f}, {x2} {y2}" '
            f'fill="none" stroke="{color}" stroke-width="2"{dash} opacity="0.85"/>'
        )
    text_x = pad_x + lane_count * lane_w + 18
    for node in nodes:
        sha = str(node["sha"])
        cx = pad_x + int(node["lane"]) * lane_w
        cy = pad_y + int(node["row"]) * row_h
        color = palette[int(node["lane"]) % len(palette)]
        card_ids = by_sha.get(sha, [])
        refs = (
            [f"[L]{r}" for r in node.get("local_refs", [])]
            + [f"[R]{r}" for r in node.get("remote_refs", [])]
            + [f"[T]{t}" for t in node.get("tags", [])]
        )
        ab = _format_ahead_behind(node.get("ahead"), node.get("behind"))
        ab_suffix = f" ({ab})" if graph.get("scope") == "main" and ab != UNKNOWN else ""
        label = f"{node['short_sha']}{ab_suffix}  {node['subject']}"
        if refs:
            label = f"{node['short_sha']}{ab_suffix} ({', '.join(refs)})  {node['subject']}"
        if card_ids:
            label = f"{label}  [{', '.join(card_ids)}]"
        parts.append(
            f'<g class="cc-node" data-sha="{_esc(sha)}" data-cards="{_esc("|".join(card_ids))}">'
            f'<circle cx="{cx}" cy="{cy}" r="6" fill="{color}" stroke="#0f172a" stroke-width="2"/>'
            f'<text x="{text_x}" y="{cy + 4}" fill="#e2e8f0" font-size="12" font-family="ui-monospace,Consolas,monospace">'
            f"{_esc(label)}</text></g>"
        )
    parts.append("</svg>")
    return "".join(parts)


def render_control_center_html(snapshot: dict[str, Any]) -> str:
    """Render a self-contained, XSS-safe read-only HTML Control Center page."""
    scope = str(snapshot.get("scope") or "main")
    search_val = str(snapshot.get("search") or "")
    stale = bool(snapshot.get("stale"))
    stale_banner = ""
    if stale:
        stale_banner = (
            f'<div class="banner stale">治理資料已過期（保留上次成功快照 {_esc(snapshot.get("governance_sha"))}）：'
            f'{_esc(snapshot.get("stale_reason"))}</div>'
        )
    svg_markup = _render_svg_graph(snapshot.get("graph") or {}, snapshot.get("by_sha") or {})
    ab_map = snapshot.get("ahead_behind_by_card") or {}
    card_rows = []
    for card in snapshot.get("cards") or []:
        cid = str(card.get("id") or UNKNOWN)
        ab = ab_map.get(cid) or {}
        ab_text = _format_ahead_behind(ab.get("ahead"), ab.get("behind"))
        card_rows.append(
            f'<tr class="cc-card-row" data-card-id="{_esc(cid)}">'
            f"<td>{_esc(cid)}</td>"
            f"<td>{_esc(card.get('status'))}</td>"
            f"<td>{_esc(ab_text)}</td>"
            f"<td>{_esc(card.get('owner') or UNKNOWN)}</td>"
            f"<td>{_esc(card.get('branch') or UNKNOWN)}</td>"
            f"<td>{_esc(card.get('title') or UNKNOWN)}</td>"
            "</tr>"
        )
    wt_items = []
    for wt in snapshot.get("worktrees") or []:
        dirty_files = wt.get("dirty_files") or []
        err = wt.get("status_error")
        err_html = f' <span class="badge-oos">讀取錯誤：{_esc(err)}</span>' if err else ""
        files_html = ""
        if dirty_files:
            shown = dirty_files[:8]
            li_paths = "".join(
                f"<li><code>{_esc(f.get('status'))}</code> {_esc(f.get('path'))}</li>" for f in shown
            )
            more = f"<li>… 另 {len(dirty_files) - len(shown)} 筆</li>" if len(dirty_files) > len(shown) else ""
            files_html = f'<ul class="wt-files">{li_paths}{more}</ul>'
        wt_items.append(
            f"<li><strong>{_esc(wt.get('card_id'))}</strong> · {_esc(wt.get('branch'))} · "
            f"未提交：{int(wt.get('dirty_count') or 0)}（作者：{_esc(wt.get('author') or UNKNOWN)}）"
            f"{err_html}{files_html}</li>"
        )
    wt_stale = '<p class="meta">工作樹清單讀取失敗，暫留上次快照。</p>' if snapshot.get("worktrees_stale") else ""
    embedded_json = _safe_json_for_script(snapshot)
    return f"""<!doctype html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8">
<title>Agent 指揮中心（唯讀 T001）</title>
<style>
  body {{ margin:0; font-family:system-ui,-apple-system,sans-serif; background:#0b1120; color:#e2e8f0; }}
  header {{ display:flex; flex-wrap:wrap; gap:10px; align-items:center; padding:10px 16px; background:#111827; border-bottom:1px solid #334155; }}
  button, input {{ background:#1e293b; color:#e2e8f0; border:1px solid #475569; border-radius:6px; padding:5px 10px; }}
  button.active {{ background:#0284c7; border-color:#38bdf8; }}
  .banner.stale {{ background:#7c2d12; color:#ffedd5; padding:8px 16px; font-size:13px; }}
  .layout {{ display:grid; grid-template-columns:280px 1fr 420px; gap:12px; padding:12px; min-height:60vh; }}
  .panel {{ background:#111827; border:1px solid #334155; border-radius:8px; padding:12px; overflow:auto; }}
  #cc-graph-wrap {{ overflow:auto; cursor:grab; max-height:62vh; }}
  table {{ width:100%; border-collapse:collapse; font-size:12px; }}
  th, td {{ border-bottom:1px solid #1e293b; padding:6px 8px; text-align:left; }}
  tr.cc-card-row {{ cursor:pointer; }}
  tr.cc-card-row.selected {{ background:#1e3a5f; }}
  g.cc-node.selected text {{ fill:#38bdf8; font-weight:600; }}
  .wt-files {{ font-size:11px; color:#cbd5e1; margin:4px 0 8px 16px; padding:0; }}
  .bottom {{ padding:0 12px 16px; }}
  .meta {{ font-size:12px; color:#94a3b8; }}
  .diff-row-replace {{ background:#3b2f1e; }}
  .diff-row-delete {{ background:#3f1d2e; }}
  .diff-row-insert {{ background:#133529; }}
  .badge-oos {{ background:#991b1b; color:#fee2e2; padding:1px 6px; border-radius:4px; font-size:11px; }}
  .card-pick {{ margin:2px 4px 2px 0; font-size:11px; }}
</style>
</head>
<body>
<header>
  <strong>Agent 指揮中心（唯讀）</strong>
  <button type="button" data-scope="main" class="{'active' if scope == 'main' else ''}">主線</button>
  <button type="button" data-scope="governance" class="{'active' if scope == 'governance' else ''}">治理</button>
  <input id="cc-search" type="search" value="{_esc(search_val)}" placeholder="搜尋 SHA / 分支 / 訊息 / 卡號">
  <button type="button" id="cc-zoom-in">放大</button>
  <button type="button" id="cc-zoom-out">縮小</button>
  <button type="button" id="cc-zoom-reset">重設</button>
  <span class="meta">圖來源：{_esc(snapshot.get('graph_source'))} · 主線來源：{_esc(snapshot.get('main_source'))} · 治理來源：{_esc(snapshot.get('governance_source'))} · 治理 SHA：{_esc(snapshot.get('governance_sha'))} · 看板讀取時間（本機）：{_esc(snapshot.get('synced_at'))}</span>
</header>
{stale_banner}
<main class="layout">
  <aside class="panel">
    <h3>工作樹與未提交</h3>
    {wt_stale}
    <ul id="cc-worktrees">{''.join(wt_items) or '<li>未知</li>'}</ul>
    <p class="meta">無回報之 Session／心跳／額度一律標示「{UNKNOWN}」，不臆測作者。</p>
  </aside>
  <section class="panel" id="cc-graph-wrap">
    {svg_markup}
  </section>
  <aside class="panel" id="cc-detail">
    <h3>卡片／節點詳情</h3>
    <p class="meta">點選圖上節點或下方工單列，雙向對照實際差異或草稿預期影響。</p>
  </aside>
</main>
<section class="bottom">
  <div class="panel">
    <h3>工單清單（{_esc(snapshot.get('card_count'))}）</h3>
    <table>
      <thead><tr><th>卡號</th><th>狀態</th><th>領先/落後</th><th>Owner</th><th>分支</th><th>標題</th></tr></thead>
      <tbody id="cc-cards">{''.join(card_rows)}</tbody>
    </table>
  </div>
</section>
<script id="cc-data" type="application/json">{embedded_json}</script>
<script>
(() => {{
  const snap = JSON.parse(document.getElementById("cc-data").textContent);
  const isFileMode = window.location.protocol === "file:";
  let zoom = 1;
  let activeReq = 0;
  const wrap = document.getElementById("cc-graph-wrap");
  const detail = document.getElementById("cc-detail");
  const applyZoom = () => {{
    const svg = document.getElementById("cc-svg");
    if (svg) svg.style.transform = `scale(${{zoom}})`, svg.style.transformOrigin = "0 0";
  }};
  const el = (tag, text, cls) => {{
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined) n.textContent = String(text);
    return n;
  }};
  const appendList = (title, items) => {{
    detail.appendChild(el("h4", title));
    if (!items || !items.length) {{
      detail.appendChild(el("p", "無", "meta"));
      return;
    }}
    const ul = document.createElement("ul");
    items.forEach(item => ul.appendChild(el("li", item)));
    detail.appendChild(ul);
  }};
  const showNodeSummary = (sha) => {{
    activeReq += 1;
    document.querySelectorAll(".cc-card-row").forEach(r => r.classList.remove("selected"));
    document.querySelectorAll(".cc-node").forEach(g => g.classList.toggle("selected", g.dataset.sha === sha));
    const node = (snap.graph.nodes || []).find(n => n.sha === sha);
    detail.textContent = "";
    if (!node) {{
      detail.appendChild(el("p", "找不到節點資料（未知）", "meta"));
      return;
    }}
    detail.appendChild(el("h3", node.short_sha));
    detail.appendChild(el("p", `完整 SHA：${{node.sha}}`, "meta"));
    detail.appendChild(el("p", `訊息：${{node.subject}}`));
    detail.appendChild(el("p", `作者：${{node.author}} · 時間：${{node.authored_at}}`, "meta"));
    detail.appendChild(el("p", `本地分支：${{(node.local_refs || []).join(", ") || "無"}} · 遠端：${{(node.remote_refs || []).join(", ") || "無"}} · Tag：${{(node.tags || []).join(", ") || "無"}}`, "meta"));
  }};
  const selectCard = async (cardId, siblingIds) => {{
    const reqId = ++activeReq;
    document.querySelectorAll(".cc-card-row").forEach(r => r.classList.toggle("selected", r.dataset.cardId === cardId));
    document.querySelectorAll(".cc-node").forEach(g => g.classList.toggle("selected", (g.dataset.cards || "").split("|").includes(cardId)));
    detail.textContent = "";
    if (siblingIds && siblingIds.length > 1) {{
      const bar = el("p", "此節點關聯多卡：", "meta");
      siblingIds.forEach(id => {{
        const btn = el("button", id, id === cardId ? "card-pick active" : "card-pick");
        btn.type = "button";
        btn.addEventListener("click", () => selectCard(id, siblingIds));
        bar.appendChild(btn);
      }});
      detail.appendChild(bar);
    }}
    detail.appendChild(el("h3", cardId));
    let d = null;
    let httpErr = null;
    if (!isFileMode) {{
      try {{
        const resp = await fetch(`/api/card/${{encodeURIComponent(cardId)}}`);
        if (resp.ok) {{
          d = await resp.json();
        }} else {{
          httpErr = `${{resp.status}}`;
        }}
      }} catch (_err) {{
        d = null;
      }}
    }}
    if (reqId !== activeReq) return;
    if (httpErr) {{
      detail.appendChild(el("p", `載入卡片失敗（HTTP ${{httpErr}}）`, "meta"));
      return;
    }}
    if (!d) {{
      const fallback = (snap.by_card || {{}})[cardId];
      if (!fallback) {{
        detail.appendChild(el("p", "找不到卡片資料（未知）", "meta"));
        return;
      }}
      detail.appendChild(el("p", "離線模式：僅顯示快照摘要，差異需透過本機伺服器載入", "meta"));
      detail.appendChild(el("p", `狀態：${{fallback.status}} · Owner：${{fallback.owner}} · Session：${{fallback.session}}`, "meta"));
      detail.appendChild(el("p", `工作樹：${{fallback.worktree}} · 比較基準：${{fallback.compare_base}}`, "meta"));
      return;
    }}
    detail.appendChild(el("p", `模式：${{d.mode}} · 狀態：${{d.status}} · 風險：${{d.risk_level}}（${{d.risk_reason}}）`, "meta"));
    detail.appendChild(el("p", `Owner：${{d.owner}} · Session：${{d.session}} · 工作樹：${{d.worktree}}`, "meta"));
    detail.appendChild(el("p", `比較基準：${{d.compare_base}} · 治理 SHA：${{d.governance_sha}}`, "meta"));
    if (d.mode === "expected") {{
      const imp = d.expected_impact || {{}};
      detail.appendChild(el("h4", "草稿預期影響（尚未量測）"));
      detail.appendChild(el("p", `核准後狀態：${{imp.post_approve_state || "open"}}`));
      detail.appendChild(el("p", `申報路徑：${{(imp.touches || []).join(", ") || "未知"}}`));
      detail.appendChild(el("p", `依賴卡片：${{(imp.depends_on || []).join(", ") || "無"}}`));
      detail.appendChild(el("p", `驗收指令：${{imp.accept || "未知"}}`));
      if (imp.summary) detail.appendChild(el("p", `摘要：${{imp.summary}}`));
      appendList("Git 事實", (d.evidence || {{}}).git_facts);
      appendList("已量測證據", (d.evidence || {{}}).measured);
      appendList("未知／未量測", (d.evidence || {{}}).unknown);
      return;
    }}
    const mii = d.main_integration_impact || {{}};
    detail.appendChild(el("h4", "相對主線整合影響"));
    detail.appendChild(el("p", `分支領先：${{mii.branch_ahead ?? "未知"}} · 主線領先：${{mii.main_ahead ?? "未知"}}`, "meta"));
    detail.appendChild(el("p", `共同異動檔：${{(mii.overlapping_files || []).join(", ") || "無"}}`, "meta"));
    const oos = d.out_of_scope_files || [];
    if (oos.length) {{
      const p = el("p", "超界檔案：");
      oos.forEach(f => {{ p.appendChild(el("span", f, "badge-oos")); p.appendChild(document.createTextNode(" ")); }});
      detail.appendChild(p);
    }}
    const ev = d.evidence || {{}};
    appendList("Git 事實", ev.git_facts);
    appendList("已量測證據", ev.measured);
    appendList("未知／待補", ev.unknown);
    const diffs = d.side_by_side_diffs || {{}};
    const serverTrunc = new Set(d.truncated_files || []);
    Object.keys(diffs).forEach(file => {{
      detail.appendChild(el("h4", file));
      const allRows = diffs[file] || [];
      if (allRows.length > 80 || serverTrunc.has(file)) {{
        detail.appendChild(el("p", "Diff 已截斷顯示（最多 80 列／伺服器上限 400 列）", "meta"));
      }}
      const t = document.createElement("table");
      allRows.slice(0, 80).forEach(row => {{
        const tr = el("tr", undefined, `diff-row-${{row.kind}}`);
        tr.appendChild(el("td", row.left_line ?? ""));
        tr.appendChild(el("td", row.left_text ?? ""));
        tr.appendChild(el("td", row.right_line ?? ""));
        tr.appendChild(el("td", row.right_text ?? ""));
        t.appendChild(tr);
      }});
      detail.appendChild(t);
    }});
  }};
  document.querySelectorAll(".cc-card-row").forEach(row => row.addEventListener("click", () => selectCard(row.dataset.cardId)));
  document.querySelectorAll(".cc-node").forEach(g => g.addEventListener("click", () => {{
    const ids = (g.dataset.cards || "").split("|").filter(Boolean);
    if (ids.length) selectCard(ids[0], ids);
    else showNodeSummary(g.dataset.sha);
  }}));
  const navigate = (scope, q) => {{
    if (isFileMode) {{
      detail.textContent = "";
      detail.appendChild(el("p", "離線 HTML 快照不支援切換範圍或重查，請啟動本機唯讀伺服器檢視。", "meta"));
      return;
    }}
    window.location.href = `/?scope=${{encodeURIComponent(scope)}}&q=${{encodeURIComponent(q)}}`;
  }};
  document.querySelectorAll("button[data-scope]").forEach(btn => btn.addEventListener("click", () => {{
    navigate(btn.dataset.scope, document.getElementById("cc-search").value);
  }}));
  document.getElementById("cc-search").addEventListener("keydown", ev => {{
    if (ev.key === "Enter") navigate(snap.scope, ev.currentTarget.value);
  }});
  document.getElementById("cc-zoom-in").addEventListener("click", () => {{ zoom = Math.min(2.5, zoom + 0.15); applyZoom(); }});
  document.getElementById("cc-zoom-out").addEventListener("click", () => {{ zoom = Math.max(0.4, zoom - 0.15); applyZoom(); }});
  document.getElementById("cc-zoom-reset").addEventListener("click", () => {{ zoom = 1; applyZoom(); }});
  let dragging = false, startX = 0, startY = 0, scrollL = 0, scrollT = 0;
  wrap.addEventListener("mousedown", e => {{ dragging = true; startX = e.clientX; startY = e.clientY; scrollL = wrap.scrollLeft; scrollT = wrap.scrollTop; }});
  window.addEventListener("mouseup", () => {{ dragging = false; }});
  window.addEventListener("mousemove", e => {{ if (!dragging) return; wrap.scrollLeft = scrollL - (e.clientX - startX); wrap.scrollTop = scrollT - (e.clientY - startY); }});
}})();
</script>
</body>
</html>
"""


def create_server(
    repo: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    main_ref: str = "main",
    governance_ref: str = "governance",
    remote: str = "origin",
    limit: int = 200,
    store: ControlCenterStore | None = None,
) -> ThreadingHTTPServer:
    """Create a read-only local HTTP server for the 018 T001 Control Center view.

    It shows local paths and uncommitted file names, so it listens on this computer only and
    answers only requests addressed to this computer (a web page elsewhere cannot read it).
    """
    if host not in _LOOPBACK_HOSTS:
        raise ValueError(f"The Control Center listens on this computer only, not on {host!r}")
    active_store = store or ControlCenterStore(
        repo,
        main_ref=main_ref,
        governance_ref=governance_ref,
        remote=remote,
        limit=limit,
    )

    class _Handler(BaseHTTPRequestHandler):
        def _common_headers(self) -> None:
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", _CSP)

        def _send_json(
            self,
            code: int,
            payload: dict[str, Any],
            *,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self._common_headers()
            for key, val in (extra_headers or {}).items():
                self.send_header(key, val)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _send_html(self, code: int, content: str) -> None:
            body = content.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self._common_headers()
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _reject_mutation(self) -> None:
            self._send_json(
                HTTPStatus.METHOD_NOT_ALLOWED,
                {"error": "readonly server: mutations are disabled"},
                extra_headers={"Allow": "GET, HEAD"},
            )

        def _addressed_to_this_computer(self) -> bool:
            try:
                name = (urlparse(f"//{self.headers.get('Host') or ''}").hostname or "").lower()
            except ValueError:  # such as an opening bracket without the closing one
                name = ""
            if name in _LOOPBACK_HOSTS:
                return True
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "this page answers only this computer"})
            return False

        do_POST = _reject_mutation
        do_PUT = _reject_mutation
        do_PATCH = _reject_mutation
        do_DELETE = _reject_mutation

        def do_HEAD(self) -> None:  # noqa: N802
            self.do_GET()

        def do_GET(self) -> None:  # noqa: N802
            if not self._addressed_to_this_computer():
                return
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            if path == "/health":
                self._send_json(HTTPStatus.OK, {"ok": True, "readonly": True})
                return
            if path == "/":
                scope = (qs.get("scope") or ["main"])[0]
                q = (qs.get("q") or [None])[0]
                refresh = (qs.get("refresh") or ["0"])[0] == "1"
                try:
                    snap = active_store.snapshot(scope=scope, search=q, refresh=refresh)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except GitReadOnlyError as exc:
                    self._send_json(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
                    return
                self._send_html(HTTPStatus.OK, render_control_center_html(snap))
                return
            if path == "/api/snapshot":
                scope = (qs.get("scope") or ["main"])[0]
                q = (qs.get("q") or [None])[0]
                refresh = (qs.get("refresh") or ["0"])[0] == "1"
                try:
                    snap = active_store.snapshot(scope=scope, search=q, refresh=refresh)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except GitReadOnlyError as exc:
                    self._send_json(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, snap)
                return
            if path.startswith("/api/card/"):
                card_id = unquote(path[len("/api/card/") :]).strip()
                if not card_id or "/" in card_id or "\\" in card_id or ".." in card_id:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid card id"})
                    return
                refresh = (qs.get("refresh") or ["0"])[0] == "1"
                try:
                    detail = active_store.card_detail(card_id, refresh=refresh)
                except GitReadOnlyError as exc:
                    self._send_json(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
                    return
                if detail is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"card not found: {card_id}"})
                    return
                self._send_json(HTTPStatus.OK, detail)
                return
            if path == "/api/diff":
                base_ref = (qs.get("base") or [""])[0]
                head_ref = (qs.get("head") or [""])[0]
                rel_path = (qs.get("path") or [None])[0]
                try:
                    payload = get_side_by_side_diff(
                        active_store.repo,
                        base_ref=base_ref,
                        head_ref=head_ref,
                        rel_path=rel_path,
                    )
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except GitReadOnlyError as exc:
                    self._send_json(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, payload)
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"unknown path: {path}"})

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    class _Server(ThreadingHTTPServer):
        address_family = socket.AF_INET6 if ":" in host else socket.AF_INET

    server = _Server((host, port), _Handler)
    server.daemon_threads = True
    return server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only Agent Control Center (018 T001)")
    parser.add_argument("--repo", default=".", help="Git repository path")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8768)
    parser.add_argument("--main-ref", default="main")
    parser.add_argument("--governance-ref", default="governance")
    parser.add_argument("--remote", default="origin")
    parser.add_argument("--limit", type=int, default=200)
    parser.add_argument("--export-html", default=None, help="Write standalone HTML snapshot to path and exit")
    args = parser.parse_args(argv)

    store = ControlCenterStore(
        Path(args.repo),
        main_ref=args.main_ref,
        governance_ref=args.governance_ref,
        remote=args.remote,
        limit=args.limit,
    )
    if args.export_html:
        snap = store.snapshot(scope="main", refresh=True)
        out = Path(args.export_html)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(render_control_center_html(snap), encoding="utf-8", newline="\n")
        return 0
    server = create_server(Path(args.repo), host=args.host, port=args.port, store=store)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
