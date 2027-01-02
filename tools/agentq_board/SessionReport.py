from .paths import STATE
"""Optional agent-side status signal. Only identifiers, counters and timestamp."""
import json
import re
import sys
import time
import os
from pathlib import Path
from uuid import uuid4

BASE=STATE/"session-reports"

def target(base,tool,sid):
    if tool not in ("codex","claude-code","cursor","antigravity") or not re.fullmatch("[A-Za-z0-9-]{6,64}",sid):
        raise ValueError("invalid identity")
    return base/(tool+"."+sid+".json")

def valid(card,current,done,total):
    return (isinstance(card,str) and re.fullmatch(r"(?:-|[a-zA-Z0-9_-]{2,80})",card)
        and isinstance(current,str) and re.fullmatch(r"(?:-|T[0-9]{3,8})",current)
        and type(done) is int and type(total) is int and 0<=done<=total<=10000 and total>0
        and (done<total or current=="-"))

def publish(base,tool,sid,card,current,done,total):
    p=target(base,tool,sid)
    if not valid(card,current,done,total):raise ValueError("invalid report")
    base.mkdir(exist_ok=True,parents=True)
    temp=p.with_suffix("."+uuid4().hex+".tmp")
    temp.write_text(json.dumps(dict(card=card,current=current,done=done,total=total,at=time.time())),encoding="utf8")
    os.replace(temp,p)

def read_report(base,tool,sid):
    try:
        p=target(base,tool,sid)
        if p.is_symlink() or p.stat().st_size>512:return None
        raw=json.loads(p.read_text(encoding="utf8"))
        if set(raw)!={"card","current","done","total","at"}:return None
        if not 0<=time.time()-raw["at"]<=7200:return None
        if valid(raw["card"],raw["current"],raw["done"],raw["total"]):return raw
    except (KeyError,ValueError,OSError,TypeError):pass
    return None

if __name__=="__main__":
    tool,sid,card,current,done,total=sys.argv[1:]
    publish(BASE,tool,sid,card,current,int(done),int(total))
