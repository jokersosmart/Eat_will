"""Serve the AgentQ dashboard on loopback and refresh its Git snapshots."""

import argparse
import copy
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import partial
from hashlib import sha256
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import unquote, urlsplit
from urllib.request import url2pathname

HERE = Path(__file__).resolve().parent
from .paths import ROOT, STATE, INSTANCE
from . import branches, BoardControl as control, TaskRelay, Checklist
from .governance import GovernanceRefreshError, _task_rows
from .sync import refresh_governance, lab_data

DEFAULT_PROJECT = DEFAULT_ISOLATED = ROOT
SERVICE = "agentq-portable-" + INSTANCE
SOURCE_ROUTE = re.compile(r"/source/[a-f0-9]{24}\Z")


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def write_json(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def initial_snapshot(cache):
    for path in (cache,):
        try:
            source = path.read_text(encoding="utf-8-sig")
            data = json.loads(source)
            if isinstance(data, dict) and isinstance(data.get("cards"), list):
                return data
        except (OSError, ValueError):
            continue
    return {"repo": DEFAULT_PROJECT.name, "cards": [], "tasks": [], "branches": [], "worktrees": []}


def link_branches(data):
    ids = {}
    for card in data.get("cards", []):
        for name in (card.get("branch"), card.get("implementationBranch")):
            if name:
                ids.setdefault(name, set()).add(card["id"])
    local = []
    known = {}
    for row in data.get("branches", []):
        if row.get("repo") == "origin（遠端查核）":
            continue
        name = row["name"] if row["kind"] == "local" else row["name"].partition("/")[2]
        local.append(dict(row, cardIds=sorted(ids.get(name, ()))))
        known.setdefault(row["commit"], row)
    remote = []
    for tip in data.get("remoteTips", []):
        name, commit = tip["name"], tip["commit"]
        source = known.get(commit, {})
        remote.append({
            "name": "origin/" + name, "repo": "origin（遠端查核）", "kind": "remote",
            "commit": commit, "updatedAt": source.get("updatedAt", ""), "subject": source.get("subject", ""),
            "relation": source.get("relation", "unknown"), "ahead": source.get("ahead"),
            "behind": source.get("behind"), "upstreamStatus": "已查核遠端引用",
            "worktrees": [], "cardIds": sorted(ids.get(name, ())), "isCurrent": False,
        })
    return local + remote


class LiveBoard:
    def __init__(self, args):
        self.project, self.isolated = args.project.resolve(), args.isolated.resolve()
        self.state_dir = args.state_dir.resolve()
        for checkout in (self.project, self.isolated):
            if self.state_dir.is_relative_to(checkout):
                raise ValueError("Live state must remain outside both code checkouts.")
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.cache = self.state_dir / "snapshot.json"
        self._payload = initial_snapshot(self.cache)
        self._payload.setdefault("snapshot", {})
        self._payload["tasks"] = _task_rows((self.project,self.project),self._payload["cards"],self._payload)
        last = self._payload.pop("live", {})
        self._live = {
            "mode": "live", "governanceState": "starting", "branchState": "starting",
            "governanceCheckedAt": None, "branchesCheckedAt": None,
            "governanceSyncedAt": last.get("governanceSyncedAt"),
            "branchesUpdatedAt": last.get("branchesUpdatedAt") or self._payload.get("branchesGeneratedAt"),
            "message": "",
        }
        self._sources = {}
        self._active = set()
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._graph_cache = {"main": {}, "isolated": {}}
        self.wake = threading.Event()
        self._intervals = {"governance": args.governance_interval, "branches": args.branch_interval}

    def _previous(self):
        with self._lock:
            return copy.deepcopy(self._payload)

    def _source_link(self, path):
        try:
            path = path.resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            return None
        allowed = any(
            (path.name in {"spec.md", "tasks.md"} and path.is_relative_to(root / "specs"))
            or (path.suffix == ".md" and path.is_relative_to(root / "docs" / "reports"))
            for root in (self.project, self.isolated)
        )
        if not allowed or not path.is_file():
            return None
        token = sha256(str(path).encode()).hexdigest()[:24]
        route = "/source/" + token
        self._sources[route] = path
        return route

    def _links(self, data):
        cached = {}
        self._sources.clear()
        for item in [*data.get("cards", []), *data.get("tasks", [])]:
            url = item.get("sourceUrl")
            if not isinstance(url, str) or not url.startswith("file:"):
                continue
            if url not in cached:
                parts = urlsplit(url)
                local_path = parts.path
                if os.name == "nt" and re.match(r"^/[A-Za-z]:/", local_path):
                    local_path = unquote(local_path[1:])
                else:
                    local_path = url2pathname(local_path)
                cached[url] = None
                if parts.netloc in {"", "localhost"}:
                    source_path = Path(local_path)
                    cached[url] = self._source_link(source_path)
                    if cached[url] is None:
                        try:
                            relative = source_path.relative_to(self.project)
                        except ValueError:
                            relative = None
                        if relative is not None:
                            cached[url] = self._source_link(self.isolated / relative)
            if cached[url]:
                item["sourceUrl"] = cached[url]
        for card in data.get("cards", []):
            progress = card.get("progress") or {}
            relative = (progress.get("validation") or {}).get("report")
            if isinstance(relative, str) and relative:
                for root in (self.isolated, self.project):
                    link = self._source_link(root / relative)
                    if link:
                        progress["reportUrl"] = link
                        break

    def snapshot(self):
        with self._lock:
            data = copy.deepcopy(self._payload)
            data["live"] = dict(self._live, refreshing=bool(self._active))
            data["branches"] = link_branches(data)
            self._links(data)
            for card in data.get("cards",[]):card["ownerLabel"]=Checklist.describe(card)
            return data

    def source(self, route):
        with self._lock:
            path = self._sources.get(route)
            return self._source_link(path) and path if path else None

    def health(self):
        with self._lock:
            return dict(self._live, service=SERVICE, refreshing=bool(self._active), pid=os.getpid())

    def _branch_data(self, previous):
        from .paths import has_git
        if not has_git(self.project):
            return dict(branches=[], branchesGeneratedAt=utc_now(), branchWarnings=[], worktrees=[])
        work = (("main", self.project),)

        def read(item):
            return branches.scan(item)

        with ThreadPoolExecutor(max_workers=2) as pool:
            scanned = list(pool.map(read, work))
        report = {"cards": previous.get("cards", [])}
        branches.attach_branches(report, scanned)
        sources = {row["repo"] for row in report["branches"]}
        if not sources:
            raise RuntimeError("No local Git branch snapshots were read.")
        report["branches"].extend(
            row for row in previous.get("branches", [])
            if row["repo"] in {"main", "isolated"} and row["repo"] not in sources
        )
        report["worktrees"] = [
            dict(branch=row["name"], commit=row["commit"], **tree)
            for row in report["branches"] for tree in row.get("worktrees", [])
        ]
        return {key: report[key] for key in ("branches", "branchesGeneratedAt", "branchWarnings", "worktrees")}

    def _refresh(self, kind):
        with self._lock:
            self._active.add(kind)
        error = None
        update = None
        try:
            previous = self._previous()
            if kind == "governance":
                update = refresh_governance(self.project, self.isolated, self.state_dir / "governance.git", previous)
            else:
                update = self._branch_data(previous)
        except GovernanceRefreshError as exc:
            error = str(exc)
        except Exception as exc:
            error = f"{type(exc).__name__}: read-only refresh could not finish"
        if error:
            logging.warning("%s: %s", kind, error)
        now = utc_now()
        with self._lock:
            self._active.discard(kind)
            if kind == "governance":
                self._live["governanceCheckedAt"] = now
                self._live["governanceState"] = "offline" if error else update.pop("mode", "synced")
                self._live["message"] = "遠端治理暫時無法同步，保留上一份資料。" if error else ""
                if not error:
                    self._live["governanceSyncedAt"] = now
            else:
                self._live["branchesCheckedAt"] = now
                self._live["branchState"] = ("error" if error else
                    "partial" if update.get("branchWarnings") else "synced")
                if not error:
                    self._live["branchesUpdatedAt"] = now
            if update is not None:
                self._payload.update(update)
                self._payload["generatedAt"] = now
                try:
                    write_json(self.cache, dict(self._payload, live=self._live))
                except OSError:
                    logging.warning("Could not save the previous snapshot on disk.")

    def _worker(self, kind):
        while not self._stop.is_set():
            self._refresh(kind)
            if kind=="governance":
                self.wake.wait(self._intervals[kind])
                self.wake.clear()
            else:
                self._stop.wait(self._intervals[kind])

    def start(self):
        for kind in self._intervals:
            threading.Thread(target=self._worker, args=(kind,), daemon=True, name=kind).start()

    def stop(self):
        self._stop.set()
        self.wake.set()


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        control.post(self)

    def log_message(self, *_):
        pass

    def send_body(self, body, kind, status=200):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        framing = "'self'" if urlsplit(self.path).path in {"/compare.html","/git-tree.html"} else "'none'"
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                         "connect-src 'self'; img-src 'self' data:; font-src 'self'; base-uri 'none'; frame-src 'self'; frame-ancestors " + framing + "; form-action 'none'")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_body(body, "application/json; charset=utf-8", status)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        port = self.server.server_port
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        origin = self.headers.get("Origin")
        if self.headers.get("Host") not in hosts or (origin and origin not in {f"http://{h}" for h in hosts}):
            self.send_json({"error": "Local dashboard only."}, 403)
            return
        route = urlsplit(self.path).path
        board = self.server.board
        try:
            if route == "/healthz":
                self.send_json(board.health())
            elif route=="/api/control":
                self.send_json(dict(key=control.KEY,agents=board.relay.published))
            elif route=="/api/session-events":
                board.relay.stream(self)
            elif route == "/api/dashboard":
                self.send_json(board.snapshot())
            elif route in {"/", "/index.html"}:
                template = (HERE / "dashboard.template.html").read_text(encoding="utf-8-sig")
                page = branches.render(board.snapshot(), template, "")
                self.send_body(page.encode("utf-8"), "text/html; charset=utf-8")
            elif route in {"/git-tree.html","/compare.html","/queue.json"}:
                data = lab_data(board.snapshot(), board.project)
                if route == "/queue.json":
                    return self.send_json(data)
                page = (HERE / "compare.html").read_text(encoding="utf8")
                self.send_body(branches.render(data,page,"").encode(), "text/html; charset=utf-8")
            elif SOURCE_ROUTE.fullmatch(route) and (source := board.source(route)) and source.stat().st_size < 2_000_000:
                body = source.read_text(encoding="utf-8-sig", errors="replace").encode("utf-8")
                self.send_body(body, "text/plain; charset=utf-8")
            else:
                self.send_json({"error": "Not found."}, 404)
        except ConnectionError:
            pass
        except OSError:
            self.send_json({"error": "The selected local file is unavailable."}, 404)


def health(port, timeout=2):
    client = HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        client.request("GET", "/healthz")
        response = client.getresponse()
        if response.status == 200:
            result = json.loads(response.read(32_000))
            if result.get("service") == SERVICE:
                return result
    except (OSError, ValueError):
        pass
    finally:
        client.close()
    return None
