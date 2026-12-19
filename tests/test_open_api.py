# Must come first: it points the app at a temporary test database before app modules load.
from tests.test_api import FAKE_TRACKS, client, guest, add  # noqa: F401

import pytest
from fastapi.testclient import TestClient

from app import db, main
from app.spotify import spotify


@pytest.fixture
def api(client, monkeypatch):
    async def search(query, limit=10):
        hits = [t for t in FAKE_TRACKS.values() if query.lower() in t["title"].lower()]
        return hits[:limit]
    monkeypatch.setattr(spotify, "search", search)
    monkeypatch.setattr(spotify, "is_connected", lambda: True)
    return TestClient(main.app)  # no cookies: callers only give a name


def test_search_and_add_by_name(api):
    results = api.get("/api/open/search", params={"q": "song 1"}).json()
    assert results[0] == {"uri": f"spotify:track:{1:022d}", "title": "Song 1", "artists": "Artist",
                          "duration_seconds": 200}
    r = api.post("/api/open/queue", json={"name": "Robot Rita", "uri": results[0]["uri"]})
    assert r.status_code == 200
    assert r.json()["position"] == 1 and "Song 1" in r.json()["message"]
    r = api.post("/api/open/queue", json={"name": "  robot   rita ", "query": "Song 2"})
    assert r.json()["added_by"] == "Robot Rita" and r.json()["position"] == 2  # same person, case ignored
    queue = api.get("/api/open/queue").json()["queue"]
    assert [(q["title"], q["added_by"]) for q in queue] == [("Song 1", "Robot Rita"), ("Song 2", "Robot Rita")]


def test_same_rules_as_the_web(api, client):
    db.update_settings({"max_songs_per_user": 1})
    alice = guest(client, "Alice")
    assert add(alice, 1).status_code == 200
    r = api.post("/api/open/queue", json={"name": "alice", "query": "Song 2"})  # Alice's quota
    assert r.status_code == 403 and "1 songs" in r.json()["detail"]
    r = api.post("/api/open/queue", json={"name": "Bob", "query": "Song 1"})
    assert r.status_code == 409 and "already in the queue" in r.json()["detail"]

    user_id = db.user_by_name("Alice")["id"]
    db.set_user_blocked(user_id, True)
    db.update_settings({"max_songs_per_user": 0})
    r = api.post("/api/open/queue", json={"name": "ALICE", "query": "Song 3"})
    assert r.status_code == 403 and "blocked" in r.json()["detail"]


def test_bad_requests_get_clear_answers(api):
    r = api.post("/api/open/queue", json={"name": "Bob"})
    assert r.status_code == 422 and r.json()["detail"] == "Give either uri or query"
    r = api.get("/api/open/search")
    assert r.status_code == 422 and r.json()["detail"].startswith("q: ")
    r = api.post("/api/open/queue", json={"name": "Bob", "query": "no such thing"})
    assert r.status_code == 404 and "No song found" in r.json()["detail"]
    assert api.post("/api/open/queue", json={"name": "Bob", "uri": "spotify:album:x"}).status_code == 400


def test_host_can_turn_it_off(api):
    db.update_settings({"open_api": False})
    r = api.get("/api/open/search", params={"q": "song"})
    assert r.status_code == 403 and "turned off" in r.json()["detail"]


def test_tool_description_lists_only_the_open_endpoints(api):
    spec = api.get("/api/open/openapi.json").json()
    ops = sorted(op["operationId"] for path in spec["paths"].values() for op in path.values())
    assert ops == ["add_song", "get_queue", "search_songs"]


def test_query_adds_the_best_matching_song():
    from app.open_api import best_match
    results = [{"uri": "1", "title": "Wannabe", "artists": "Spice Girls"},
               {"uri": "2", "title": "Dancing Queen", "artists": "ABBA"},
               {"uri": "3", "title": "Dancing Queen - Live", "artists": "ABBA"}]
    assert best_match("dancing queen abba", results)["uri"] == "2"   # ties keep Spotify's order
    assert best_match("something else", results)["uri"] == "1"       # no overlap: Spotify's first
