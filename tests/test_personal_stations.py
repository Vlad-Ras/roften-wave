import asyncio
import hashlib
import hmac
import json
import subprocess
import time
from urllib.parse import urlencode

import pytest

from roften_wave.db import Store
from roften_wave.personal import PersonalStations, StationError, station_stream, telegram_identity
from roften_wave.personal_bot import admin_card, provider_url


@pytest.fixture
def stations(tmp_path):
    store = Store(tmp_path / "wave.sqlite3")
    result = PersonalStations(store, tmp_path / "personal-audio")
    yield result
    store.close()


def approve(stations, owner, nickname="Player_123"):
    request = stations.request(owner, nickname, "telegram_name")
    return stations.decide(owner, request.revision, True)


def test_application_approval_and_revision(stations):
    first = stations.request(42, "Player_42", "player")
    assert first.status == "pending"
    assert "Player_42" in admin_card(first)[0]
    with pytest.raises(StationError):
        stations.active(42)
    rejected = stations.decide(42, first.revision, False)
    assert rejected.status == "rejected"
    second = stations.request(42, "New_Name", "player")
    with pytest.raises(StationError):
        stations.decide(42, first.revision, True)
    active = stations.decide(42, second.revision, True)
    assert stations.can_stream(42, active.revision)
    disabled = stations.set_enabled(42, active.revision, False)
    assert not stations.can_stream(42, active.revision)
    restored = stations.set_enabled(42, disabled.revision, True)
    assert stations.can_stream(42, restored.revision)
    assert not stations.can_stream(42, active.revision)
    assert restored.nickname == "New_Name"


def test_twenty_slots_include_disabled_but_not_pending(stations):
    for owner in range(1, 21):
        approve(stations, owner)
    current = stations.active(1)
    stations.set_enabled(1, current.revision, False)
    extra = stations.request(21, "With_Name", "")
    with pytest.raises(StationError, match="20"):
        stations.decide(21, extra.revision, True)
    assert stations.station(21).status == "pending"


def make_audio() -> bytes:
    return subprocess.check_output([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
        "-c:a", "libmp3lame", "-f", "mp3", "pipe:1",
    ])


async def chunks(*parts):
    for part in parts:
        yield part


def test_storage_and_stream_are_isolated_and_disable_preserves_queue(stations):
    audio_bytes = make_audio()
    stations.quota = len(audio_bytes) + 10

    async def verify():
        first = approve(stations, 1)
        approve(stations, 2)
        track = await stations.upload(1, "song-one", chunks(audio_bytes))
        with pytest.raises(StationError):
            stations.enqueue(2, track.id)
        with pytest.raises(StationError, match="место"):
            await stations.upload(1, "too-big", chunks(b"12345", b"678901"))
        assert stations.used(1) == len(audio_bytes)
        assert not list(stations.directory.rglob("*.partial"))
        assert not stations.library(2)
        assert await stations.upload(2, "song-two", chunks(audio_bytes))
        stations.enqueue(1, track.id, now=True)
        stations.associate(1, track.id, "https://music.yandex.ru/track/1")
        assert stations.find_url(2, "https://music.yandex.ru/track/1") is None
        assert stations.find_url(1, "https://music.yandex.ru/track/1") == track
        stream = station_stream(stations, 1, first.revision)
        assert await anext(stream)
        stations.set_enabled(1, first.revision, False)
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
        assert stations.next_audio(1)
        assert stations.used(1) == len(audio_bytes)

    asyncio.run(verify())


def test_telegram_signed_owner_and_track_url_normalization():
    token = "1234:sample"
    fields = {"user": json.dumps({"id": 123}), "auth_date": str(int(time.time()))}
    signature_data = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    key = hmac.digest(b"WebAppData", token.encode(), hashlib.sha256)
    fields["hash"] = hmac.digest(key, signature_data.encode(), hashlib.sha256).hex()
    assert telegram_identity(urlencode(fields), token) == 123
    fields["user"] = json.dumps({"id": 124})
    with pytest.raises(StationError):
        telegram_identity(urlencode(fields), token)
    assert provider_url("https://music.yandex.ru/album/11/track/22?utm_source=x") == "https://music.yandex.ru/track/22"
    assert provider_url("https://music.yandex.ru.evil.invalid/track/22") is None


def test_bot_private_application_and_admin_buttons(stations):
    from aiogram import Bot, Dispatcher
    from aiogram.client.session.base import BaseSession
    from aiogram.types import Update
    from dataclasses import replace
    from roften_wave.config import load_config
    from roften_wave.personal_bot import personal_router

    class Session(BaseSession):
        def __init__(self):
            super().__init__()
            self.sent = []

        async def make_request(self, bot, method, timeout=None):
            self.sent.append(method)
            return True

        async def close(self):
            pass

        async def stream_content(self, *args, **kwargs):
            yield b""

    def update(user_id, *, text=None, data=None, number=1, group=False):
        user = {"id": user_id, "is_bot": False, "first_name": "Test", "username": "player"}
        message = {"message_id": number, "date": 1, "chat": {"id": -100 if group else user_id,
                   "type": "group" if group else "private"}, "from": user, "text": text or "Button"}
        if text and text.startswith("/"):
            message["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
        if data:
            return Update.model_validate({"update_id": number, "callback_query": {
                "id": str(number), "from": user, "chat_instance": "chat", "message": message, "data": data
            }})
        return Update.model_validate({"update_id": number, "message": message})

    async def verify():
        config = replace(load_config(), telegram_admin_ids=frozenset({1}),
                         public_app_url="https://wave.example.test", session_secret="s" * 40)
        session = Session()
        bot = Bot("100:example", session=session)
        dispatcher = Dispatcher()
        dispatcher.include_router(personal_router(config, stations))
        await dispatcher.feed_update(bot, update(2, text="/start", number=1))
        assert session.sent[-1].reply_markup.inline_keyboard[0][0].callback_data == "ps:request"
        await dispatcher.feed_update(bot, update(2, text="/next", number=10))
        assert "недоступна" in session.sent[-1].text
        await dispatcher.feed_update(bot, update(2, data="control:next", number=11))
        assert session.sent[-1].show_alert is True
        await dispatcher.feed_update(bot, update(2, data="ps:request", number=2))
        await dispatcher.feed_update(bot, update(2, text="MinecraftNick", number=3))
        pending = stations.station(2)
        assert pending.status == "pending"
        assert session.sent[-1].chat_id == 1
        assert session.sent[-1].reply_markup.inline_keyboard[0][0].callback_data == "ps:a:approve:2:0"
        await dispatcher.feed_update(bot, update(2, data="ps:a:approve:2:0", number=4))
        await dispatcher.feed_update(bot, update(1, data="ps:a:approve:2:0", number=5, group=True))
        assert stations.station(2).status == "pending"
        await dispatcher.feed_update(bot, update(1, data="ps:a:approve:2:0", number=6))
        assert stations.active(2).nickname == "MinecraftNick"
        await dispatcher.feed_update(bot, update(2, data="ps:key", number=12))
        assert session.sent[-1].text.startswith("https://wave.example.test/personal/stream.mp3?key=")
        assert stations.active(2).revision == 1
        await dispatcher.feed_update(bot, update(2, text="/station", number=13))
        assert all(button.web_app is None for row in session.sent[-1].reply_markup.inline_keyboard for button in row)
        await dispatcher.feed_update(bot, update(2, text="/stream", number=14))
        assert session.sent[-1].text.startswith("https://wave.example.test/personal/stream.mp3?key=")

        await dispatcher.feed_update(bot, update(1, data="ps:a:stop:2:1", number=7))
        assert stations.station(2).status == "disabled"
        await dispatcher.feed_update(bot, update(1, data="ps:a:enable:2:2", number=8))
        assert stations.station(2).status == "active"

    asyncio.run(verify())


def test_http_stream_needs_owner_credentials_and_revokes_old_key(stations, monkeypatch):
    from fastapi.testclient import TestClient
    from dataclasses import replace
    from roften_wave import web
    from roften_wave.personal import stream_key

    config = replace(web.config, session_secret="long-private-test-secret-over-thirty-two-characters")
    monkeypatch.setattr(web, "config", config)
    monkeypatch.setattr(web, "personal_stations", stations)
    own = approve(stations, 1)
    other = approve(stations, 2)
    audio = asyncio.run(stations.upload(1, "secret-track", chunks(make_audio())))
    stations.enqueue(1, audio.id)
    client = TestClient(web.app)
    url = "/personal/stream.mp3"
    auth = {"Authorization": f"Bearer {stream_key(config.session_secret, own, native=True)}"}
    wrong = {"Authorization": f"Bearer {stream_key(config.session_secret, other, native=True)}"}
    assert client.get(url).status_code == 401
    assert client.get(url, headers=wrong).status_code == 404
    assert client.get(url, params={"key": "invalid"}).status_code == 401
    direct_key = stream_key(config.session_secret, own, native=True)
    response = client.get(url, params={"key": direct_key})
    assert response.status_code == 200 and response.headers["content-type"] == "audio/mpeg"
    assert response.content
    assert stations.history(1) == ["secret-track"]
    assert stations.history(2) == []
    stations.set_enabled(1, own.revision, False)
    assert client.get(url, headers=auth).status_code == 401
    assert client.get(url, params={"key": direct_key}).status_code == 401
