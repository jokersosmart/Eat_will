"""Project-scoped session telemetry. Return only allowlisted event metadata."""
import json
import re
import sqlite3
from . import Capacity
from .paths import matches_owner
import subprocess
import threading
import time
from contextlib import closing
from datetime import datetime,timezone
from pathlib import Path
from urllib.parse import unquote


TOPICS=[
    ("Session 心跳",r"session.{0,6}心跳|心跳.{0,6}session|SessionPulse"),
    ("工單看板",r"看板|dashboard|指揮中心|agentq"),
    ("Excel 轉換",r"xlsx|excel|試算表"),
    ("PDF 處理",r"\bpdf\b|ocr"),
    ("表格與公式",r"表格|公式|formula"),
    ("效能分析",r"效能|加速|performance"),
    ("編輯器",r"block.editor|編輯器|chunk"),
    ("文件匯出",r"docx|匯出"),
    ("規格與驗收",r"規格|驗收|sdd"),
    ("測試與回歸",r"pytest|測試|回歸"),
    ("Git 整合",r"分支|git graph|合併|rebase"),
]
def topic(text):
    return next((label for label,pattern in TOPICS if re.search(pattern,str(text or "")[:160],re.I)),None)

def normalize(p):
    text=str(p).replace("\\","/").removeprefix("//?/").rstrip("/")
    if text.startswith("file:///"):
        text=unquote(text[7:])
    return re.sub("^/([a-zA-Z]:/)",r"\1",text).lower()

def stamp(value):
    try:
        val=float(value)
        return val/1000 if val>1e11 else val
    except (ValueError,TypeError):
        try:
            d=datetime.fromisoformat(str(value).replace("Z","+00:00"))
            return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
        except (ValueError,OSError,OverflowError):
            return 0

def classify(state,age):
    if age < -30:return "unknown"
    if state in ("done","idle","stopped"):return state
    if age>120:return "stale"
    return {"busy":"active","waiting":"waiting","recent":"recent"}.get(state,"unknown")

def attach(row,cards):
    matches=[]
    for c in cards:
        if c.get("status")!="in_progress" or not matches_owner(c.get("owner"),row["tool"]):continue
        sid=c.get("sessionId") or ""
        if sid:
            if sid not in (row["id"],row["tool"]+"#"+row["id"]):continue
            method="Session"
        elif row.get("branch") not in (None,"","main","master","governance","HEAD") and c.get("branch")==row["branch"]:
            method="工單分支"
        else:continue
        matches.append(dict(id=c["id"],title=c.get("title") or "",by=method))
    return matches[0] if len(matches)==1 else None

def count_value(n):
    return n if type(n) is int and 0<=n<=2**53-1 else None

def steps(items):
    if not isinstance(items,list) or not items or not all(isinstance(i,dict) and i.get("status") in
         ("pending","in_progress","completed") for i in items):return None
    return [sum(i["status"]=="completed" for i in items),len(items)]

def tail(path,base):
    if path.suffix!=".jsonl" or not path.resolve().is_relative_to(base.resolve()):return []
    with path.open("rb") as f:
        pos=max(0,path.stat().st_size-262144)
        f.seek(pos)
        if pos:f.readline(262144)
        lines=f.read(262144).splitlines()
    events=[]
    for line in lines:
        try:
            event=json.loads(line)
            if isinstance(event,dict):events.append(event)
        except (ValueError,RecursionError):pass
    return events

def inspect_events(tool,events):
    state,label,plan,ops="recent","收到活動事件",None,0
    names={"exec":"執行工具","exec_command":"執行本機命令","wait":"等待工具結果",
        "apply_patch":"套用修改","update_plan":"更新計畫","TodoWrite":"更新清單",
        "Read":"讀取檔案","Edit":"編輯檔案","Write":"寫入檔案","Bash":"執行本機命令",
        "Grep":"搜尋內容","Glob":"搜尋檔案","spawn_agent":"分派子任務","wait_agent":"等待審查",
        "send_message":"協作訊息","js":"操作介面"}
    for e in events:
        if tool=="codex":
            p=e.get("payload")
            if not isinstance(p,dict):continue
            kind=p.get("type")
            if kind in ("task_started","turn_started"):
                state,label,plan,ops="busy","開始工作",None,0
            elif kind in ("task_complete","turn_completed"):state,label="done","本輪已結束"
            elif kind=="turn_aborted":state,label="stopped","本輪已中斷"
            elif kind in ("function_call","custom_tool_call"):
                state,label="busy",names.get(p.get("name"),"呼叫工具")
                if p.get("name")=="update_plan":
                    try:plan=steps(json.loads(p["arguments"]).get("plan"))
                    except (ValueError,TypeError,KeyError,AttributeError):pass
            elif kind in ("function_call_output","custom_tool_call_output"):
                state,label,ops="busy","收到工具結果",ops+1
            elif kind=="agent_message":state,label="recent","更新回覆"
        else:
            msg=e.get("message") or {}
            role=e.get("role") or e.get("type")
            if role=="assistant":state,label="recent","更新回覆"
            if role=="user":state,label="recent","收到新事件"
            for part in (msg.get("content") or []) if isinstance(msg,dict) else []:
                if not isinstance(part,dict):continue
                if part.get("type")=="tool_use":
                    state,label="busy",names.get(part.get("name"),"呼叫工具")
                    if part.get("name")=="TodoWrite":plan=steps((part.get("input") or {}).get("todos"))
                elif part.get("type")=="tool_result":state,label,ops="recent","收到工具結果",ops+1
    return state,label,plan,ops

def sql(path,statement):
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=.15)) as db:
        db.execute("pragma query_only=1")
        return db.execute(statement).fetchall()

def settings(model, effort):
    # Only bounded identifiers and known levels can enter the live feed.
    fields = {}
    if isinstance(model, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/+-]{0,95}", model):
        fields["model"] = model
    if isinstance(effort, str) and effort.lower() in (
        "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultrahigh"
    ):
        fields["effort"] = effort.lower()
    return fields


def session_settings(tool, events, model=None, effort=None):
    for event in reversed(events):
        if tool == "codex":
            data = event.get("payload")
            if event.get("type") != "turn_context" or not isinstance(data, dict):
                if isinstance(data, dict) and data.get("type") in ("task_started", "turn_started"):
                    break
                continue
        else:
            role = event.get("role") or event.get("type")
            if role == "user":
                break
            if role != "assistant":
                continue
            data = event.get("message")
            if not isinstance(data, dict):
                data = event
        current = data.get("model") or event.get("model")
        level = data.get("effort") or data.get("reasoning_effort") or data.get("reasoningEffort")
        if current and current != model:
            return settings(current, level)
        return settings(current or model, level or effort)
    return settings(model, effort)


def session_signals(tool,events):
    from .TaskRelay import signals
    return signals(tool,events)

def codex(h,roots):
    folder=h/".codex"
    scanned=0
    db = folder/"state_5.sqlite"
    columns = {row[1] for row in sql(db, "pragma table_info(threads)")}
    optional = ",".join(key if key in columns else "NULL" for key in ("model","reasoning_effort"))
    query = ("select id,rollout_path,cwd,git_branch,updated_at,substr(title,1,160)," + optional +
             " from threads where archived=0 order by updated_at desc limit 240")
    for sid,log,cwd,branch,updated,title,model,effort in sql(db,query):
        if normalize(cwd) not in roots:continue
        if scanned>=12 and time.time()-stamp(updated)>300:break
        scanned+=1
        path=Path(log)
        if not path.resolve().is_relative_to((folder/"sessions").resolve()) or not path.is_file():continue
        events=tail(path,folder/"sessions")
        state,label,plan,ops=inspect_events("codex",events)
        last=max((stamp(e.get("timestamp")) for e in events),default=0) or path.stat().st_mtime
        yield sid,cwd,branch,last,state,label,plan,ops,"近期工具結果",topic(title),dict(session_signals("codex",events),quotaSample=Capacity.extract(events,stamp), **session_settings("codex",events,model,effort))

def claude(h,roots):
    folder=h/".claude"
    if not (folder/"sessions").is_dir():raise FileNotFoundError()
    for p in (folder/"sessions").glob("*.json"):
        try:
            if p.stat().st_size>131072:continue
            meta=json.loads(p.read_text(encoding="utf8"))
            cwd=meta["cwd"]
            sid=meta["sessionId"]
            if normalize(cwd) not in roots or not re.fullmatch("[a-zA-Z0-9-]{6,64}",sid):continue
            at=stamp(meta.get("updatedAt")) or p.stat().st_mtime
            log=folder/"projects"/re.sub("[^a-zA-Z0-9]","-",str(cwd))/(sid+".jsonl")
            events=tail(log,folder/"projects") if log.is_file() else []
            state,label,plan,ops=inspect_events("claude-code",events)
            last=max((stamp(e.get("timestamp")) for e in events),default=0)
            if last<=at or meta.get("status")=="idle" and state=="recent":
                state,label={"idle":("idle","等待輸入"),"busy":("busy",label),
                    "running":("busy",label),"waiting":("waiting","等待確認")}.get(meta.get("status"),(state,label))
            branch=next((e["gitBranch"] for e in reversed(events) if e.get("gitBranch")),None)
            yield sid,cwd,branch,max(at,last),state,label,plan,ops,"近期工具結果",topic(meta.get("name")),dict(session_signals("claude-code",events), **session_settings("claude-code",events,meta.get("model"),meta.get("effort") or meta.get("reasoningEffort")))
        except (OSError,ValueError,KeyError,TypeError):continue

def cursor(h,roots):
    folder=h/".cursor/projects"
    if not folder.is_dir():raise FileNotFoundError()
    for root in roots:
        sub=re.sub("[^a-z0-9-]+","-",root).strip("-")
        base=folder/sub/"agent-transcripts"
        if not base.is_dir():continue
        logs=list(base.glob("*/*.jsonl"))+list(base.glob("*.jsonl"))
        for p in sorted(logs,key=lambda x:x.stat().st_mtime,reverse=True)[:12]:
            if not re.fullmatch("[a-zA-Z0-9-]{6,64}",p.stem):continue
            events=tail(p,base)
            if not events:continue
            state,label,plan,ops=inspect_events("cursor",events)
            yield p.stem,root,None,p.stat().st_mtime,state,label,plan,ops,"近期工具結果",None,dict(session_signals("cursor",events), **session_settings("cursor",events))

def antigravity(h,roots):
    found=False
    for name in ("antigravity","antigravity-ide"):
        folder=h/".gemini"/name
        path=folder/"conversation_summaries.db"
        if not path.is_file():continue
        rows=sql(path,"select conversation_id,workspace_uris,status,step_count,last_modified_time,killed,substr(title,1,160) from conversation_summaries order by last_modified_time desc")
        found=True
        for sid,uris,status,total,ts,killed,title in rows:
            try:cwd=next((x for x in json.loads(uris) if normalize(x) in roots),None)
            except (TypeError,ValueError):continue
            if not cwd or not re.fullmatch("[a-zA-Z0-9-]{6,64}",sid):continue
            state,label={"IDLE":("idle","等待輸入"),"RUNNING":("busy","執行步驟"),
                "WAITING":("waiting","等待確認")}.get(str(status).removeprefix("CASCADE_RUN_STATUS_"),("unknown","尚無狀態"))
            if killed:state,label="stopped","已停止"
            plan=None
            extra={}
            checklist=folder/"brain"/sid/"task.md"
            if checklist.is_file() and checklist.stat().st_size<=131072:
                marks=re.findall(r"^\s*[-*]\s+\[([ xX/])\]",checklist.read_text(encoding="utf8",errors="replace"),re.M)
                if marks:
                    from .TaskRelay import plan_event
                    lines=checklist.read_text(encoding="utf8",errors="replace").splitlines()
                    items=[]
                    for line in lines:
                        m=re.match(r"^\s*[-*]\s+\[([ xX/])\]\s*(.*)",line)
                        if m:
                            items.append(dict(status={" ":"pending","/":"in_progress"}.get(m[1],"completed"),step=m[2]))
                    extra=dict(checklist=plan_event(items),planAt=checklist.stat().st_mtime)
                if marks:plan=[sum(m.lower()=="x" for m in marks),len(marks)]
            yield sid,cwd,None,stamp(ts),state,label,plan,total,"累計步驟",topic(title),extra
    if not found:raise FileNotFoundError()

def collect(home,paths,cards):
    roots={normalize(p) for p in paths}
    result={}
    now=time.time()
    for tool,reader in (("codex",codex),("claude-code",claude),("cursor",cursor),("antigravity",antigravity)):
        rows={}
        ok=True
        try:
            for sid,cwd,branch,at,state,label,plan,count,unit,subject,extra in reader(home,roots):
                if not re.fullmatch("[a-zA-Z0-9-]{6,64}",sid) or not 0<at<1e11:continue
                if not isinstance(branch,str) or not re.fullmatch(r"[A-Za-z0-9_./-]{1,160}",branch):branch=None
                if sid in rows and rows[sid]["at"]>=at:continue
                row=dict(id=sid,tool=tool,workspace=normalize(cwd).split("/")[-1],branch=branch,
                    at=at,state=classify(state,now-at),action=label,plan=plan,count=count_value(count),unit=unit,topic=subject)
                row.update(extra)
                if row["state"] != "active":
                    row.pop("model",None)
                    row.pop("effort",None)
                row["pathKey"]=normalize(cwd)
                row["card"]=attach(row,cards) if row["state"] in ("active","waiting","recent") else None
                rows[sid]=row
        except Exception:
            ok=False
        ordered=sorted(rows.values(),key=lambda x:-x["at"])
        for row in ordered:
            if row["card"] and row["card"]["by"]=="工單分支" and (
                row["state"] not in ("active","recent","waiting") or
                sum(x["branch"]==row["branch"] and x["state"] in ("active","recent","waiting") for x in ordered)!=1):
                row["card"]=None
        result[tool]=dict(ok=ok,sessions=[r for i,r in enumerate(ordered) if i<4 or r["state"] in ("active","waiting","recent")])
    return result

_lock=threading.Lock()
_cache={}
def sample(project,cards):
    with _lock:
        key=normalize(project.resolve())
        if _cache.get("project")!=key:
            _cache.clear()
            _cache["project"]=key
        now=time.monotonic()
        if now-_cache.get("checked",-100)>8:
            try:
                from .paths import has_git
                if not has_git(project):
                    raise FileNotFoundError("Local folder")
                text=subprocess.check_output(["git","-C",str(project),"worktree","list","--porcelain","-z"],
                    creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0),timeout=3).decode("utf8")
                _cache["roots"]=[x[9:] for x in text.split("\0") if x.startswith("worktree ")]
                branches={}
                current=None
                for item in text.split("\0"):
                    if item.startswith("worktree "):current=normalize(item[9:])
                    elif item.startswith("branch refs/heads/") and current:branches[current]=item[18:]
                _cache["branches"]=branches
            except Exception:
                _cache["roots"]=[project]
                _cache["branches"]={}
            _cache["checked"]=now
        if now-_cache.get("read",-100)>3:
            _cache["data"]=collect(Path.home(),_cache["roots"],cards)
            if isinstance(_cache["data"],dict):
                for bucket in _cache["data"].values():
                    for row in bucket["sessions"]:
                        key=row.pop("pathKey",None)
                        current=_cache.get("branches",{}).get(key)
                        if not current:row["branch"]=None
                        elif key!=normalize(project):row["branch"]=current
                        elif current and row.get("branch") and current!=row["branch"]:row["branch"]=None
            _cache["read"]=now
        return _cache["data"]
