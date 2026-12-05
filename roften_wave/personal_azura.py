from __future__ import annotations

import asyncio
import base64
import os
import re
from contextlib import suppress
from urllib.parse import urlsplit

import httpx

from .personal import PersonalStations, Station, StationError


class AzuraPersonal:
    def __init__(self, stations: PersonalStations, api_origin: str, api_key: str,
                 public_origin: str, protected_station: str, *, transport=None):
        self.stations = stations
        self.api_origin = api_origin.rstrip("/")
        self.api_key = api_key
        self.public_origin = public_origin.rstrip("/")
        self.protected_station = protected_station
        self.transport = transport
        self.locks: dict[int, asyncio.Lock] = {}
        self.upload_limit = 25_000_000
        self.upload_slots = asyncio.Semaphore(2)
        with stations.store.lock:
            stations.store.connection.execute("""
                CREATE TABLE IF NOT EXISTS personal_azura (
                    owner INTEGER PRIMARY KEY,
                    station_id INTEGER NOT NULL UNIQUE,
                    shortcode TEXT NOT NULL UNIQUE,
                    ready INTEGER NOT NULL DEFAULT 0
                )
            """)
            stations.store.connection.execute("""
                CREATE TABLE IF NOT EXISTS personal_azura_media (
                    owner INTEGER NOT NULL,
                    audio_id TEXT NOT NULL,
                    remote_path TEXT NOT NULL,
                    PRIMARY KEY(owner, audio_id)
                )
            """)

    @classmethod
    def from_env(cls, stations, config):
        return cls(stations, config.azuracast_api_url,
                   os.getenv("PERSONAL_AZURACAST_API_KEY", ""),
                   os.getenv("PERSONAL_AZURACAST_PUBLIC_ORIGIN", ""),
                   config.azuracast_station_id)

    @property
    def configured(self):
        try:
            api, public = urlsplit(self.api_origin), urlsplit(self.public_origin)
            return bool(self.api_key and api.scheme in {"http", "https"} and api.hostname
                        and not api.username and not api.password and not api.query and not api.fragment
                        and public.scheme == "https" and public.hostname and not public.username
                        and not public.password and not public.path and not public.query and not public.fragment
                        and self.protected_station)
        except ValueError:
            return False

    def lock(self, owner):
        return self.locks.setdefault(owner, asyncio.Lock())

    def mapping(self, owner):
        with self.stations.store.lock:
            row = self.stations.store.connection.execute(
                "SELECT * FROM personal_azura WHERE owner=?", (owner,)
            ).fetchone()
        return dict(row) if row else None

    def ready(self, owner):
        row = self.mapping(owner)
        return bool(row and row["ready"])

    async def api(self, method, path, payload=None):
        if not self.configured:
            raise StationError("Интеграция AzuraCast ещё не настроена администратором.")
        try:
            async with httpx.AsyncClient(
                headers={"Authorization": f"Bearer {self.api_key}"},
                timeout=httpx.Timeout(90, connect=8), follow_redirects=False,
                trust_env=False, transport=self.transport,
            ) as client:
                response = await client.request(method, self.api_origin + "/api" + path, json=payload)
                response.raise_for_status()
                result = response.json() if response.content else {}
                if isinstance(result, dict) and result.get("success") is False:
                    raise StationError("AzuraCast отклонил операцию.")
                return result
        except httpx.HTTPStatusError as exc:
            raise StationError(f"AzuraCast вернул HTTP {exc.response.status_code}.") from None
        except (httpx.HTTPError, ValueError):
            raise StationError("Не удалось получить ответ AzuraCast.") from None

    @staticmethod
    def shortcode(owner):
        return f"rw_personal_{int(owner)}"

    @staticmethod
    def marker(owner):
        return f"Managed by Roften Wave; owner={int(owner)}"

    def validate_station(self, owner, record):
        try:
            station_id = int(record["id"])
            shortcode = record["short_name"]
            description = record["description"]
        except (KeyError, TypeError, ValueError):
            raise StationError("AzuraCast вернул неполные данные станции.") from None
        if (station_id <= 0 or str(station_id) == self.protected_station
                or shortcode == self.protected_station or shortcode != self.shortcode(owner)
                or description != self.marker(owner)):
            raise StationError("Станция не принадлежит Roften Wave. Операция отменена.")
        return station_id

    async def find(self, owner):
        data = await self.api("GET", "/admin/stations")
        if not isinstance(data, list):
            raise StationError("Неожиданный формат списка станций AzuraCast.")
        matches = [r for r in data if isinstance(r, dict) and r.get("short_name") == self.shortcode(owner)]
        if len(matches) > 1:
            raise StationError("Обнаружены дубликаты станции.")
        if matches:
            self.validate_station(owner, matches[0])
            return matches[0]
        return None

    async def ensure_station(self, station: Station):
        current = await self.find(station.owner)
        if current is None:
            await self.api("POST", "/admin/stations", {
                "name": f"Roften Wave - {station.nickname}",
                "short_name": self.shortcode(station.owner),
                "description": self.marker(station.owner),
                "frontend_type": "icecast",
                "backend_type": "liquidsoap",
                "is_enabled": True,
                "enable_public_page": True,
                "enable_streamers": False,
                "enable_requests": False,
            })
            current = await self.find(station.owner)
            if current is None:
                raise StationError("Станция создана, но AzuraCast ещё не вернул её данные. Повтори миграцию.")
        station_id = self.validate_station(station.owner, current)
        existing = self.mapping(station.owner)
        if existing and existing["station_id"] != station_id:
            raise StationError("Идентификатор станции изменился. Нужна проверка администратора.")
        with self.stations.transaction() as db:
            db.execute("INSERT OR IGNORE INTO personal_azura(owner,station_id,shortcode) VALUES(?,?,?)",
                       (station.owner, station_id, self.shortcode(station.owner)))
        return station_id

    async def verify_mapping(self, owner):
        mapping = self.mapping(owner)
        if not mapping:
            raise StationError("Личная станция ещё не перенесена в AzuraCast.")
        current = await self.find(owner)
        if not current or self.validate_station(owner, current) != mapping["station_id"]:
            raise StationError("Не удалось подтвердить принадлежность станции.")
        return mapping["station_id"]

    async def nowplaying(self, owner):
        station_id = await self.verify_mapping(owner)
        result = await self.api("GET", f"/nowplaying/{station_id}")
        if (not isinstance(result, dict) or result.get("station", {}).get("shortcode") != self.shortcode(owner)):
            raise StationError("AzuraCast вернул данные другой станции.")
        return result

    async def stream_url(self, owner, *, require_ready=True):
        self.stations.active(owner)
        if require_ready and not self.ready(owner):
            raise StationError("Станция ещё не перенесена в AzuraCast.")
        result = await self.nowplaying(owner)
        station = result["station"]
        candidates = [m.get("url") for m in station.get("mounts", [])
                      if isinstance(m, dict) and m.get("format", "").lower() == "mp3"]
        candidates.append(station.get("listen_url"))
        for value in candidates:
            if not isinstance(value, str):
                continue
            url = urlsplit(value)
            if (url.scheme == "https" and f"{url.scheme}://{url.netloc}" == self.public_origin
                    and url.path.startswith(f"/listen/{self.shortcode(owner)}/")
                    and not url.username and not url.password and not url.query and not url.fragment):
                return value
        raise StationError("AzuraCast ещё не выдаёт рабочий публичный HTTPS-адрес MP3 для станции.")

    async def playlist(self, station_id):
        rows = await self.api("GET", f"/station/{station_id}/playlists")
        if not isinstance(rows, list):
            raise StationError("Не удалось получить плейлисты AzuraCast.")
        existing = [p for p in rows if p.get("name") == "Roften Wave Library"]
        if existing:
            return int(existing[0]["id"])
        result = await self.api("POST", f"/station/{station_id}/playlists", {
            "name": "Roften Wave Library", "type": "default",
            "source": "songs", "order": "shuffle", "is_enabled": True, "weight": 3,
        })
        try:
            return int(result["id"])
        except (TypeError, KeyError, ValueError):
            raise StationError("AzuraCast не вернул ID плейлиста. Повтори миграцию.") from None

    async def upload(self, owner, audio_id, *, station_id=None, playlist_id=None):
        self.stations.active(owner)
        if not re.fullmatch(r"[a-f0-9]{24}", audio_id):
            raise StationError("Некорректный трек.")
        audio = self.stations.audio(owner, audio_id)
        if station_id is None:
            station_id = await self.verify_mapping(owner)
        if playlist_id is None:
            playlist_id = await self.playlist(station_id)
        path = self.stations.path(owner, audio_id)
        if audio.size > self.upload_limit:
            raise StationError("Файл больше 25 МБ; требуется отдельный перенос крупного файла.")
        if not path.is_file() or path.stat().st_size != audio.size:
            raise StationError("Локальный аудиофайл отсутствует или повреждён.")
        with self.stations.store.lock:
            row = self.stations.store.connection.execute(
                "SELECT remote_path FROM personal_azura_media WHERE owner=? AND audio_id=?", (owner, audio_id)
            ).fetchone()
        if row:
            return row["remote_path"]
        async with self.upload_slots:
            probe = await asyncio.create_subprocess_exec(
                "ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe",
                "-format_whitelist", "mp3,mov,ogg,flac,wav,aac", "-show_entries",
                "format=format_name", "-of", "default=noprint_wrappers=1:nokey=1", str(path),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                output, _ = await asyncio.wait_for(probe.communicate(), timeout=10)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    probe.kill()
                await probe.wait()
                raise StationError("Не удалось определить формат аудио.") from None
            formats = output.decode("ascii", errors="ignore").strip().split(",")
            ext = next((ext for name, ext in (("mp3", "mp3"), ("mov", "m4a"), ("ogg", "ogg"),
                       ("flac", "flac"), ("wav", "wav"), ("aac", "aac")) if name in formats), None)
            if probe.returncode != 0 or not ext:
                raise StationError("Не удалось определить формат аудио.")
            remote = f"roften-wave/{audio_id}.{ext}"
            encoded = await asyncio.to_thread(lambda: base64.b64encode(path.read_bytes()).decode("ascii"))
            await self.api("POST", f"/station/{station_id}/files", {"path": remote, "file": encoded})
        await self.api("PUT", f"/station/{station_id}/files/batch", {
            "do": "playlist", "playlists": [playlist_id], "files": [remote], "dirs": [],
        })
        with self.stations.transaction() as db:
            db.execute("INSERT OR REPLACE INTO personal_azura_media VALUES(?,?,?)", (owner, audio_id, remote))
        return remote

    async def migrate(self, owner):
        async with self.lock(owner):
            station = self.stations.active(owner)
            if owner in self.stations.listeners or owner in self.stations.uploads:
                raise StationError("Останови текущий поток и дождись завершения загрузки.")
            with self.stations.store.lock:
                rows = self.stations.store.connection.execute(
                    "SELECT id,size FROM personal_audio WHERE owner=? ORDER BY id", (owner,)
                ).fetchall()
            if any(row["size"] > self.upload_limit for row in rows):
                raise StationError("Есть файлы больше 25 МБ. Автоматический перенос пока невозможен.")
            station_id = await self.ensure_station(station)
            playlist_id = await self.playlist(station_id)
            for row in rows:
                if not self.stations.can_stream(owner, station.revision):
                    raise StationError("Состояние станции изменилось.")
                await self.upload(owner, row["id"], station_id=station_id, playlist_id=playlist_id)
            if not self.stations.can_stream(owner, station.revision):
                raise StationError("Состояние станции изменилось.")
            if rows:
                await self.api("POST", f"/station/{station_id}/restart")
            await self.stream_url(owner, require_ready=False)
            with self.stations.transaction() as db:
                db.execute("UPDATE personal_azura SET ready=1 WHERE owner=?", (owner,))
            return station_id, len(rows)

    async def enqueue(self, owner, audio_id, *, now=False):
        async with self.lock(owner):
            self.stations.active(owner)
            station_id = await self.verify_mapping(owner)
            remote = await self.upload(owner, audio_id, station_id=station_id)
            await self.api("PUT", f"/station/{station_id}/files/batch", {
                "do": "queue", "files": [remote], "dirs": [],
            })
            if now:
                await self.api("POST", f"/station/{station_id}/backend/skip")

    async def set_enabled(self, owner, enabled):
        async with self.lock(owner):
            station_id = await self.verify_mapping(owner)
            await self.api("PUT", f"/admin/station/{station_id}", {"is_enabled": enabled})
            if enabled:
                await self.api("POST", f"/station/{station_id}/restart")
            else:
                current = await self.find(owner)
                if current is None or current.get("is_enabled") is not False:
                    raise StationError("AzuraCast не подтвердил отключение станции.")

    async def remove(self, owner, audio_id):
        async with self.lock(owner):
            self.stations.active(owner)
            self.stations.audio(owner, audio_id)
            station_id = await self.verify_mapping(owner)
            with self.stations.store.lock:
                row = self.stations.store.connection.execute(
                    "SELECT remote_path FROM personal_azura_media WHERE owner=? AND audio_id=?",
                    (owner, audio_id),
                ).fetchone()
            if row:
                await self.api("PUT", f"/station/{station_id}/files/batch", {
                    "do": "delete", "files": [row["remote_path"]], "dirs": [],
                })
            self.stations.remove_audio(owner, audio_id)
            with self.stations.transaction() as db:
                db.execute("DELETE FROM personal_azura_media WHERE owner=? AND audio_id=?", (owner, audio_id))
