from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
import hashlib
import hmac
from pathlib import Path
import re
import secrets
import time
from urllib.parse import parse_qsl

from .db import Store

STATION_LIMIT = 20
STORAGE_LIMIT = 5_000_000_000
AUDIO_FORMATS = "mp3,mov,ogg,flac,wav,aac"
NICKNAME = re.compile(r"[A-Za-z0-9_]{3,16}")


class StationError(ValueError):
    pass


@dataclass(frozen=True)
class Station:
    owner: int
    nickname: str
    handle: str
    status: str
    revision: int


@dataclass(frozen=True)
class Audio:
    id: str
    title: str
    size: int


class PersonalStations:
    def __init__(self, store: Store, directory: Path, *, quota: int = STORAGE_LIMIT):
        self.store = store
        self.directory = directory
        self.quota = quota
        self.uploads: set[int] = set()
        self.listeners: set[int] = set()
        self.interruptions: dict[int, int] = {}
        with self.store.lock:
            self.store.connection.executescript("""
                CREATE TABLE IF NOT EXISTS personal_station (
                    owner INTEGER PRIMARY KEY,
                    nickname TEXT NOT NULL,
                    handle TEXT NOT NULL,
                    status TEXT NOT NULL,
                    revision INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS personal_azura (
                    owner INTEGER PRIMARY KEY,
                    station_id INTEGER NOT NULL UNIQUE,
                    shortcode TEXT NOT NULL UNIQUE,
                    ready INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS personal_audio (
                    owner INTEGER NOT NULL,
                    id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    provider_url TEXT,
                    PRIMARY KEY(owner, id)
                );
                CREATE TABLE IF NOT EXISTS personal_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    owner INTEGER NOT NULL,
                    audio_id TEXT NOT NULL,
                    play_now INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS personal_queue_owner ON personal_queue(owner, play_now, id);
                CREATE UNIQUE INDEX IF NOT EXISTS personal_provider_url ON personal_audio(owner, provider_url);
                CREATE TABLE IF NOT EXISTS personal_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    owner INTEGER NOT NULL,
                    title TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS personal_history_owner ON personal_history(owner, id);
            """)

    @contextmanager
    def transaction(self):
        with self.store.lock:
            db = self.store.connection
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def station(self, owner: int) -> Station | None:
        with self.store.lock:
            row = self.store.connection.execute(
                "SELECT * FROM personal_station WHERE owner=?", (owner,)
            ).fetchone()
        return Station(**dict(row)) if row else None

    def active(self, owner: int) -> Station:
        station = self.station(owner)
        if station is None or station.status != "active":
            raise StationError("Личная станция недоступна.")
        return station

    def stations(self) -> list[Station]:
        with self.store.lock:
            rows = self.store.connection.execute(
                "SELECT * FROM personal_station WHERE status IN ('pending', 'active', 'disabled') ORDER BY owner"
            ).fetchall()
        return [Station(**dict(row)) for row in rows]

    def request(self, owner: int, nickname: str, handle: str) -> Station:
        nickname = nickname.strip()
        if not NICKNAME.fullmatch(nickname):
            raise StationError("Введи ник Minecraft: от 3 до 16 латинских букв, цифр или _.")
        with self.transaction() as db:
            prior = self.station(owner)
            if prior and prior.status != "rejected":
                raise StationError("Заявка или личная станция уже есть.")
            db.execute("""
                INSERT INTO personal_station(owner,nickname,handle,status) VALUES(?,?,?,'pending')
                ON CONFLICT(owner) DO UPDATE SET nickname=excluded.nickname,handle=excluded.handle,
                    status='pending',revision=personal_station.revision+1
            """, (owner, nickname, handle))
            return self.station(owner)

    def decide(self, owner: int, revision: int, approve: bool) -> Station:
        with self.transaction() as db:
            current = self.station(owner)
            if current is None or current.status != "pending" or current.revision != revision:
                raise StationError("Эта заявка уже обработана.")
            if approve:
                count = db.execute(
                    "SELECT count(*) FROM personal_station WHERE status IN ('active', 'disabled')"
                ).fetchone()[0]
                if count >= STATION_LIMIT:
                    raise StationError("Все 20 мест уже выданы.")
            status = "active" if approve else "rejected"
            db.execute(
                "UPDATE personal_station SET status=?, revision=revision+1 WHERE owner=?", (status, owner)
            )
            return self.station(owner)

    def set_enabled(self, owner: int, revision: int, enabled: bool) -> Station:
        with self.transaction() as db:
            row = self.station(owner)
            expected = "disabled" if enabled else "active"
            if row is None or row.status != expected or row.revision != revision:
                raise StationError("Состояние уже изменилось. Открой список станций заново.")
            db.execute("UPDATE personal_station SET status=?, revision=revision+1 WHERE owner=?",
                       ("active" if enabled else "disabled", owner))
            return self.station(owner)

    def rotate_access(self, owner: int) -> Station:
        with self.transaction() as db:
            self.active(owner)
            db.execute("UPDATE personal_station SET revision=revision+1 WHERE owner=?", (owner,))
            return self.station(owner)

    def path(self, owner: int, audio_id: str) -> Path:
        return self.directory / str(owner) / audio_id

    def used(self, owner: int) -> int:
        with self.store.lock:
            return self.store.connection.execute(
                "SELECT coalesce(sum(size),0) FROM personal_audio WHERE owner=?", (owner,)
            ).fetchone()[0]

    def library(self, owner: int, *, offset: int = 0, limit: int = 9) -> list[Audio]:
        with self.store.lock:
            self.active(owner)
            rows = self.store.connection.execute(
                "SELECT id,title,size FROM personal_audio WHERE owner=? ORDER BY title,id LIMIT ? OFFSET ?",
                (owner, limit, offset),
            ).fetchall()
        return [Audio(**dict(row)) for row in rows]

    def audio(self, owner: int, audio_id: str) -> Audio:
        row = self.store.connection.execute(
            "SELECT id,title,size FROM personal_audio WHERE owner=? AND id=?", (owner, audio_id)
        ).fetchone()
        if row is None:
            raise StationError("Трек не найден в твоей медиатеке.")
        return Audio(**dict(row))

    def remove_untracked_files(self) -> None:
        with self.store.lock:
            for path in self.directory.glob("*/*"):
                if not path.parent.name.isdigit() or path.is_symlink() or not path.is_file():
                    continue
                if not re.fullmatch(r"[a-f0-9]{24}(?:\.partial)?", path.name):
                    continue
                row = self.store.connection.execute(
                    "SELECT 1 FROM personal_audio WHERE owner=? AND id=?",
                    (int(path.parent.name), path.name),
                ).fetchone()
                if not row:
                    path.unlink(missing_ok=True)

    async def upload(self, owner: int, title: str, chunks: AsyncIterator[bytes],
                     *, declared_size: int | None = None) -> Audio:
        station = self.active(owner)
        if owner in self.uploads:
            raise StationError("Дождись завершения предыдущей загрузки.")
        remaining = self.quota - self.used(owner)
        if remaining <= 0 or (declared_size is not None and declared_size > remaining):
            raise StationError("На станции не хватает места. Удали трек и попробуй снова.")
        self.uploads.add(owner)
        audio_id = secrets.token_hex(12)
        destination = self.path(owner, audio_id)
        partial = destination.with_suffix(".partial")
        size = 0
        committed = False
        try:
            destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            async with asyncio.timeout(900):
                with partial.open("xb") as file:
                    async for chunk in chunks:
                        self.active(owner)
                        if size + len(chunk) > remaining:
                            raise StationError("Файл превышает оставшееся место на станции.")
                        file.write(chunk)
                        size += len(chunk)
            if not size or not await is_audio(partial):
                raise StationError("Файл не распознан как поддерживаемое аудио.")
            label = (title.strip() or "Трек")[:120]
            with self.transaction() as db:
                if not self.can_stream(owner, station.revision):
                    raise StationError("Доступ к станции изменился. Повтори загрузку.")
                if self.used(owner) + size > self.quota:
                    raise StationError("Файл превышает оставшееся место на станции.")
                partial.replace(destination)
                db.execute("INSERT INTO personal_audio(owner,id,title,size) VALUES(?,?,?,?)",
                           (owner, audio_id, label, size))
            committed = True
            return Audio(audio_id, label, size)
        finally:
            self.uploads.discard(owner)
            partial.unlink(missing_ok=True)
            if not committed:
                destination.unlink(missing_ok=True)

    def remove_audio(self, owner: int, audio_id: str) -> None:
        if owner in self.listeners or owner in self.uploads:
            raise StationError("Останови прослушивание и дождись завершения загрузки.")
        with self.transaction() as db:
            self.active(owner)
            self.audio(owner, audio_id)
            self.path(owner, audio_id).unlink(missing_ok=True)
            db.execute("DELETE FROM personal_queue WHERE owner=? AND audio_id=?", (owner, audio_id))
            db.execute("DELETE FROM personal_audio WHERE owner=? AND id=?", (owner, audio_id))

    def associate(self, owner: int, audio_id: str, url: str) -> None:
        with self.transaction() as db:
            self.active(owner)
            self.audio(owner, audio_id)
            db.execute("UPDATE personal_audio SET provider_url=NULL WHERE owner=? AND provider_url=?", (owner, url))
            db.execute("UPDATE personal_audio SET provider_url=? WHERE owner=? AND id=?", (url, owner, audio_id))

    def find_url(self, owner: int, url: str) -> Audio | None:
        with self.store.lock:
            self.active(owner)
            row = self.store.connection.execute(
                "SELECT id,title,size FROM personal_audio WHERE owner=? AND provider_url=?", (owner, url)
            ).fetchone()
        return Audio(**dict(row)) if row else None

    def enqueue(self, owner: int, audio_id: str, *, now: bool = False) -> Audio:
        with self.transaction() as db:
            self.active(owner)
            audio = self.audio(owner, audio_id)
            db.execute("INSERT INTO personal_queue(owner,audio_id,play_now) VALUES(?,?,?)",
                       (owner, audio_id, int(now)))
        if now:
            self.interruptions[owner] = self.interruptions.get(owner, 0) + 1
        return audio

    def next_audio(self, owner: int) -> tuple[int, str] | None:
        with self.store.lock:
            row = self.store.connection.execute("""
                SELECT id,audio_id FROM personal_queue WHERE owner=?
                ORDER BY play_now DESC, CASE WHEN play_now=1 THEN -id ELSE id END LIMIT 1
            """, (owner,)).fetchone()
        return (row["id"], row["audio_id"]) if row else None

    def finish_audio(self, owner: int, queue_id: int, *, played: bool = False) -> None:
        with self.transaction() as db:
            if played:
                db.execute("""
                    INSERT INTO personal_history(owner,title)
                    SELECT q.owner,a.title FROM personal_queue q JOIN personal_audio a
                    ON a.owner=q.owner AND a.id=q.audio_id WHERE q.owner=? AND q.id=?
                """, (owner, queue_id))
                db.execute("""
                    DELETE FROM personal_history WHERE owner=? AND id NOT IN
                    (SELECT id FROM personal_history WHERE owner=? ORDER BY id DESC LIMIT 50)
                """, (owner, owner))
            db.execute("DELETE FROM personal_queue WHERE owner=? AND id=?", (owner, queue_id))

    def history(self, owner: int) -> list[str]:
        with self.store.lock:
            self.active(owner)
            return [row["title"] for row in self.store.connection.execute(
                "SELECT title FROM personal_history WHERE owner=? ORDER BY id DESC LIMIT 10", (owner,)
            )]

    def azura_ready(self, owner: int) -> bool:
        with self.store.lock:
            row = self.store.connection.execute(
                "SELECT ready FROM personal_azura WHERE owner=?", (owner,)
            ).fetchone()
        return bool(row and row["ready"])

    def can_stream(self, owner: int, revision: int) -> bool:
        row = self.station(owner)
        return bool(row and row.status == "active" and row.revision == revision)


async def close_process(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        with suppress(ProcessLookupError):
            process.kill()
    if process.stdout:
        await process.stdout.read()
    await process.wait()


async def is_audio(path: Path) -> bool:
    process = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe",
        "-format_whitelist", AUDIO_FORMATS, "-select_streams", "a:0",
        "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(10):
            data, _ = await process.communicate()
        return process.returncode == 0 and data.strip() == b"audio"
    except TimeoutError:
        return False
    finally:
        if process.returncode is None:
            await close_process(process)


def telegram_identity(init_data: str, token: str, *, max_age: int = 300) -> int:
    import json

    try:
        pairs = parse_qsl(init_data, strict_parsing=True, max_num_fields=20)
        payload = dict(pairs)
        if len(payload) != len(pairs) or not token:
            raise ValueError
        signature = payload.pop("hash")
        check = "\n".join(f"{key}={value}" for key, value in sorted(payload.items()))
        key = hmac.digest(b"WebAppData", token.encode(), hashlib.sha256)
        digest = hmac.digest(key, check.encode(), hashlib.sha256).hex()
        if not hmac.compare_digest(digest, signature):
            raise ValueError
        age = time.time() - int(payload["auth_date"])
        owner = json.loads(payload["user"])["id"]
        if not -30 <= age <= max_age or type(owner) is not int or owner <= 0:
            raise ValueError
        return owner
    except (ValueError, KeyError, TypeError) as exc:
        raise StationError("Открой плеер заново из Telegram.") from exc


def station_signer(secret: str):
    from itsdangerous import URLSafeTimedSerializer

    if len(secret) < 32:
        raise StationError("Доступ к плееру пока не настроен.")
    return URLSafeTimedSerializer(secret, salt="roften-wave-personal-stream-v1")


def stream_key(secret: str, station: Station, *, native: bool = False) -> str:
    return station_signer(secret).dumps({"owner": station.owner, "revision": station.revision, "native": native})


async def station_stream(stations: PersonalStations, owner: int, revision: int) -> AsyncIterator[bytes]:
    if owner in stations.listeners or stations.azura_ready(owner):
        return
    stations.listeners.add(owner)
    try:
        while stations.can_stream(owner, revision) and not stations.azura_ready(owner):
            item = stations.next_audio(owner)
            if item is None:
                return
            queue_id, audio_id = item
            generation = stations.interruptions.get(owner, 0)
            process = await asyncio.create_subprocess_exec(
                "ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe",
                "-format_whitelist", AUDIO_FORMATS, "-re", "-i", str(stations.path(owner, audio_id)),
                "-map", "0:a:0", "-ac", "2", "-ar", "44100", "-c:a", "libmp3lame",
                "-b:a", "128k", "-write_xing", "0", "-id3v2_version", "0", "-f", "mp3", "pipe:1",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                while stations.can_stream(owner, revision) and not stations.azura_ready(owner):
                    if generation != stations.interruptions.get(owner, 0):
                        stations.finish_audio(owner, queue_id)
                        break
                    try:
                        data = await asyncio.wait_for(process.stdout.read(4096), timeout=0.5)
                    except TimeoutError:
                        continue
                    if not stations.can_stream(owner, revision):
                        return
                    if generation != stations.interruptions.get(owner, 0):
                        stations.finish_audio(owner, queue_id)
                        break
                    if not data:
                        await process.wait()
                        if stations.can_stream(owner, revision):
                            stations.finish_audio(owner, queue_id, played=process.returncode == 0)
                        break
                    yield data
            finally:
                await close_process(process)
    finally:
        stations.listeners.discard(owner)
