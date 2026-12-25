"""Local-only Christmas selector with 120-minute duplicate prevention.
The private manifest records original playlist order/weights. AzuraCast random
mode chooses uniformly (ORDER BY RAND()), not weighted by membership order.
"""
import fcntl
import json
import os
from pathlib import Path
import random
import sys
import time

def normalized(value):
    return " ".join((value or "").split()).casefold()

def matches(item,other):
    if item.get("media_id") is not None and item.get("media_id")==other.get("media_id"):return True
    for field in ("artist","title"):
        a,b=normalized(item.get(field)),normalized(other.get(field))
        if a and a==b:return True
    return False

def choose_track(items,recent,queue,now,window=120,avoid=True,choice=random.choice):
    by_id={x["media_id"]:x for x in items}
    while queue:
        item=by_id.get(queue.pop(0))
        if item is not None:return item
    if not items:return None
    blocked=[x for x in recent if float(x.get("when") or 0)>=now-window*60]
    valid=[x for x in items if not any(matches(x,y) for y in blocked)] if avoid else items
    return choice(valid or items)

def resolve_item(item,root):
    rel=Path(item["path"])
    if rel.is_absolute() or ".." in rel.parts or "\n" in str(rel) or "\r" in str(rel):
        raise ValueError("Invalid media path")
    path=(root/rel).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise ValueError("Media unavailable")
    return path

def annotation(value):
    return json.dumps(" ".join((value or "").split())[:255],ensure_ascii=False)

def select(manifest_path,media_root,state_dir):
    manifest=json.loads(manifest_path.read_text())
    if manifest["order"]!="random":raise ValueError("Unsupported playlist order")
    items=[]
    for item in manifest["items"]:
        try:resolve_item(item,media_root);items.append(item)
        except (ValueError,OSError):pass
    if not items:return ""
    state_dir.mkdir(exist_ok=True,parents=True)
    state_path=state_dir/"christmas-state.json"
    with (state_dir/"christmas.lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        if state_path.exists():state=json.loads(state_path.read_text())
        else:
            state={"recent":manifest.get("seed_history",[]),
                   "queue":[x["media_id"] for x in manifest.get("queued",[]) if x.get("media_id") is not None]}
        now=time.time();window=int(manifest["duplicate_prevention_minutes"])
        recent=[x for x in state["recent"] if float(x.get("when") or 0)>=now-window*60]
        selected=choose_track(items,recent,state["queue"],now,window,bool(manifest["avoid_duplicates"]))
        if selected is None:return ""
        state["recent"]=recent+[{"media_id":selected["media_id"],"artist":selected.get("artist"),"title":selected.get("title"),"when":now}]
        tmp=state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state,ensure_ascii=False))
        os.replace(tmp,state_path)
        path=resolve_item(selected,media_root)
        return "annotate:title="+annotation(selected.get("title"))+",artist="+annotation(selected.get("artist"))+":"+str(path)

if __name__=="__main__":
    try:
        # Fixed mounted paths; no external URL can be supplied.
        print(select(Path("/media/playlist.json"),Path("/media/media"),Path("/state")))
    except (OSError,ValueError,TypeError,KeyError):
        print("",end="")
        sys.exit(1)
