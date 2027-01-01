"""Remembered searches, and not calling Spotify while it refuses requests."""
import asyncio

# Must come first: it points the app at a temporary test database before app modules load.
from tests.test_api import client, guest  # noqa: F401

import time

import httpx
import pytest

from app import db, main, spotify as spotify_mod
from app.config import config
from app.spotify import Spotify, SpotifyLimited, describe_wait

TRACK = {"uri": f"spotify:track:{7:022d}", "name": "Seven", "duration_ms": 200_000,
         "artists": [{"name": "Artist"}], "album": {"uri": "spotify:album:x", "images": []}}
QUOTA = {"error": {"status": 429, "message": "Too many requests", "reason": "QUOTA_EXCEEDED"}}


class FakeServer:
    def __init__(self):
        self.calls = []
        self.refuse = {}  # path prefix -> (Retry-After, body)

    def __call__(self, request):
        path = request.url.path.removeprefix("/v1")
        self.calls.append(f"{request.method} {path}")
        for prefix, (wait, body) in self.refuse.items():
            if path.startswith(prefix):
                return httpx.Response(429, json=body, headers={"Retry-After": str(wait)} if wait else {})
        if path == "/search":
            return httpx.Response(200, json={"tracks": {"items": [TRACK] * 10}})
        if path.startswith("/tracks/"):
            return httpx.Response(200, json=TRACK)
        return httpx.Response(204)


@pytest.fixture
def server(client):
    db.save_auth("token", "refresh", time.time() + 90_000)
    yield FakeServer()
    db.set_state("spotify_limits", None)
    db.clear_auth()


def connect(server):
    s = Spotify()
    s.http = httpx.AsyncClient(transport=httpx.MockTransport(server))
    return s


def run(coro):
    return asyncio.run(coro)


def test_repeated_search_and_adding_a_found_song_cost_one_request(server):
    s = connect(server)
    assert len(run(s.search("Dancing  Queen", limit=5))) == 5
    assert len(run(s.search("dancing queen "))) == 10
    assert run(s.track(TRACK["uri"].split(":")[-1]))["title"] == "Seven"
    run(s.play_now(TRACK["uri"], "device"))  # needs the album, which the search also told us
    assert server.calls == ["GET /search", "PUT /me/player/play"]


def test_remembered_results_expire_and_cant_be_changed_by_callers(server, monkeypatch):
    s = connect(server)
    run(s.search("x"))[0]["title"] = "changed"
    assert run(s.search("x"))[0]["title"] == "Seven"
    now = time.time()
    monkeypatch.setattr(spotify_mod.time, "time", lambda: now + spotify_mod.CACHE_SECONDS + 1)
    run(s.search("x"))
    assert server.calls == ["GET /search"] * 2


def test_cache_drops_the_oldest():
    c = spotify_mod.Cache(2)
    for k in "abc":
        c.put(k, k)
    assert [c.get(k) for k in "abc"] == [None, "b", "c"]


def test_used_up_quota_stops_searches_until_it_is_over(server, monkeypatch):
    s = connect(server)
    run(s.search("known"))
    server.refuse["/search"] = (40_000, QUOTA)
    with pytest.raises(SpotifyLimited) as e:
        run(s.search("new"))
    assert e.value.status == 429 and abs(e.value.retry_at - time.time() - 40_000) < 5
    assert "about 11 hours" in str(e.value) and "used up" in str(e.value)

    restarted = connect(server)  # the wait survives a restart
    for client_ in (s, restarted):
        with pytest.raises(SpotifyLimited):
            run(client_.search("another"))
    assert server.calls == ["GET /search"] * 2
    assert run(s.search("known"))  # remembered searches still work
    run(s.pause())                 # and so does the player
    assert server.calls[-1] == "PUT /me/player/pause"

    server.refuse.clear()
    now = time.time()
    monkeypatch.setattr(spotify_mod.time, "time", lambda: now + 40_010)
    assert run(s.search("new"))


def test_a_new_spotify_app_starts_fresh(server, monkeypatch):
    s = connect(server)
    server.refuse["/search"] = (40_000, QUOTA)
    with pytest.raises(SpotifyLimited):
        run(s.search("x"))
    server.refuse.clear()
    monkeypatch.setattr(config, "client_id", "another-app")
    assert run(s.search("x"))


@pytest.mark.parametrize("body, wait", [(QUOTA, 600), ({"error": {"status": 429}}, 5)])
def test_refusal_without_a_wait_time(server, body, wait):
    s = connect(server)
    server.refuse["/search"] = (None, body)
    with pytest.raises(SpotifyLimited) as e:
        run(s.search("x"))
    assert abs(e.value.retry_at - time.time() - wait) < 2


def test_what_the_web_page_and_open_api_get(server, client, monkeypatch):
    s = connect(server)
    server.refuse["/search"] = (7200, QUOTA)
    monkeypatch.setattr(main.spotify, "search", s.search)
    alice = guest(client, "Alice")
    for path in ("/api/search?q=x", "/api/open/search?q=x"):
        r = alice.get(path)
        assert r.status_code == 429
        assert 7190 <= int(r.headers["Retry-After"]) <= 7200
        body = r.json()
        assert body["what"] == "Search" and body["retry_at"] > time.time()
        assert body["detail"].startswith("Search is unavailable for about 2 hours")
    assert len(server.calls) == 1


def test_describe_wait():
    assert [describe_wait(x) for x in (0, 30, 600, 7357, 40_000)] == [
        "1 seconds", "30 seconds", "about 10 minutes", "about 2 hours", "about 11 hours"]
