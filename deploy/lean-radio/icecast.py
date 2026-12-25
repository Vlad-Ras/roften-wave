"""Generate Icecast config from runtime-only secrets. No secrets in the image."""
import os
import secrets
import xml.etree.ElementTree as ET

def child(parent, name, value=None):
    e=ET.SubElement(parent,name)
    if value is not None:e.text=str(value)
    return e

def main():
    admin=os.environ["RADIO_ADMIN_PASSWORD"]
    live=os.environ["RADIO_LIVE_PASSWORD"]
    fb=os.environ["RADIO_FALLBACK_PASSWORD"]
    for secret in (admin,live,fb):
        if len(secret)<24:raise ValueError("Radio password too short")
    root=ET.Element("icecast")
    child(root,"location","Roften")
    child(root,"admin","radio@localhost")
    child(root,"hostname","roften.ru")
    child(root,"fileserve",1)
    auth=child(root,"authentication")
    child(auth,"source-password",fb)
    child(auth,"relay-password",fb)
    child(auth,"admin-user","radioadmin")
    child(auth,"admin-password",admin)
    lim=child(root,"limits")
    for k,v in {"clients":128,"sources":8,"queue-size":524288,"client-timeout":30,"header-timeout":15,"source-timeout":10,"burst-size":65535}.items():child(lim,k,v)
    sock=child(root,"listen-socket");child(sock,"port",8000);child(sock,"bind-address","0.0.0.0")
    for slug,rate in (("roften",192),("christmass",192)):
        m=child(root,"mount");m.set("type","normal")
        child(m,"mount-name",f"/listen/{slug}/radio.mp3")
        child(m,"username","wave" if slug=="roften" else "disabled");child(m,"password",live if slug=="roften" else secrets.token_urlsafe(32))
        child(m,"fallback-mount",f"/fallback/{slug}.mp3")
        child(m,"fallback-override",1);child(m,"public",0)
        child(m,"stream-name",slug);child(m,"type","audio/mpeg")
        child(m,"mp3-metadata-interval",16000)
        m=child(root,"mount");m.set("type","normal")
        child(m,"mount-name",f"/fallback/{slug}.mp3")
        child(m,"username","fallback");child(m,"password",fb)
        child(m,"public",0);child(m,"hidden",1)
        child(m,"stream-name",slug+" AutoDJ");child(m,"type","audio/mpeg")
        child(m,"mp3-metadata-interval",16000)
    paths=child(root,"paths")
    for k,v in {"basedir":"/usr/share/icecast2","logdir":"/tmp","webroot":"/usr/share/icecast2/web","adminroot":"/usr/share/icecast2/admin","pidfile":"/tmp/icecast.pid"}.items():child(paths,k,v)
    logs=child(root,"logging")
    child(logs,"accesslog","-");child(logs,"errorlog","-");child(logs,"loglevel",2)
    child(child(root,"security"),"chroot",0)
    os.umask(0o077)
    config="/tmp/icecast.xml"
    ET.ElementTree(root).write(config,encoding="utf-8",xml_declaration=True)
    os.execvp("icecast2",["icecast2","-c",config])

if __name__=="__main__":main()
