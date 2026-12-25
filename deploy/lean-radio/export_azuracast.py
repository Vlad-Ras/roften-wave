"""Create a private, local migration export from a running AzuraCast.
No media is played or downloaded. Never put the output in version control.
Run as an authorized administrator on the old host.
"""
import argparse
import gzip
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import time

DB_CMD=["docker","exec","azuracast","sh","-c",
        'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mariadb -uroot --batch --raw --skip-column-names azuracast -e "$1"',"sh"]
STATIONS=(1,2)

def rows(query):
    raw=subprocess.check_output(DB_CMD+[query],text=True)
    return [json.loads(line) for line in raw.splitlines() if line]

def obj(fields):
    return "JSON_OBJECT("+",".join(f"'{label}',{expr}" for label,expr in fields.items())+")"

def select(fields,from_clause):
    return rows("SELECT "+obj(fields)+" "+from_clause)

def private_write(path,data):
    with path.open("x",encoding="utf-8") as f:json.dump(data,f,ensure_ascii=False,indent=2)

def source_copy(src,dest):
    """Refuse symlinks/non-regular files; copy only existing station material."""
    dest.mkdir()
    for entry in src.rglob("*"):
        rel=entry.relative_to(src)
        target=dest/rel
        st=entry.lstat()
        if stat.S_ISDIR(st.st_mode):target.mkdir(exist_ok=True)
        elif stat.S_ISREG(st.st_mode):shutil.copy2(entry,target)
        else:raise ValueError("Unexpected non-regular station asset")

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("destination",type=Path)
    args=parser.parse_args()
    root=args.destination.resolve()
    os.umask(0o077)
    root.mkdir(mode=0o700,parents=False,exist_ok=False)
    stations=select({k:k for k in (
        "id","short_name","name","frontend_type","backend_type","description","enable_requests",
        "request_delay","request_threshold","enable_streamers","enable_public_page","enable_public_api",
        "is_enabled","timezone","enable_on_demand","enable_on_demand_download","enable_hls",
        "api_history_items","genre","frontend_config","backend_config","branding_config",
        "url","fallback_path","disconnect_deactivate_streamer","max_bitrate","max_mounts","max_hls_streams")},
        "FROM station WHERE id IN (1,2) ORDER BY id")
    if len(stations)!=2:raise ValueError("Both stations must exist")
    playlists=select({k:k for k in (
        "id","station_id","name","description","type","is_enabled","play_per_songs","play_per_minutes",
        "weight","source","include_in_requests","playback_order","is_jingle","play_per_hour_minute",
        "backend_options","include_in_on_demand","avoid_duplicates","remote_type","remote_url","remote_timeout")},
        "FROM station_playlists WHERE station_id IN (1,2) ORDER BY station_id,id")
    membership=select({"membership_id":"m.id","playlist_id":"m.playlist_id","media_id":"m.media_id",
        "weight":"m.weight","last_played":"m.last_played","is_queued":"m.is_queued","folder_id":"m.folder_id",
        "path":"d.path","title":"d.title","artist":"d.artist","album":"d.album","length":"d.length"},
        "FROM station_playlist_media m JOIN station_playlists p ON p.id=m.playlist_id "
        "JOIN station_media d ON d.id=m.media_id WHERE p.station_id IN (1,2) ORDER BY m.playlist_id,m.weight,m.id")
    schedules=select({k:"s."+k for k in ("id","playlist_id","streamer_id","start_time","end_time","start_date","end_date","days","loop_once")},
        "FROM station_schedules s JOIN station_playlists p ON p.id=s.playlist_id WHERE p.station_id IN (1,2) ORDER BY s.id")
    mounts=select({k:k for k in (
        "id","station_id","name","is_default","fallback_mount","enable_autodj","autodj_format","autodj_bitrate",
        "frontend_config","relay_url","is_public","custom_listen_url","display_name","is_visible_on_public_pages",
        "max_listener_duration","intro_path")},
        "FROM station_mounts WHERE station_id IN (1,2) ORDER BY station_id,id")
    folders=select({k:k for k in ("id","station_id","playlist_id","path")},
        "FROM station_playlist_folders WHERE station_id IN (1,2) ORDER BY id")
    recent=select({"station_id":"station_id","media_id":"media_id","artist":"artist","title":"title",
        "when":"UNIX_TIMESTAMP(timestamp_start)"},
        "FROM song_history WHERE station_id IN (1,2) AND timestamp_start>=UTC_TIMESTAMP()-INTERVAL 120 MINUTE ORDER BY timestamp_start")
    queued=select({k:k for k in (
        "id","station_id","playlist_id","media_id","request_id","sent_to_autodj","duration","artist","title",
        "album","timestamp_cued","timestamp_played")},
        "FROM station_queue WHERE is_played=0 AND station_id IN (1,2) ORDER BY timestamp_cued,id")
    raw={"stations":stations,"playlists":playlists,"playlist_membership":membership,"schedules":schedules,
         "mounts":mounts,"folders":folders,"recent_history":recent,"queued":queued,"snapshot_time":time.time()}
    private_write(root/"station-settings.private.json",raw)
    # Full logical snapshot retained solely for local rollback; may contain credentials.
    dump=["docker","exec","azuracast","sh","-c",
          'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mariadb-dump -uroot --single-transaction --skip-lock-tables --quick azuracast']
    proc=subprocess.Popen(dump,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
    with gzip.open(root/"azuracast.private.sql.gz","xb") as f:shutil.copyfileobj(proc.stdout,f)
    if proc.wait()!=0:raise RuntimeError("Database backup failed")
    source_root=Path("/var/lib/docker/volumes/azuracast_station_data/_data")
    for station in stations:
        name=station["short_name"]
        out=root/name;out.mkdir()
        for sub in ("media","playlists"):
            source_copy(source_root/name/sub,out/sub)
    # Portable selection manifest for Christmas, no credentials. Keep archival weights
    # and order; random playback uses an equal random choice (AzuraCast's RAND()).
    christmas=next(p for p in playlists if p["station_id"]==2)
    if (christmas["type"],christmas["source"],christmas["playback_order"])!=("default","songs","random"):
        raise ValueError("Christmas playlist needs an explicit migration rule")
    if schedules:raise ValueError("Schedules require explicit migration")
    items=[x for x in membership if x["playlist_id"]==christmas["id"]]
    available=root/"christmass"/"media"
    for item in items:
        rel=Path(item["path"])
        if rel.is_absolute() or ".." in rel.parts or not (available/rel).is_file():
            raise ValueError("Playlist references an unavailable local asset")
    manifest={"playlist_id":christmas["id"],"order":christmas["playback_order"],
              "playlist_weight":christmas["weight"],"avoid_duplicates":bool(christmas["avoid_duplicates"]),
              "duplicate_prevention_minutes":120,"crossfade_seconds":2,
              "items":items,"queued":[x for x in queued if x["station_id"]==2],
              "seed_history":[x for x in recent if x["station_id"]==2]}
    private_write(root/"christmass"/"playlist.json",manifest)
    print("Export complete: stations",len(stations),"playlist entries",len(items),"schedules",len(schedules),
          "queue",len(manifest["queued"]),"recent history",len(manifest["seed_history"]))

if __name__=="__main__":main()
