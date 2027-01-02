from .paths import STATE, matches_owner
"""Agent-side, version-scoped checklist relay. No governance writes."""
from pathlib import Path
import argparse,json,os,re,time
from uuid import uuid4
from .SessionReport import BASE,publish,target
ROOT=Path(__file__).resolve().parent
def describe(card):
    owner=card.get("owner")
    status=card.get("status")
    if card.get("resolution")=="cancelled" or status=="cancelled":
        return "已取消 · "+("曾認領 "+owner if owner else "無現任認領人")
    if status=="draft":return "預指派 · "+card["assignee"] if card.get("assignee") else "草稿未指派"
    if status=="open":return "待 "+card["assignee"]+" 承接" if card.get("assignee") else "待承接"
    if owner:return owner
    for e in reversed(card.get("history") or []):
        if e.get("to")=="open":break
        if e.get("to")=="in_progress" and e.get("reason") in ("claimed_bounty","accepted_assignment") and e.get("actor"):
            return "歷史認領 · "+str(e["actor"])
    return "認領資料缺漏 · 待核對"

def begin(card,agent,sid,ids):
    if card.get("status")!="in_progress" or not matches_owner(card.get("owner"),agent):
        raise ValueError("尚未成功承接此卡")
    assigned=card.get("sessionId")
    if assigned and assigned not in (sid,agent+"#"+sid):raise ValueError("Session 不符")
    if not card.get("claimedAt"):raise ValueError("缺少認領版本")
    if not ids or len(set(ids))!=len(ids) or any(not re.fullmatch("T[0-9]{3,8}",x) for x in ids):
        raise ValueError("清單應使用不重複的 Task ID")
    target(BASE,agent,sid)
    return dict(card=card["id"],agent=agent,sid=sid,epoch=card["claimedAt"],ids=ids,done=[],state="running")

def current(plan):
    pending=[x for x in plan["ids"] if x not in plan["done"]]
    return (pending[0] if pending else "-",len(plan["done"]),len(plan["ids"]))

def complete(plan,task):
    if task!=current(plan)[0] or task not in plan["ids"] or task in plan["done"]:raise ValueError("項目不在清單或已完成")
    plan["done"].append(task)

def checkpoint(plan):
    path=target(BASE,plan["agent"],plan["sid"]).with_suffix(".checklist")
    BASE.mkdir(parents=True,exist_ok=True)
    tmp=path.with_suffix("."+uuid4().hex+".tmp")
    plan["at"]=time.time()
    tmp.write_text(json.dumps(plan),encoding="utf8")
    os.replace(tmp,path)
    task,n,total=current(plan)
    publish(BASE,plan["agent"],plan["sid"],plan["card"],task,n,total)
    return dict(card=plan["card"],session=plan["sid"],current=task,done=n,total=total,left=total-n,state=plan["state"])

def operate(card,agent,sid,ids,action,task=None):
    plan=begin(card,agent,sid,ids)
    path=target(BASE,agent,sid).with_suffix(".checklist")
    if path.is_symlink():raise ValueError("不可使用連結")
    if path.exists():
        old=json.loads(path.read_text(encoding="utf8"))
        if all(old.get(k)==plan[k] for k in ("card","agent","sid","epoch")):
            if set(old["ids"])!=set(ids):raise ValueError("範圍已改變，先核對變更")
            plan=old
        elif action!="start":raise ValueError("認領已變更")
    elif action!="start":raise ValueError("須先建立清單")
    if action=="start" and plan.get("at"):return checkpoint(plan)
    if action=="submit" and len(plan["done"])!=len(plan["ids"]):raise ValueError("尚有未完成項目")
    if plan["state"]!="running" and action in ("focus","done"):raise ValueError("請先恢復執行")
    if action=="done":complete(plan,task)
    if action=="focus":
        if task not in ids or task in plan["done"]:raise ValueError("無法切至此項")
        plan["ids"]=[task]+[i for i in plan["ids"] if i!=task]
    plan["state"]=action if action in ("blocked","handoff","submit") else "running"
    return checkpoint(plan)

def main():
    import http.client
    parser=argparse.ArgumentParser()
    parser.add_argument("action",choices=["start","done","focus","blocked","resume","handoff","submit"])
    parser.add_argument("agent")
    parser.add_argument("sid")
    parser.add_argument("card")
    parser.add_argument("task",nargs="?")
    args=parser.parse_args()
    from .server import health
    start=int(os.getenv("AGENTQ_PORT","8767"))
    port=next((n for n in range(start,min(start+32,65536)) if health(n)),None)
    if port is None:
        raise ValueError("Start the dashboard for this checkout first")
    conn=http.client.HTTPConnection("127.0.0.1",port,timeout=15)
    conn.request("GET","/api/dashboard")
    snap=json.load(conn.getresponse())
    if snap["live"]["governanceState"]!="synced":raise ValueError("請等候治理同步")
    conn.request("GET","/api/control")
    sessions=json.load(conn.getresponse())["agents"][args.agent]["sessions"]
    conn.close()
    if not any(s["id"]==args.sid for s in sessions):raise ValueError("本專案無此 Session")
    card=next(c for c in snap["cards"] if c["id"]==args.card)
    tasks=[t for t in snap["tasks"] if args.card in t.get("cardIds",[])]
    if any(t.get("conflict") or t.get("isolatedOnly") for t in tasks):raise ValueError("需核對工作樹差異")
    ids=[t["id"] for t in tasks if not t.get("checked")]
    print(json.dumps(operate(card,args.agent,args.sid,ids,args.action,args.task)))
if __name__=="__main__":main()

def read_progress(row,card):
    try:
        p=target(BASE,row["tool"],row["id"]).with_suffix(".checklist")
        if p.is_symlink():return None
        plan=json.loads(p.read_text(encoding="utf8"))
        if not isinstance(plan,dict) or not plan["ids"]:return None
        for field in ("ids","done"):
            if not isinstance(plan[field],list) or len(set(plan[field]))!=len(plan[field]):return None
        if (plan["epoch"]!=card.get("claimedAt") or plan["card"]!=card["id"]
              or plan["agent"]!=row["tool"] or plan["sid"]!=row["id"]
              or time.time()-plan["at"]>7200):return None
        if plan["state"] not in ("running","blocked","handoff","submit"):return None
        if not all(re.fullmatch("T[0-9]{3,8}",k) for k in plan["ids"]):return None
        if not set(plan["done"])<=set(plan["ids"]):return None
        return plan
    except (OSError,ValueError,KeyError,TypeError):return None

def recheck():
    try:
        r=json.loads((STATE/"recheck.json").read_text(encoding="utf8"))
        if not re.fullmatch("C-[0-9]+-[0-9]+",r["card"]) or not re.fullmatch("[a-z0-9-]+",r["reviewer"]) or not re.fullmatch("[0-9a-f]{40}",r["version"]):return None
        return r
    except (OSError,ValueError,KeyError,TypeError):return None
