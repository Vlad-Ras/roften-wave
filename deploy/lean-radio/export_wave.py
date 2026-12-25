"""Create a consistent private RoftenWave configuration/data migration snapshot."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3

def digest(p):
    h=hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda:f.read(1024*1024),b""):h.update(chunk)
    return h.hexdigest()

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("destination",type=Path)
    args=parser.parse_args()
    root=args.destination.resolve()
    os.umask(0o077);root.mkdir(mode=0o700,parents=False,exist_ok=False)
    project=Path("/opt/roften-wave")
    volume=Path("/var/lib/docker/volumes/roften-wave_wave_data/_data")
    for f in (".env",".production-sha","compose.yaml"):
        shutil.copyfile(project/f,root/f)
        os.chmod(root/f,0o600)
    data=root/"data";data.mkdir(mode=0o700)
    db=data/"wave.sqlite3"
    with sqlite3.connect("file:"+str(volume/"wave.sqlite3")+"?mode=ro",uri=True,timeout=30) as src:
        with sqlite3.connect(db,timeout=30) as dest:
            src.backup(dest,pages=100,sleep=0.1)
            assert dest.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
            users=dest.execute("SELECT COUNT(*) FROM personal_station").fetchone()[0]
            audio=dest.execute("SELECT owner,id,size FROM personal_audio").fetchall()
            counts={t:dest.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in
                    ("settings","history","queue","daily_stats","personal_station","personal_audio","personal_history","personal_queue")}
    # DB-backed audio only; transient provider download cache is regenerated.
    media=data/"personal-audio";media.mkdir()
    for owner,id,expected in audio:
        if not str(owner).isdigit() or not re.fullmatch(r"[a-f0-9]{24}",id):raise ValueError("Invalid asset identity")
        relative=Path(str(owner))/id
        source=volume/"personal-audio"/relative
        if source.is_symlink() or not source.is_file():raise RuntimeError("Personal media missing during snapshot")
        target=media/relative;target.parent.mkdir(exist_ok=True)
        shutil.copyfile(source,target)
        if target.stat().st_size!=expected:raise RuntimeError("Personal media size mismatch during snapshot")
        os.chmod(target,0o600)
    os.chmod(db,0o600)
    manifest={"counts":counts,"uid":10001,"gid":999,
              "files":{str(p.relative_to(root)):{"size":p.stat().st_size,"sha256":digest(p)}
                       for p in root.rglob("*") if p.is_file()}}
    (root/"manifest.json").write_text(json.dumps(manifest,indent=2))
    print("Wave snapshot validated SQLite, stations",users,"personal audio assets",len(audio),
          "rows",counts)

if __name__=="__main__":main()
