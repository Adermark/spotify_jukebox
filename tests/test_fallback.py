import asyncio

# Must come first: it points the app at a temporary test database before app modules load.
from tests.test_api import client, guest, add  # noqa: F401
from tests.test_pause_stop_repeat import admin
from tests.test_player import fake, no_grace, uri  # noqa: F401
from tests.test_sonos import sonos  # noqa: F401

import pytest

from app import db
from app.fallback import clean_link
from app.player import Player
from app.sonos import SonosController, SonosError
from app.spotify import spotify

ID = "37i9dQZF1DXcBWIGoYBM5M"
LINK = f"https://open.spotify.com/playlist/{ID}"
CONTEXT = f"spotify:playlist:{ID}"
SONGS = ["spotify:track:p1", "spotify:track:p2", "spotify:track:p3"]


def run(coro):
    return asyncio.run(coro)


# --- the setting ------------------------------------------------------------------------

def test_links_are_cleaned_up():
    for text in (LINK, LINK + "?si=abc123", f"  {CONTEXT} ", f"https://open.spotify.com/intl-sv/playlist/{ID}"):
        assert clean_link(text) == LINK
    assert clean_link(f"spotify:album:{ID}") == f"https://open.spotify.com/album/{ID}"
    assert clean_link("  ") == ""
    for bad in ("dinner music", f"https://open.spotify.com/track/{ID}", LINK + "extra"):
        with pytest.raises(ValueError):
            clean_link(bad)


def test_setting_refuses_other_links_and_keeps_the_old_one(client):
    a = admin()
    assert a.put("/api/admin/settings", json={"fallback_playlist": LINK + "?si=x"}).json()["fallback_playlist"] == LINK
    r = a.put("/api/admin/settings", json={"fallback_playlist": "dinner music"})
    assert r.status_code == 400 and "playlist" in r.json()["detail"]
    assert db.get_settings()["fallback_playlist"] == LINK
    assert a.put("/api/admin/settings", json={"fallback_playlist": ""}).json()["fallback_playlist"] == ""


# --- Sonos ------------------------------------------------------------------------------

@pytest.fixture
def speakers(sonos):
    fake, p = sonos
    fake.playlists = []

    async def play_playlist(link, shuffle):
        fake.playlists.append((link, shuffle))
        fake.queue = list(SONGS)
        await fake.play_index(0)

    async def drop_upcoming():
        fake.queue = fake.queue[:fake.position]
    fake.play_playlist, fake.drop_upcoming = play_playlist, drop_upcoming
    db.update_settings({"fallback_playlist": LINK})
    return fake, p


def play_one_song_to_the_end(client, fake, p, name="Eve", n=1):
    add(guest(client, name), n)
    run(p.play_next_now())
    run(p.tick())
    fake.track_ends()
    p._autostart_after = 0  # the song played for more than a few seconds
    run(p.tick())


def test_sonos_plays_the_playlist_when_the_queue_runs_out(client, speakers):
    fake, p = speakers
    play_one_song_to_the_end(client, fake, p)
    assert fake.playlists == [(LINK, True)] and fake.state == "PLAYING"
    run(p.tick())
    assert p.is_in_auto_mode() and db.items_with_status("playing") == []


def test_sonos_playlist_returns_after_every_interruption(client, speakers):
    fake, p = speakers
    play_one_song_to_the_end(client, fake, p, n=1)
    run(p.tick())
    play_one_song_to_the_end(client, fake, p, name="Bob", n=2)
    assert fake.taken_over == 2 and len(fake.playlists) == 2


def test_sonos_waiting_song_plays_right_after_the_fallback_song(client, speakers):
    fake, p = speakers
    db.update_settings({"interrupt_auto_mode": False})
    run(p.start_fallback())
    run(p.tick())
    add(guest(client, "Eve"), 1)
    fake.progress_ms = 190_000
    run(p.tick())
    assert fake.queue == [SONGS[0], uri(1)]
    fake.track_ends()
    run(p.tick())
    assert p.now_playing["added_by"] == "Eve"
    add(guest(client, "Bob"), 2)
    fake.progress_ms = 190_000
    run(p.tick())
    assert fake.queue == [SONGS[0], uri(1), uri(2)]  # our own songs are never dropped


def test_sonos_request_for_the_song_the_playlist_is_playing(client, speakers):
    fake, p = speakers
    run(p.start_fallback())
    fake.queue[0] = uri(1)
    run(p.tick())
    add(guest(client, "Eve"), 1)
    run(p.play_next_now())
    assert fake.taken_over == 1 and fake.queue == [uri(1)]


def test_sonos_stays_silent_without_a_playlist_or_when_told_to(client, speakers):
    fake, p = speakers
    db.update_settings({"fallback_playlist": ""})
    play_one_song_to_the_end(client, fake, p)
    db.update_settings({"fallback_playlist": LINK, "auto_play": False})
    run(p.tick())
    assert fake.playlists == []


def test_sonos_does_not_start_by_itself_after_the_tv(client, speakers):
    fake, p = speakers
    fake.from_queue, fake.state = False, "PLAYING"
    run(p.tick())
    fake.state = "STOPPED"
    run(p.tick())
    assert fake.playlists == []
    run(p.resume_music())  # the admin can start it
    assert len(fake.playlists) == 1


def test_sonos_skip_past_the_last_song_starts_the_playlist(client, speakers):
    fake, p = speakers
    add(guest(client, "Eve"), 1)
    run(p.play_next_now())
    run(p.tick())
    run(p.skip())
    assert len(fake.playlists) == 1
    run(p.tick())
    run(p.skip())  # now it's just the next song of the playlist
    assert len(fake.playlists) == 1 and fake.position == 2


def test_sonos_failure_is_shown_and_not_retried_at_once(client, speakers):
    fake, p = speakers
    tries = []

    async def broken(link, shuffle):
        tries.append(link)
        raise SonosError("Sonos: UPnP Error 800")
    fake.play_playlist = broken
    add(guest(client, "Eve"), 1)
    run(p.play_next_now())
    run(p.tick())
    fake.track_ends()
    p._autostart_after = 0
    with pytest.raises(SonosError):
        run(p.tick())
    p._autostart_after = 0
    run(p.tick())
    assert len(tries) == 1 and "fallback playlist" in p.warning
    db.update_settings({"fallback_playlist": LINK.replace("37i9", "47i9")})
    p._autostart_after = 0
    with pytest.raises(SonosError):
        run(p.tick())  # a new link is tried right away


def test_sonos_commands(client, monkeypatch):
    """What the speaker itself is asked to do."""
    import app.sonos as mod
    calls = []

    class Transport:
        def RemoveTrackRangeFromQueue(self, args):
            calls.append(dict(args))

    class Speaker:
        play_mode, queue_size, avTransport = "SHUFFLE", 10, Transport()

        def clear_queue(self):
            calls.append("clear")

        def play_from_queue(self, index):
            calls.append("play")
            assert 0 <= index < 10

        def get_current_track_info(self):
            assert self.play_mode == "NORMAL"
            return {"playlist_position": "4"}

    class Links:
        def __init__(self, speaker):
            pass

        def add_share_link_to_queue(self, link):
            calls.append(link)
    k = Speaker()
    c = SonosController()
    monkeypatch.setattr(mod, "ShareLinkPlugin", Links)
    monkeypatch.setattr(c, "_coordinator", lambda: k)
    run(c.play_playlist(LINK, True))
    assert calls == ["clear", LINK, "play"] and k.play_mode == "SHUFFLE"
    run(c.play_playlist(LINK, False))
    assert k.play_mode == "REPEAT_ALL"
    run(c.drop_upcoming())
    assert calls[-1]["StartingIndex"] == 5 and calls[-1]["NumberOfTracks"] == 6


# --- Spotify ----------------------------------------------------------------------------

@pytest.fixture
def contexts(client, fake, monkeypatch):
    started = []

    async def play_context(context, device_id=None, shuffle=False):
        started.append(context)
        fake.playing("spotify:track:p1", progress=0)
        fake.playback_state["context"] = {"uri": context}
    monkeypatch.setattr(spotify, "play_context", play_context)
    db.update_settings({"fallback_playlist": LINK})
    return started


def our_song_playing(client, fake, p, progress):
    add(guest(client, "Eve"), 1)
    db.mark_sent(db.items_with_status("queued")[0]["id"])
    fake.playing(uri(1), progress=progress)
    run(p.tick())


def test_spotify_swaps_the_album_for_the_playlist(client, fake, contexts):
    p = Player()
    our_song_playing(client, fake, p, 195_000)
    fake.playing("spotify:track:album2", progress=1000)
    run(p.tick())
    assert contexts == [CONTEXT]
    run(p.tick())
    assert contexts == [CONTEXT] and p.is_in_auto_mode()


def test_spotify_playlist_plays_on_by_itself(client, fake, contexts):
    p = Player()
    our_song_playing(client, fake, p, 195_000)
    fake.playing("spotify:track:p2", progress=1000)
    fake.playback_state["context"] = {"uri": CONTEXT}
    run(p.tick())
    assert contexts == []


def test_spotify_leaves_music_the_host_picked_mid_song(client, fake, contexts):
    p = Player()
    our_song_playing(client, fake, p, 60_000)
    fake.playing("spotify:track:hosts-choice", progress=1000)
    run(p.tick())
    assert contexts == []


def test_spotify_starts_the_playlist_when_playback_stops(client, fake, contexts, no_grace):
    p = Player()
    our_song_playing(client, fake, p, 195_000)
    fake.stopped()
    run(p.tick())
    assert contexts == [CONTEXT]
