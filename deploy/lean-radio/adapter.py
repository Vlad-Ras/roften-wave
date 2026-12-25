"""A small read-only status and authenticated metadata compatibility API."""
import base64
import hmac
import html
import json
import os
import re
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STATIONS={"1":"roften","2":"christmass"}
ORIGIN="http://icecast:8000"

def station_id(value):
    return value if value in STATIONS else next((k for k,v in STATIONS.items() if v==value),None)

def valid_text(value):
    return " ".join(value.split())[:255] if isinstance(value,str) else ""

def mount(slug,fallback=False):
    return f"/fallback/{slug}.mp3" if fallback else f"/listen/{slug}/radio.mp3"

def admin_request(path,timeout=4):
    secret=os.environ["RADIO_ADMIN_PASSWORD"]
    encoded=base64.b64encode(f"radioadmin:{secret}".encode()).decode()
    request=urllib.request.Request(ORIGIN+path,headers={"Authorization":"Basic "+encoded})
    with urllib.request.urlopen(request,timeout=timeout) as response:
        data=response.read(1024*1024+1)
        if len(data)>1024*1024:raise ValueError("Response too large")
        return data

def fetch_sources():
    tree=ET.fromstring(admin_request("/admin/stats"))
    return {s.get("mount"): {v.tag:v.text for v in s} for s in tree.findall("source")}

def count(s):
    try:return max(0,int(s.get("listeners",0)))
    except (ValueError,TypeError):return 0

def snapshot(id,sources):
    slug=STATIONS[id]
    # Icecast can retain a configured-mount placeholder after a listener or
    # source disconnects. It lacks stream_start/source_ip and is not live.
    def active(value):
        return value if value and value.get("stream_start") and value.get("source_ip") else None
    live=active(sources.get(mount(slug)))
    backup=active(sources.get(mount(slug,True)))
    current=live or backup or {}
    title=valid_text(current.get("title",""))
    artist=valid_text(current.get("artist",""))
    text=" — ".join(v for v in (artist,title) if v)
    # Unique listeners cannot be safely distinguished behind a reverse proxy.
    return {"station":{"id":int(id),"shortcode":slug,"name":slug,
        "listen_url":mount(slug),"mounts":[{"path":mount(slug),"format":"mp3","is_default":True}]},
        "is_online":bool(live or backup),"live":{"is_live":bool(live),"streamer_name":"Roften Wave" if live else ""},
        "now_playing":{"song":{"text":text,"artist":artist,"title":title}},
        "listeners":{"current":count(live or {})+count(backup or {}),"unique":None}}

def metadata_update(id,artist,title):
    slug=STATIONS[id]
    song=" — ".join(v for v in (artist,title) if v)
    path="/admin/metadata?"+urllib.parse.urlencode({"mount":mount(slug),"mode":"updinfo","song":song,"charset":"UTF-8"})
    # Wave publishes after its first PCM frame; Icecast source may not yet be ready.
    deadline=time.monotonic()+3
    while True:
        try:
            reply=ET.fromstring(admin_request(path,timeout=0.6))
            if reply.findtext("return")=="1":return
        except (OSError,ValueError,ET.ParseError):pass
        if time.monotonic()>=deadline:raise RuntimeError("Live source unavailable")
        time.sleep(0.25)

class Handler(BaseHTTPRequestHandler):
    server_version="RoftenRadio"
    def log_message(self,format,*args):
        # No request paths or Authorization headers in logs.
        pass
    def send(self,status,data,mime="application/json; charset=utf-8"):
        payload=json.dumps(data,ensure_ascii=False).encode() if mime.startswith("application/json") else data.encode()
        self.send_response(status);self.send_header("Content-Type",mime);self.send_header("Content-Length",str(len(payload)))
        self.send_header("Cache-Control","no-store");self.end_headers();self.wfile.write(payload)
    def do_GET(self):
        path=urllib.parse.urlsplit(self.path).path
        if path=="/health":
            try:fetch_sources()
            except Exception:return self.send(503,{"ok":False})
            return self.send(200,{"ok":True})
        if path=="/api/nowplaying" or path.startswith("/api/nowplaying/"):
            id=None if path=="/api/nowplaying" else station_id(path.removeprefix("/api/nowplaying/"))
            if path!="/api/nowplaying" and id is None:return self.send(404,{"error":"unknown station"})
            try:
                sources=fetch_sources()
                return self.send(200,snapshot(id,sources) if id else [snapshot(k,sources) for k in STATIONS])
            except Exception:return self.send(503,{"error":"stream status unavailable"})
        m=re.fullmatch(r"/public/(roften|christmass)(?:/(playlist\.(?:m3u|pls)))?/?",path)
        if m:
            slug,kind=m.groups();stream=mount(slug)
            if kind=="playlist.m3u":
                return self.send(200,"#EXTM3U\nhttps://roften.ru"+stream+"\n","audio/x-mpegurl")
            if kind=="playlist.pls":
                return self.send(200,"[playlist]\nNumberOfEntries=1\nFile1=https://roften.ru"+stream+"\nVersion=2\n","audio/x-scpls")
            return self.send(200,'<!doctype html><meta charset="utf-8"><title>'+html.escape(slug)+'</title><h1>'+html.escape(slug)+'</h1><audio controls preload="none" src="'+stream+'"></audio>','text/html; charset=utf-8')
        return self.send(404,{"error":"not found"})
    def do_POST(self):
        m=re.fullmatch(r"/api/station/([^/]+)/nowplaying/update",urllib.parse.urlsplit(self.path).path)
        if not m or station_id(m.group(1)) is None:return self.send(404,{"error":"not found"})
        secret=os.environ["RADIO_API_KEY"]
        value=self.headers.get("Authorization","")
        if not hmac.compare_digest(value.encode(),("Bearer "+secret).encode()):return self.send(401,{"error":"unauthorized"})
        try:
            n=int(self.headers.get("Content-Length","0"))
            if not 0<n<=4096:raise ValueError
            self.connection.settimeout(5)
            data=json.loads(self.rfile.read(n))
            artist=valid_text(data.get("artist"));title=valid_text(data.get("title"))
            if not (artist or title):raise ValueError
        except (ValueError,TypeError,AttributeError,OSError):return self.send(400,{"error":"invalid metadata"})
        try:
            metadata_update(station_id(m.group(1)),artist,title)
        except Exception:return self.send(503,{"error":"live source unavailable"})
        return self.send(200,{"success":True})

if __name__=="__main__":
    if len(os.environ["RADIO_API_KEY"])<24:raise ValueError("Radio API key too short")
    ThreadingHTTPServer(("0.0.0.0",8080),Handler).serve_forever()
