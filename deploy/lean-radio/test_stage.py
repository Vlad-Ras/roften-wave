"""Isolated stage smoke tests. Source transmits silence only, never provider music."""
import json
import os
import pathlib
import subprocess
import threading
import time
import urllib.error
import urllib.request

base="http://127.0.0.1:18061"
ice="http://127.0.0.1:18060"
env_file="/var/tmp/roften-lean-radio-runtime/stage.env"
env=dict(line.split("=",1) for line in pathlib.Path(env_file).read_text().splitlines() if "=" in line)
def request(path,body=None,key=None):
    data=json.dumps(body).encode() if body is not None else None
    headers={"Content-Type":"application/json"} if data else {}
    if key:headers["Authorization"]="Bearer "+key
    r=urllib.request.Request(base+path,data=data,headers=headers)
    with urllib.request.urlopen(r,timeout=8) as response:
        return response.status,json.load(response)

def wait_for(predicate,timeout=20):
    end=time.monotonic()+timeout
    while time.monotonic()<end:
        try:
            if predicate():return
        except (OSError,ValueError):pass
        time.sleep(0.25)
    raise AssertionError("State did not converge")

def status(id=1):
    return request(f"/api/nowplaying/{id}")[1]

def start_source():
    # Override the Wave image entrypoint; no app or bot starts, no production credentials.
    code="""import os,subprocess
url='icecast://wave:'+os.environ['RADIO_LIVE_PASSWORD']+'@icecast:8000/listen/roften/radio.mp3'
cmd=['ffmpeg','-hide_banner','-loglevel','quiet','-nostdin','-re','-f','lavfi','-i','anullsrc=r=44100:cl=stereo','-t','14','-codec:a','libmp3lame','-b:a','192k','-content_type','audio/mpeg','-ice_name','Roften Stage Silence','-f','mp3',url]
raise SystemExit(subprocess.run(cmd,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode)
"""
    return subprocess.Popen(["docker","run","--rm","--name","roften-lean-radio-stage-source","--cap-drop=ALL","--security-opt=no-new-privileges","--network","roften-lean-radio-stage_default","--env-file",env_file,"--entrypoint","python","roften-wave:production","-c",code],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)

wait_for(lambda:status(1)["is_online"] and status(2)["is_online"])
assert not status()["live"]["is_live"] and not status(2)["live"]["is_live"]
assert status()["listeners"]["unique"] is None
print("PASS both idle stations and honest listener count",flush=True)
for slug in ("roften","christmass"):
    with urllib.request.urlopen(ice+f"/listen/{slug}/radio.mp3",timeout=8) as resp:
        assert resp.headers.get_content_type()=="audio/mpeg"
        assert len(resp.read(512))==512
assert not status(1)["live"]["is_live"] and not status(2)["live"]["is_live"]
print("PASS existing paths expose actual MP3 format (silence)",flush=True)
try:
    request("/api/station/1/nowplaying/update",{"artist":"Stage","title":"Silence"},"wrong")
    raise AssertionError("unauthenticated update accepted")
except urllib.error.HTTPError as ex:
    assert ex.code==401
print("PASS metadata authentication rejects wrong key",flush=True)
received=[0]; errors=[]; go=threading.Event()
def read_stream():
    try:
        with urllib.request.urlopen(ice+"/listen/roften/radio.mp3",timeout=7) as r:
            go.set()
            until=time.monotonic()+22
            while time.monotonic()<until:
                data=r.read(1024)
                if not data:raise AssertionError("unexpected stream EOF")
                received[0]+=len(data)
    except Exception as e:errors.append(type(e).__name__)
thread=threading.Thread(target=read_stream,daemon=True);thread.start()
assert go.wait(8)
wait_for(lambda:status()["listeners"]["current"]>=1)
source=start_source()
try:
    wait_for(lambda:status()["live"]["is_live"],8)
    assert request("/api/station/1/nowplaying/update",{"artist":"Stage","title":"Silence"},env["RADIO_API_KEY"])[0]==200
    wait_for(lambda:"Stage" in status()["now_playing"]["song"]["text"])
    assert status()["listeners"]["current"]>=1
    print("PASS live source and metadata actual status",flush=True)
    assert source.wait(timeout=20)==0
    wait_for(lambda:status()["is_online"] and not status()["live"]["is_live"])
    thread.join(timeout=20)
    assert not thread.is_alive() and not errors and received[0]>10000
    print("PASS listener stayed connected through live and return to fallback",flush=True)
    source=start_source()
    wait_for(lambda:status()["live"]["is_live"],10)
    print("PASS live reconnected after source exit",flush=True)
finally:
    subprocess.run(["docker","stop","-t","2","roften-lean-radio-stage-source"],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
wait_for(lambda:status()["is_online"] and not status()["live"]["is_live"])
assert not status(2)["live"]["is_live"]
print("Stage smoke checks passed",flush=True)
