# Must come first: it points the app at a temporary test database before app modules load.
from tests.test_api import client, guest, add  # noqa: F401

import logging
import time

import pytest

from app import db, main, queue_log
from tests.test_api import TestClient


@pytest.fixture
def lines(client, caplog, monkeypatch):
    monkeypatch.setattr(queue_log, "_logged", [])
    caplog.set_level(logging.INFO, "jukebox.queue")
    def new():
        out = [r.getMessage() for r in caplog.records if r.name == "jukebox.queue"]
        caplog.clear()
        return out
    return new


def queue_ids():
    return [i["id"] for i in db.items_with_status("queued")]


def test_adding_removing_and_moving_is_logged_with_the_new_order(client, lines):
    alice, bob = guest(client, "Alice"), guest(client, "Bob")
    add(alice, 1), add(alice, 2)
    lines()
    add(bob, 3)
    assert lines() == ['Added: "Song 3" (Bob), place 2 of 3',
                       'Order now: 1. "Song 1" (Alice) | 2. "Song 3" (Bob) | 3. "Song 2" (Alice)']
    first, second, third = queue_ids()
    alice.delete(f"/api/queue/{first}")
    assert lines() == ['Removed by Alice: "Song 1" (Alice)', 'Order now: 1. "Song 2" (Alice) | 2. "Song 3" (Bob)']
    bob.delete(f"/api/queue/{second}")  # not Bob's song: refused, so nothing to log
    assert lines() == []

    admin = TestClient(main.app)
    admin.post("/api/admin/login", json={"password": "secret"})
    admin.post(f"/api/admin/queue/{third}/top")
    assert lines() == ['Moved to the top by the host: "Song 3" (Bob)',
                       'Order now: 1. "Song 3" (Bob) | 2. "Song 2" (Alice)']
    admin.delete(f"/api/admin/queue/{third}")
    assert lines()[0] == 'Removed by the host: "Song 3" (Bob)'
    admin.post(f"/api/admin/users/{db.user_by_name('Alice')['id']}/block", json={"blocked": True})
    assert lines() == ['Removed by the host (blocked the guest): "Song 2" (Alice)', "Order now: empty"]


def test_order_is_logged_once_per_change(client, lines):
    alice, bob = guest(client, "Alice"), guest(client, "Bob")
    add(alice, 1), add(alice, 2), add(bob, 3)
    lines()
    queue_log.log_order()
    assert lines() == []
    db.mark_sent(queue_ids()[0])
    queue_log.log_order()
    assert lines() == ['Order now: 1. "Song 1" (Alice) [already at the player] | 2. "Song 3" (Bob) | 3. "Song 2" (Alice)']
    db.mark_now_playing(f"spotify:track:{1:022d}")  # the waiting songs are the same
    queue_log.log_order()
    assert lines() == []


def test_a_played_song_puts_you_at_the_back_of_the_line(client, lines):
    alice, bob, cleo = (guest(client, n) for n in ("Alice", "Bob", "Cleo"))
    add(alice, 1), add(alice, 2), add(bob, 3), add(bob, 4), add(cleo, 5)
    played = []
    for _ in range(5):
        nxt = next(i for i in main.upcoming() if i["status"] == "queued")
        db.mark_sent(nxt["id"])
        db.mark_now_playing(nxt["track_uri"])
        played.append(nxt["title"])
        time.sleep(0.02)
    assert played == ["Song 1", "Song 3", "Song 5", "Song 2", "Song 4"]
