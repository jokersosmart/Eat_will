from .paths import STATE
"""Local, account-window observations. No credentials or provider requests."""
from datetime import datetime,timezone
import json
import time
from pathlib import Path

def number(x):
    return type(x) in (float,int) and 0<=x<1e11

def windows(items,at,source):
    if not number(at) or not at:return
    values=[]
    for minutes,used,reset in items:
        if not number(used) or used>100 or not number(minutes) or minutes<1:return
        if not (reset is None and used==0) and not number(reset):return
        values.append(dict(minutes=minutes,remaining=round(100-used,2),reset=reset))
    if len({x['minutes'] for x in values})!=len(values):return
    if values:return dict(at=at,windows=values,source=source)

def iso_ts(value):
    if not isinstance(value,str) or not value.strip():return None
    try:
        d=datetime.fromisoformat(value.strip().replace("Z","+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:return None
    ts=d.astimezone(timezone.utc).timestamp()
    return ts if number(ts) and ts>0 else None

def antigravity(data,at,group="Gemini Models"):
    if not isinstance(data,dict) or data.get("status")!="SUCCESS":return None
    cmd=data.get("command")
    if not isinstance(cmd,dict) or cmd.get("name")!="usage":return None
    inner=cmd.get("data")
    if not isinstance(inner,dict) or not isinstance(inner.get("groups"),list):return None
    target=next((g for g in inner["groups"] if isinstance(g,dict) and g.get("name")==group),None)
    if not target or not isinstance(target.get("buckets"),list):return None
    by_win={}
    for b in target["buckets"]:
        if not isinstance(b,dict):return None
        w=b.get("window")
        if w not in ("5h","weekly") or w in by_win:return None
        rf=b.get("remaining_fraction")
        if type(rf) not in (float,int) or not 0<=rf<=1:return None
        raw_reset=b.get("reset_time")
        if raw_reset in (None,""):
            if rf!=1:return None
            reset=None
        else:
            reset=iso_ts(raw_reset)
            if not reset:return None
        by_win[w]=(300 if w=="5h" else 10080,round((1-rf)*100,6),reset)
    items=[by_win[w] for w in ("5h","weekly") if w in by_win]
    return windows(items,at,"Antigravity CLI")

def codex_rpc(data,at):
    if not isinstance(data,dict):return None
    limits=data.get("rateLimits") if "rateLimits" in data else (data.get("result") or {}).get("rateLimits") if isinstance(data.get("result"),dict) else None
    if not isinstance(limits,dict):return None
    items=[]
    for key in ("primary","secondary"):
        w=limits.get(key)
        if not isinstance(w,dict):continue
        mins=w.get("windowDurationMins") if "windowDurationMins" in w else w.get("windowDurationMinutes")
        used=w.get("usedPercent")
        raw_reset=w.get("resetsAt") if "resetsAt" in w else w.get("resetAt")
        reset=None if raw_reset in (None,"") and type(used) in (float,int) and used==0 else raw_reset
        items.append((mins,used,reset))
    items.sort(key=lambda x:x[0] if number(x[0]) else 0)
    q=windows(items,at,"Codex CLI")
    if q:
        q["limited"]=bool(limits.get("rateLimitReachedType") or limits.get("spendControlReached"))
    return q

def extract(events,stamp):
    latest=None
    for event in events:
        p=event.get("payload")
        if event.get("type")!="event_msg" or not isinstance(p,dict) or p.get("type")!="token_count":continue
        limits=p.get("rate_limits")
        if not isinstance(limits,dict) or limits.get("limit_id")!="codex":continue
        try:
            at=stamp(event.get("timestamp"))
            if not number(at) or (latest and latest["at"]>=at):continue
            q=windows([(w.get("window_minutes"),w.get("used_percent"),w.get("resets_at"))
                       for w in (limits.get("primary"),limits.get("secondary")) if isinstance(w,dict)],at,"Codex Session")
            if q:
                q["limited"]=bool(limits.get("rate_limit_reached_type") or limits.get("spend_control_reached"))
                latest=q
        except (ValueError,TypeError,OverflowError):continue
    return latest

def claude(data,at):
    limits=data.get("rate_limits")
    if not isinstance(limits,dict):return
    return windows([(n,limits[key].get("used_percentage"),limits[key].get("resets_at"))
        for key,n in (("five_hour",300),("seven_day",10080)) if isinstance(limits.get(key),dict)],at,"Claude Code 狀態列")

def summary(info,q,now,wip):
    rows=info.get("sessions",[])
    age=now-max((r.get("at",0) for r in rows),default=0)
    fresh=[r for r in rows if 0<=now-r.get("at",0)<=120]
    states={r.get("state") for r in fresh}
    live=bool(fresh) and info.get("ok") and age>=0
    heartbeat="讀取失敗" if not info.get("ok") else "無訊號" if not rows else "時間異常" if age<0 else (str(int(age))+" 秒前" if live else "超過 2 分鐘")
    busy=bool(info.get("tasks"))
    state=("阻塞中" if any(r.get("reportState")=="blocked" for r in fresh) else
           "等確認" if "waiting" in states else "執行中" if "active" in states else
           "近期活動" if "recent" in states else "已有工單" if busy else
           "閒置" if live and states<= {"idle","done"} else "待確認")
    valid=q and 0<=now-q["at"]<=900 and all((x["reset"] is None and x["remaining"]==100) or (number(x["reset"]) and x["reset"]>now) for x in q["windows"])
    shown=q["windows"] if valid else []
    lowest=min((x["remaining"] for x in shown),default=None)
    rank,label="ready","可優先考慮"
    if wip>=3:rank,label="stop","實作暫停 · 驗收滿額"
    elif info.get("running") is not True:rank,label="stop","先確認工具"
    elif valid and (lowest==0 or q.get("limited")):rank,label="stop","額度受限"
    elif busy or state in ("執行中","阻塞中","等確認"):rank,label="stop","已占用"
    elif not live or state!="閒置":rank,label="check","先確認空閒"
    elif not valid or len(shown)<2:rank,label="check","先確認額度"
    elif lowest<=10:rank,label="check","額度偏低"
    # 2026-12-18: stale snapshots stay visible (display only; rank above still uses fresh data only)
    last=[dict(x,passed=bool(number(x["reset"]) and x["reset"]<=now)) for x in q["windows"]] if q and not valid else []
    return dict(heartbeat=heartbeat,state=state,rank=rank,label=label,windows=shown,last=last,
                source=q["source"] if q else None,at=q["at"] if q else None)

def update(agents,snap):
    now=time.time()
    wip=sum(c.get("status")=="in_review" for c in snap["cards"])
    for aid,a in agents.items():
        readings=[s.pop("quotaSample",None) for s in a.get("sessions",[])]
        if aid=="codex":readings.append(read_codex())
        q=max(filter(None,readings),key=lambda x:x["at"],default=None)
        if aid=="claude-code":q=read_claude()
        if aid=="antigravity":q=read_antigravity()
        a["capacity"]=summary(a,q,now,wip)
        if snap.get("live",{}).get("governanceState")!="synced":
            a["capacity"].update(rank="check",label="等候同步")

DROP=STATE

def save_claude(data):
    import os,uuid
    q=claude(data,time.time())
    if not q:return
    DROP.mkdir(exist_ok=True)
    tmp=DROP/(uuid.uuid4().hex+".tmp")
    tmp.write_text(json.dumps(q),encoding="utf8")
    os.replace(tmp,DROP/"claude-windows.json")

def read_claude():
    p=DROP/"claude-windows.json"
    try:
        if p.is_symlink() or p.stat().st_size>2048:return
        q=json.loads(p.read_text(encoding="utf8"))
        src=q.get("source") if q.get("source") in ("Claude Code 狀態列","Claude 桌面 App（get_usage）") else "Claude Code 狀態列"
        return windows([(w["minutes"],100-w["remaining"],w["reset"]) for w in q["windows"]],q["at"],src)
    except (OSError,ValueError,KeyError,TypeError):return

def save_antigravity(data):
    import os,uuid
    q=antigravity(data,time.time())
    if not q:return False
    DROP.mkdir(exist_ok=True)
    tmp=DROP/(uuid.uuid4().hex+".tmp")
    tmp.write_text(json.dumps(q),encoding="utf8")
    os.replace(tmp,DROP/"antigravity-windows.json")
    return True

def read_antigravity():
    p=DROP/"antigravity-windows.json"
    try:
        if p.is_symlink() or p.stat().st_size>2048:return
        q=json.loads(p.read_text(encoding="utf8"))
        return windows([(w["minutes"],round(100-w["remaining"],6),w["reset"]) for w in q["windows"]],q["at"],"Antigravity CLI")
    except (OSError,ValueError,KeyError,TypeError):return

def save_codex(data):
    import os,uuid
    q=codex_rpc(data,time.time())
    if not q:return False
    DROP.mkdir(exist_ok=True)
    tmp=DROP/(uuid.uuid4().hex+".tmp")
    tmp.write_text(json.dumps(q),encoding="utf8")
    os.replace(tmp,DROP/"codex-windows.json")
    return True

def read_codex():
    p=DROP/"codex-windows.json"
    try:
        if p.is_symlink() or p.stat().st_size>2048:return
        q=json.loads(p.read_text(encoding="utf8"))
        res=windows([(w["minutes"],round(100-w["remaining"],6),w["reset"]) for w in q["windows"]],q["at"],"Codex CLI")
        if res:res["limited"]=bool(q.get("limited"))
        return res
    except (OSError,ValueError,KeyError,TypeError):return

if __name__=="__main__":
    import sys
    if sys.argv[1:]==["--claude-status"]:
        save_claude(json.load(sys.stdin))
    elif sys.argv[1:]==["--agy-usage"]:
        if not save_antigravity(json.load(sys.stdin)):
            sys.exit(1)
    elif sys.argv[1:]==["--codex-rpc"]:
        if not save_codex(json.load(sys.stdin)):
            sys.exit(1)
