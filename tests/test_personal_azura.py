import asyncio
import json

import httpx
import pytest

from roften_wave.db import Store
from roften_wave.personal import PersonalStations, StationError
from roften_wave.personal_azura import AzuraPersonal


@pytest.fixture
def stations(tmp_path):
    store = Store(tmp_path / "wave.sqlite3")
    result = PersonalStations(store, tmp_path / "audio")
    for owner in (10, 20):
        request = result.request(owner, f"Player_{owner}", "")
        result.decide(owner, request.revision, True)
    yield result
    store.close()


def test_provision_isolated_station_and_native_url(stations):
    remote = [{"id": 1, "short_name": "radio", "description": "Public radio"}]
    calls = []

    def respond(request):
        path = request.url.path
        calls.append((request.method, path))
        assert request.headers["authorization"] == "Bearer test-key"
        if path == "/api/admin/stations" and request.method == "POST":
            data = json.loads(request.content)
            assert data["short_name"] == "rw_personal_10"
            remote.append(dict(data, id=2))
            return httpx.Response(200, json=remote[-1])
        if path == "/api/admin/stations":
            return httpx.Response(200, json=remote)
        if path == "/api/station/2/playlists":
            if request.method == "POST":
                return httpx.Response(200, json={"id": 8})
            return httpx.Response(200, json=[])
        if path == "/api/nowplaying/2":
            return httpx.Response(200, json={
                "station": {
                    "shortcode": "rw_personal_10",
                    "listen_url": "https://radio.example.test/listen/rw_personal_10/radio.mp3",
                    "mounts": [],
                },
                "listeners": {"total": 3},
            })
        raise AssertionError(path)

    async def verify():
        azura = AzuraPersonal(stations, "http://internal.test", "test-key",
                              "https://radio.example.test", "1",
                              transport=httpx.MockTransport(respond))
        assert not azura.ready(10)
        assert await azura.migrate(10) == (2, 0)
        assert stations.azura_ready(10)
        assert not stations.azura_ready(20)
        assert await azura.stream_url(10) == "https://radio.example.test/listen/rw_personal_10/radio.mp3"
        with pytest.raises(StationError):
            await azura.stream_url(20)
        assert all("/station/1/" not in path for _, path in calls)

    asyncio.run(verify())


@pytest.mark.parametrize("record", [
    {"id": 1, "short_name": "rw_personal_10", "description": "Managed by Roften Wave; owner=10"},
    {"id": 2, "short_name": "rw_personal_10", "description": "Another person's station"},
])
def test_collision_fails_closed(stations, record):
    def respond(request):
        assert request.method == "GET"
        return httpx.Response(200, json=[record])

    async def verify():
        azura = AzuraPersonal(stations, "http://internal.test", "test-key",
                              "https://radio.example.test", "1",
                              transport=httpx.MockTransport(respond))
        with pytest.raises(StationError):
            await azura.migrate(10)
        assert not azura.ready(10)
        assert azura.mapping(10) is None

    asyncio.run(verify())


def test_no_credentials_no_api_calls(stations):
    def respond(request):
        raise AssertionError("Unexpected network request")

    async def verify():
        azura = AzuraPersonal(stations, "http://internal.test", "",
                              "https://radio.example.test", "1",
                              transport=httpx.MockTransport(respond))
        assert not azura.configured
        with pytest.raises(StationError):
            await azura.migrate(10)

    asyncio.run(verify())
