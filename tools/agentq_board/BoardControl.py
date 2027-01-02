"""Loopback AgentQ board. No arbitrary commands, credentials, or automated approval."""
import csv
import ctypes
import hmac
import json
import re
import secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path
import os
from .actions import AgentQError, change, mutate_governance, require_actor
from . import Capacity
from .paths import ROOT, matches_owner, user
KEY=secrets.token_hex(32)
LOCK=threading.Lock()
QUOTA_LOCK=threading.Lock()
QUOTA_COOLDOWN=30
QUOTA_AGENTS=("antigravity","codex")
QUOTA_STATES={a:{"running":False,"startedAt":None,"finishedAt":None,"ok":None,"message":""} for a in QUOTA_AGENTS}
QUOTA_STATE=QUOTA_STATES["antigravity"]
TOOLS={"codex":{"codex.exe"},"claude-code":{"claude.exe","claude-code.exe"},
       "cursor":{"cursor.exe"},"antigravity":{"antigravity.exe"}}

def validate(headers,port,key):
    host=headers.get("Host")
    return (host==f"127.0.0.1:{port}" and headers.get("Origin")=="http://"+host
        and headers.get("Content-Type")=="application/json"
        and headers.get("Sec-Fetch-Site","same-origin")=="same-origin"
        and hmac.compare_digest(headers.get("X-Board-Key","").encode(),key.encode()))

def dispatch(snapshot,request,consent,write):
    if not isinstance(request,dict) or set(request)!={"card","agent","version"}:
        raise AgentQError("請重新選取卡片及人選")
    cid,target,version=(request[k] for k in ("card","agent","version"))
    if (not all(isinstance(v,str) for v in (cid,target,version))
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}",cid) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}",target)
        or not re.fullmatch("[a-f0-9]{40}",version)
        or snapshot.get("live",{}).get("governanceState")!="synced"
        or snapshot.get("snapshot",{}).get("commit")!=version):
        raise AgentQError("版本或連線已改變，請重新整理")
    card=next((c for c in snapshot["cards"] if c["id"]==cid),None)
    if (not card or card.get("draftVersion")!=version or card["status"]!="draft"
        or card.get("blockers") or card.get("owner") or card.get("assignee")==target
        or not any(a["id"]==target and a["ready"] for a in card.get("candidates",[]))):
        raise AgentQError("目前無法指派，請重新檢查草稿與人選")
    if not consent(cid,target,version):
        return {"status":"cancelled"}
    write(cid,target,version)
    return {"status":"assigned","agent":target,"card":cid}

def approve_request(snapshot, request, consent, write):
    if not isinstance(request, dict) or set(request) != {"card", "version"}:
        raise AgentQError("無效的核准請求")
    cid, version = request["card"], request["version"]
    if (not isinstance(cid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", cid)
            or not isinstance(version, str) or not re.fullmatch("[a-f0-9]{40}", version)):
        raise AgentQError("卡號或版本錯誤")

    def checked():
        view = snapshot()
        row = next((c for c in view["cards"] if c["id"] == cid), None)
        if (view.get("live", {}).get("governanceState") != "synced"
                or view.get("snapshot", {}).get("commit") != version
                or not row or row.get("draftVersion") != version
                or row.get("status") != "draft" or row.get("owner") or row.get("blockers")
                or not row.get("touches") or not row.get("accept")):
            raise AgentQError("請核對版本與草稿")
        return row

    if not consent(checked(), version):
        return {"status": "cancelled"}
    checked()
    write(cid, version)
    return {"status": "approved", "card": cid, "version": version}


def approve_change(state, cid, version, root, actor):
    from .actions import blockers
    from tools.agentq.engine import (
        REQUIRED_APPROVE_FIELDS, _record_transition, _require_human, now_utc, format_utc,
    )
    _require_human(state, actor, "approve")
    card = state.cards.get(cid)
    if (state.head_sha != version or getattr(state, "from_local_cache", False)
            or not card or card.get("id") != cid or blockers(state, card)
            or any(not str(card.get(k) or "").strip() or not card.get(k)
                   for k in REQUIRED_APPROVE_FIELDS)):
        raise AgentQError("版本、依賴或必要欄位已變更")
    from pathlib import PureWindowsPath
    if not isinstance(card["touches"], list):
        raise AgentQError("修改範圍格式錯誤")
    for pattern in card["touches"]:
        if (not isinstance(pattern, str) or not pattern.strip()
                or ":" in pattern or PureWindowsPath(pattern).anchor
                or ".." in PureWindowsPath(pattern).parts
                or any(ord(ch) < 32 for ch in pattern)):
            raise AgentQError("僅允許倉庫內的相對路徑")
        prefix = pattern.split("*", 1)[0].rstrip("/")
        path = (root / prefix).resolve()
        if not prefix and "/" not in pattern and "\\" not in pattern and any(
                p.is_file() and p.resolve().is_relative_to(root.resolve()) for p in root.glob(pattern)):
            continue
        if not prefix or not path.is_relative_to(root.resolve()) or not path.exists():
            raise AgentQError("請檢查修改範圍")
    stamp = now_utc()
    card["status"] = "open"
    if card.get("dispatch") == "assigned" and card.get("assignee") and not card.get("assigned_at"):
        card["assigned_at"] = format_utc(stamp)
    _record_transition(card, at=stamp, from_status="draft", to_status="open",
                       actor=actor, reason="approved")
    return card, f"agentq: approve {cid} by {actor} (local dashboard)"


def write_approval(cid, version):
    mutate_governance(ROOT, lambda s: approve_change(s, cid, version, ROOT, require_actor(s, ROOT)),
                      remote="origin", require_remote=True, max_retries=1)


def hello_result(card=None, version=None):
    """OS verification only. No user secrets or identity supplied by the browser."""
    import os
    import uuid
    env = os.environ.copy()
    env.pop("AGENTQ_CONFIRM_CARD", None)
    if card:
        env["AGENTQ_CONFIRM_CARD"] = card["id"] + " @ " + version[:12]
        env["AGENTQ_OPERATION_IID"] = str(uuid.uuid5(
            uuid.UUID("11f47ad5-7b73-42c0-abae-878b1e16adee"),
            "pinterface({9fc2b0bb-e446-44e2-aa61-9cab8f636af2};enum(Windows.Security.Credentials.UI.UserConsentVerificationResult;i4))"))
    script = r"""$ErrorActionPreference='Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$Verifier=[Windows.Security.Credentials.UI.UserConsentVerifier,Windows.Security.Credentials.UI,ContentType=WindowsRuntime]
function Wait-UserConsentOperation($Operation,$ResultType) {
  $method=[System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.IsGenericMethodDefinition -and $_.GetParameters().Length -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' } | Select-Object -First 1
  $task=$method.MakeGenericMethod($ResultType).Invoke($null,@($Operation))
  if (!$task.Wait(90000)){throw 'Timeout'}
  return $task.Result.ToString()
}
$availability=Wait-UserConsentOperation ($Verifier::CheckAvailabilityAsync()) ([Windows.Security.Credentials.UI.UserConsentVerifierAvailability,Windows.Security.Credentials.UI,ContentType=WindowsRuntime])

if ($availability -ne 'Available') {Write-Output $availability;exit 0}
if (!$env:AGENTQ_CONFIRM_CARD) {Write-Output 'Available';exit 0}
Add-Type -AssemblyName System.Windows.Forms
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.WindowsRuntime;
[ComImport, Guid("39E050C3-4E74-441A-8DC0-B81104DF949C"), InterfaceType(ComInterfaceType.InterfaceIsIInspectable)]
interface IUserConsentVerifierInterop {
    [return: MarshalAs(UnmanagedType.IInspectable)]
    object RequestVerificationForWindowAsync(IntPtr hwnd, [MarshalAs(UnmanagedType.HString)] string message, ref Guid iid);
}
public static class BoardVerification {
    public static object Verify(Type verifier, IntPtr hwnd, string message, Guid iid) {
        var factory = (IUserConsentVerifierInterop)WindowsRuntimeMarshal.GetActivationFactory(verifier);
        return factory.RequestVerificationForWindowAsync(hwnd, message, ref iid);
    }
}
'@
$form=New-Object System.Windows.Forms.Form
try {
    $form.Text='AgentQ - Windows Hello'
    $form.TopMost=$true
    $form.Show()
    $form.Activate()
    $operation=[BoardVerification]::Verify($Verifier,$form.Handle,"AgentQ confirm $env:AGENTQ_CONFIRM_CARD",[Guid]$env:AGENTQ_OPERATION_IID)
    Wait-UserConsentOperation $operation ([Windows.Security.Credentials.UI.UserConsentVerificationResult,Windows.Security.Credentials.UI,ContentType=WindowsRuntime])
} finally { $form.Dispose() }
"""
    try:
        return subprocess.check_output(
            [r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
             "-NoProfile", "-NonInteractive", "-STA", "-Command", script],
            env=env, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW,
            timeout=105, encoding="ascii").strip()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return "Unavailable"


class VerificationFailed(AgentQError):
    pass


def confirm_approval(card, version):
    text = (f"核准 {card['id']}？\n{card['title']}\n\n"
            f"預指派：{card.get('assignee') or '未指定'}\n"
            f"範圍：{', '.join(card['touches'])}\n"
            f"驗收：{card['accept']}\n\n"
            f"草稿 → 待承接，將寫入遠端。不會啟動或結案。\n版本 {version[:12]}")
    if not native_confirm(text, "AgentQ  ·  本人核准工單"):
        return False
    return verified(card, version)


def verified(card, version):
    status = hello_result(card, version)
    if status == "Canceled":
        return False
    if status != "Verified":
        raise VerificationFailed("Windows Hello 無法驗證本人，未寫入。請確認本機登入選項。")
    return True


def confirm(cid,target,version):
    text=f"將 {cid} 預指派給 {target}？\n\n會更新遠端 governance，維持草稿。\n不會核准、啟動或合併。\n版本 {version[:12]}"
    if not native_confirm(text, "AgentQ  ·  確認指派"):
        return False
    return verified({"id": cid + " -> " + target}, version)


def native_confirm(text, title):
    if os.name != "nt":
        raise VerificationFailed("管理操作需要 Windows Hello")
    started=time.monotonic()
    answer=ctypes.windll.user32.MessageBoxW(None,text,title,0x04|0x100|0x10000|0x40000|0x20)
    if time.monotonic()-started>120:
        raise AgentQError("確認已逾時，請重新選取")
    return answer==6

def write_assignment(cid,target,version):
    mutate_governance(ROOT,lambda s:change(s,cid,target,version,require_actor(s, ROOT)),remote="origin",
                      require_remote=True,max_retries=1)

def quota_refresh_status(agent):
    if agent not in QUOTA_STATES:return None
    with QUOTA_LOCK:
        return dict(QUOTA_STATES[agent])

def run_agy_usage():
    exe=shutil.which("agy")
    if not exe:
        fallback=Path.home()/"AppData"/"Local"/"agy"/"bin"/"agy.exe"
        if fallback.is_file():exe=str(fallback)
    if not exe or not Path(exe).is_file():
        return False,"找不到 agy CLI，請確認已安裝"
    try:
        proc=subprocess.run([str(exe),"usage","--json"],capture_output=True,text=True,
            encoding="utf-8",timeout=120,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
    except subprocess.TimeoutExpired:
        return False,"查詢逾時，請稍後再試"
    except OSError:
        return False,"讀取額度失敗"
    if proc.returncode!=0:
        return False,"agy usage 執行失敗，請確認已登入 agy"
    try:
        payload=json.loads(proc.stdout)
    except ValueError:
        return False,"讀取額度失敗"
    if Capacity.save_antigravity(payload):
        return True,"已更新 Antigravity 額度"
    return False,"無法解析額度資料，請確認帳號方案與登入狀態"

def run_codex_usage():
    exe=shutil.which("codex.cmd") or shutil.which("codex")
    if not exe or not Path(exe).is_file():
        return False,"找不到 codex CLI，請確認已安裝"
    proc=None
    timer=None
    try:
        proc=subprocess.Popen([str(exe),"app-server"],stdin=subprocess.PIPE,stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,text=True,encoding="utf-8",creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        timer=threading.Timer(60,proc.kill)
        timer.start()
        def send(obj):
            proc.stdin.write(json.dumps(obj)+"\n")
            proc.stdin.flush()
        send({"jsonrpc":"2.0","id":1,"method":"initialize","params":{"clientInfo":{"name":"agentq-board","version":"1.0"}}})
        init_ok=False
        for _ in range(20):
            line=proc.stdout.readline()
            if not line:break
            try:
                if json.loads(line).get("id")==1:
                    init_ok=True
                    break
            except ValueError:pass
        if not init_ok:
            return False,"codex 查詢未回應，請確認登入狀態"
        send({"jsonrpc":"2.0","method":"initialized","params":{}})
        send({"jsonrpc":"2.0","id":2,"method":"account/rateLimits/read","params":{}})
        resp=None
        for _ in range(30):
            line=proc.stdout.readline()
            if not line:break
            try:
                obj=json.loads(line)
                if obj.get("id")==2:
                    resp=obj
                    break
            except ValueError:pass
        if resp and Capacity.save_codex(resp):
            return True,"已更新 Codex 額度"
        return False,"無法解析 Codex 額度資料，請確認登入狀態"
    except OSError:
        return False,"讀取 Codex 額度失敗"
    finally:
        if timer:timer.cancel()
        if proc:
            try:
                if proc.stdin:proc.stdin.close()
            except OSError:pass
            if proc.poll() is None:
                try:proc.terminate()
                except OSError:pass
                try:proc.wait(timeout=2)
                except (OSError,subprocess.TimeoutExpired):
                    try:proc.kill()
                    except OSError:pass

def start_quota_refresh(agent,runner=None):
    if agent not in QUOTA_STATES:
        return 400,{"error":"不支援此額度刷新目標"}
    fn=runner or (run_agy_usage if agent=="antigravity" else run_codex_usage)
    label="Antigravity" if agent=="antigravity" else "Codex"
    pending_msg="正在查詢 Antigravity 額度（約 45–60 秒）…" if agent=="antigravity" else "正在查詢 Codex 額度…"
    now=time.time()
    with QUOTA_LOCK:
        st=QUOTA_STATES[agent]
        if st["running"]:
            return 409,{"status":"busy","error":f"{label} 額度更新進行中，請稍候","refresh":dict(st)}
        if st["ok"] is True and st["finishedAt"] and now-st["finishedAt"]<QUOTA_COOLDOWN:
            return 429,{"status":"cooldown","error":"剛更新完成，請稍候再試","refresh":dict(st)}
        st.update(running=True,startedAt=now,finishedAt=None,ok=None,message=pending_msg)
        state=dict(st)
    def _finish():
        try:
            ok,msg=fn()
        except Exception:
            ok,msg=False,"讀取額度失敗"
        with QUOTA_LOCK:
            QUOTA_STATES[agent].update(running=False,finishedAt=time.time(),ok=bool(ok),message=str(msg))
    threading.Thread(target=_finish,daemon=True,name=f"{agent}-quota-refresh").start()
    return 202,{"status":"started","refresh":state}

def post(handler):
    if (handler.path not in ("/api/assign","/api/refresh-quota","/api/approve")
        or not validate(handler.headers,handler.server.server_port,KEY)
        or handler.server.board.project.resolve()!=ROOT.resolve()):
        return handler.send_json({"error":"僅限本機看板"},403)
    size=handler.headers.get("Content-Length","")
    if not size.isdecimal() or len(size)>4 or not 0<int(size)<=512:
        return handler.send_json({"error":"請求格式不符"},400)
    handler.connection.settimeout(8)
    try:
        request=json.loads(handler.rfile.read(int(size)))
    except (OSError,ValueError):
        return handler.send_json({"error":"請求格式不符"},400)
    if handler.path=="/api/refresh-quota":
        if not isinstance(request,dict) or set(request)!={"agent"} or request.get("agent") not in QUOTA_STATES:
            return handler.send_json({"error":"不支援此額度刷新目標"},400)
        code,body=start_quota_refresh(request["agent"])
        return handler.send_json(body,code)
    if not LOCK.acquire(False):
        return handler.send_json({"error":"另一筆操作仍在確認中"},409)
    try:
        board=handler.server.board
        try:
            if handler.path == "/api/approve":
                result = approve_request(board.snapshot, request, confirm_approval, write_approval)
            else:
                result=dispatch(board.snapshot(),request,confirm,write_assignment)
        except VerificationFailed as exc:
            return handler.send_json({"error":str(exc)},403)
        except Exception:
            return handler.send_json({"error":"未取得操作回執。請檢查版本、權限及同步狀態，刷新後核對結果。"},409)
        if result["status"] in ("assigned", "approved"):
            board.wake.set()
        handler.send_json(result)
    finally:
        LOCK.release()

def activity(cards,names):
    result={}
    for aid,executables in TOOLS.items():
        tasks=[]
        for c in cards:
            if c.get("status")!="in_progress" or not matches_owner(c.get("owner"),aid):
                continue
            tasks.append({k:c.get(k) for k in ("id","title","sessionId","branch","worktree","updatedAt")})
        # Without AGENTQ_BOARD_USER a card of "someone/codex" may or may not be this computer's.
        unmatched=not user() and any(c.get("status")=="in_progress" and str(c.get("owner")).endswith("/"+aid) for c in cards)
        result[aid]=dict(running=None if names is None else bool(executables & names),tasks=tasks,unmatched=unmatched)
    return result

_cache=(0,None)
_monitor=threading.Lock()
def presence(cards):
    global _cache
    with _monitor:
        if time.monotonic()-_cache[0]>4 or not _cache[0]:
            try:
                names=tool_names()
            except Exception:
                names=None
            _cache=(time.monotonic(),names)
        return activity(cards,_cache[1])

def tool_names():
    from ctypes import wintypes as w
    import os
    class Entry(ctypes.Structure):
        _fields_=[("size",w.DWORD),("usage",w.DWORD),("pid",w.DWORD),
            ("heap",ctypes.c_size_t),("module",w.DWORD),("threads",w.DWORD),
            ("parent",w.DWORD),("priority",w.LONG),("flags",w.DWORD),("exe",w.WCHAR*260)]
    k=ctypes.WinDLL("kernel32",use_last_error=True)
    k.CreateToolhelp32Snapshot.restype=w.HANDLE
    k.Process32FirstW.argtypes=k.Process32NextW.argtypes=[w.HANDLE,ctypes.POINTER(Entry)]
    k.CloseHandle.argtypes=[w.HANDLE]
    def session(pid):
        value=w.DWORD()
        return value.value if k.ProcessIdToSessionId(pid,ctypes.byref(value)) else None
    mine=session(os.getpid())
    if mine is None:raise ctypes.WinError()
    snap=k.CreateToolhelp32Snapshot(2,0)
    if snap==w.HANDLE(-1).value:raise ctypes.WinError()
    names=set()
    try:
        entry=Entry()
        entry.size=ctypes.sizeof(entry)
        if not k.Process32FirstW(snap,ctypes.byref(entry)):raise ctypes.WinError()
        targets=set().union(*TOOLS.values())
        while True:
            name=entry.exe.lower()
            if name in targets and session(entry.pid)==mine:names.add(name)
            if not k.Process32NextW(snap,ctypes.byref(entry)):break
        if ctypes.get_last_error()!=18:raise ctypes.WinError()
    finally:
        k.CloseHandle(snap)
    return names
