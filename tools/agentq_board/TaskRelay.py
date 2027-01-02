"""Ephemeral, claim-scoped Session links; never edits AgentQ or task checkboxes."""
import copy
from . import Checklist
from .paths import is_mine, matches_owner
import json
import re
import time
import threading
from .SessionPulse import stamp,steps
from .SessionReport import read_report, BASE

LIVE={"recent","active","waiting"}
def valid_report(p):
    return isinstance(p,dict) and all(type(p.get(k)) is int for k in ("done","total")) and 0<=p["done"]<=p["total"]<=10000 and p["total"]>0

def plan_event(items):
    size=steps(items)
    if not size or len(items)>10000:return None
    done=[]
    active=[]
    ids=[]
    for index,item in enumerate(items,1):
        text=str(item.get("step") or item.get("content") or item.get("text") or "")
        refs=re.findall(r"(?<![A-Za-z0-9])T[0-9]{3,8}(?![A-Za-z0-9])",text.upper())
        task=refs[0] if len(refs)==1 else None
        ids.append(task)
        if item["status"]=="completed" and task:done.append(task)
        if item["status"]=="in_progress":active.append((task,index))
    current,index=active[0] if len(active)==1 else (None,None)
    return dict(current=current,index=index,done=[t for t in set(done) if done.count(t)==ids.count(t)],size=size)

def receipt(raw,tool):
    if not isinstance(raw,str) or len(raw)>262144:return None
    try:
        raw=raw.strip()
        if raw.startswith("Exit code: 0") and "Output:\n" in raw:raw=raw.split("Output:\n",1)[1]
        data=json.loads(raw)
        if not isinstance(data,dict):return None
        c=data.get("claimed",data)
        if not isinstance(c,dict) or c.get("status")!="in_progress" or not matches_owner(c.get("owner"),tool):return None
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}",str(c.get("id") or "")):return None
        when=stamp(c.get("claimed_at"))
        if when>0:return [c["id"],when]
    except (ValueError,TypeError,RecursionError):pass
    return None

def claim_command(part,tool):
    if part.get("name") not in ("exec_command","Bash","Shell","shell","run_terminal_cmd"):return None
    args=part.get("input") or part.get("arguments")
    if isinstance(args,str):args=json.loads(args)
    if not isinstance(args,dict):return None
    cmd=str(args.get("cmd") or args.get("command") or "").strip()
    match=re.fullmatch(r"""(?:&\s+)?["']?(?:[a-zA-Z0-9_.:\\/-]+[\\/])?python(?:3|\.exe)?["']?\s+-m\s+tools\.agentq\s+(?:--actor\s+[\w/-]+\s+)?(?:next|accept\s+([\w-]+))\s+--agent\s+([\w-]+)(?:\s+--no-branch)?""",cmd)
    if match and match[2]==tool:return match[1] or "*"
    return None

def signals(tool,events):
    calls={}
    plan=claim=None
    last=0
    for e in events:
        p=e.get("payload")
        if not isinstance(p,dict):p={}
        msg=e.get("message")
        parts=msg.get("content") if isinstance(msg,dict) else []
        if not isinstance(parts,list):parts=[]
        for part in [p]+parts:
            if not isinstance(part,dict):continue
            try:
                kind=part.get("type")
                if kind in ("function_call_output","custom_tool_call_output","tool_result"):
                    output=part.get("output",part.get("content"))
                    if isinstance(output,list):
                        output=next((r.get("text") for r in output if isinstance(r,dict) and r.get("type")=="text"),None)
                    found=receipt(output,tool)
                    origin=calls.pop(part.get("call_id") or part.get("tool_use_id"),None)
                    if found and origin in ("*",found[0]) and not part.get("is_error"):claim=found
                if kind not in ("function_call","tool_use"):continue
                call_id=part.get("call_id") or part.get("id")
                if call_id:calls[call_id]=claim_command(part,tool)
                if part.get("name") not in ("update_plan","TodoWrite","todo_write","todoWrite"):continue
                args=part.get("input") or part.get("arguments")
                if isinstance(args,str):args=json.loads(args)
                if not isinstance(args,dict):continue
                result=plan_event(args.get("plan") or args.get("todos"))
                if result:
                    plan=result
                    last=stamp(e.get("timestamp"))
            except (ValueError,TypeError,AttributeError):continue
    return dict(checklist=plan,planAt=last,claim=claim)

def progress(tasks,plan):
    if any(t.get("conflict") or t.get("isolatedOnly") for t in tasks):return None
    known={t["id"]:t for t in tasks}
    if not known or len(known)!=len(tasks):return None
    ids=set((plan or {}).get("done",[]))
    done={k for k,t in known.items() if t.get("checked") or k in ids}
    remaining=set(known)-done
    current=(plan or {}).get("current")
    if current not in remaining:current=None

    return dict(done=len(done),left=len(remaining),total=len(known),current=current,
        title=known[current].get("title") if current else None,
        items=[dict(id=k,title=t.get("title"),state="checked" if t.get("checked") else
                    "reported" if k in ids else "current" if current==k else "pending")
               for k,t in known.items()],
        source="Task 自報與已勾選" if ids & set(known) else "規格已勾選")

def claim_time(card):
    recent=next((stamp(h.get("at")) for h in reversed(card.get("history") or [])
                 if h.get("to")=="in_progress" and h.get("reason") in ("claimed_bounty","accepted_assignment")),0)
    return stamp(card.get("claimedAt")) or recent

def reconcile(memory,agents,snapshot):
    rows=[s for a in agents.values() for s in a.get("sessions",[])]
    for row in rows:
        row["card"]=None
        row.pop("progress",None)
    if snapshot.get("live",{}).get("governanceState")!="synced":return
    active={c["id"]:c for c in snapshot["cards"] if c.get("status")=="in_progress" and c.get("owner") and is_mine(c)}
    for key in list(memory):
        c=active.get(key)
        if not c or memory[key]["owner"]!=c["owner"] or memory[key]["epoch"]!=claim_time(c):memory.pop(key)
    for cid,c in active.items():
        aid=c["owner"].split("/")[-1]
        candidates=[r for r in rows if r["tool"]==aid]
        epoch=claim_time(c)
        explicit=c.get("sessionId")
        assigned=memory.get(cid,{})
        weak=assigned.get("method") in ("唯一工單分支","Session 自報")
        if weak:memory.pop(cid,None)
        branch=c.get("branch")
        if explicit:
            eligible=[r for r in candidates if explicit in (r["id"],aid+"#"+r["id"])]
            method="Session ID"
        else:
            eligible=[r for r in candidates if epoch and r.get("claim")==[cid,epoch]]
            method="認領回執"
            if assigned and not weak and eligible and any(r["id"]!=assigned["sid"] for r in eligible):
                eligible=[]
            if not eligible and (not assigned or weak) and epoch:
                eligible=[r for r in candidates if r.get("report") and r["report"]["card"]==cid
                          and r["report"]["at"]>=epoch and r["state"] in LIVE]
                method="Session 自報"
            if not eligible and assigned and not weak and assigned["method"]=="認領回執":
                eligible=[r for r in candidates if r["id"]==assigned["sid"]]
                method=assigned["method"]
        if len(eligible)!=1:continue
        row=eligible[0]
        if row.get("card"):continue
        if assigned.get("sid")!=row["id"]:
            assigned=dict(owner=c["owner"],epoch=epoch,sid=row["id"],method=method)
        assigned["method"]=method
        memory[cid]=assigned
        plan=row.get("checklist")
        if plan and epoch and row.get("planAt",0)>=epoch:
            assigned["plan"]=plan
        row["card"]=dict(id=cid,title=c.get("title"),by=method)
        tasks=[t for t in snapshot.get("tasks",[]) if cid in (t.get("cardIds") or [])]
        checklist=Checklist.read_progress(row,c)
        if checklist:
            task,n,total=Checklist.current(checklist)
            row["reportState"]=checklist["state"]
            assigned["plan"]=dict(done=checklist["done"],current=task,size=[n,total],index=None)
        row["progress"]=progress(tasks,assigned.get("plan"))
        report=row.get("report")
        if report and report["card"]==cid and epoch and report["at"]>=max(epoch,row.get("planAt",0)):
            task=next((t for t in tasks if t.get("id")==report["current"] and not t.get("conflict") and not t.get("isolatedOnly")),None)
            if task or report["current"]=="-":
                row["plan"]=[report["done"],report["total"]]
                row["reported"]=True
                if task:
                    row["reportedTask"]=task["id"]+" · "+task["title"]
                continue
        if assigned.get("plan"):
            row["plan"]=assigned["plan"]["size"]
            row["stepIndex"]=assigned["plan"]["index"]


class Relay:
    def __init__(self,board):
        self.board=board
        self.condition=threading.Condition()
        self.serial=0
        self.published={}
        self.memory={}
        self.stop=threading.Event()
        self.thread=threading.Thread(target=self.run,daemon=True,name="agent-session-relay")

    def refresh(self):
        from . import SessionPulse
        from .BoardControl import presence
        snap=self.board.snapshot()
        agents=presence(snap["cards"])
        agents["codex"]["recheck"]=Checklist.recheck()
        pulses=copy.deepcopy(SessionPulse.sample(self.board.project,snap["cards"]))
        for aid,agent in agents.items():agent.update(pulses.get(aid,{}))
        for name,agent in agents.items():
            for row in agent.get("sessions",[]):
                row["report"]=read_report(BASE,name,row["id"])
        reconcile(self.memory,agents,snap)
        for agent in agents.values():
            for row in agent.get("sessions",[]):
                plan=row.pop("checklist",None)
                row.pop("claim",None)
                report=row.pop("report",None)
                if report and report["card"]=="-" and not row["card"] and report["at"]>=row.get("planAt",0):
                    row["plan"]=[report["done"],report["total"]]
                    row["reported"]=True
                row.pop("planAt",None)
                if plan and not row["card"] and not row.get("reported"):
                    row["stepIndex"]=plan.get("index")
                    row["plan"]=plan.get("size")
        from . import Capacity
        from .BoardControl import quota_refresh_status
        Capacity.update(agents,snap)
        for aid in ("antigravity","codex"):
            agents[aid]["capacity"]["refresh"]=quota_refresh_status(aid)
        return agents

    def run(self):
        while not self.stop.is_set():
            try:
                result=self.refresh()
            except Exception:
                result={}
            with self.condition:
                self.published=result
                self.serial+=1
                self.condition.notify_all()
            self.stop.wait(3.2)

    def stream(self,h):
        h.send_response(200)
        h.send_header("Content-Type","text/event-stream; charset=utf-8")
        h.send_header("Cache-Control","no-store")
        h.send_header("X-Content-Type-Options","nosniff")
        h.end_headers()
        if h.command=="HEAD":return
        h.connection.settimeout(8)
        seen=0
        while not self.stop.is_set():
            with self.condition:
                self.condition.wait_for(lambda:self.serial!=seen,timeout=10)
                seen=self.serial
                agents=self.published
            packet=json.dumps(dict(agents=agents),ensure_ascii=False,allow_nan=False)
            h.wfile.write(("data: "+packet+"\n\n").encode("utf8"))
            h.wfile.flush()
