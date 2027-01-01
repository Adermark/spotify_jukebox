"""Adding a song to the queue, with all the host's rules. Used by the guest web page and the open API."""
import logging
import re

from fastapi import BackgroundTasks, HTTPException

from . import db, queue_log
from .player import upcoming
from .playback import playback
from .queue_logic import song_key, songs_until_allowed
from .spotify import spotify

log = logging.getLogger("jukebox")

TRACK_URI = re.compile(r"^spotify:track:([A-Za-z0-9]{22})$")


async def add_song(user: dict, uri: str, background: BackgroundTasks) -> tuple[int, dict]:
    """Check the rules and add the song for user. Returns (queue item id, track).

    Raises HTTPException with a message meant for the person adding the song.
    """
    m = TRACK_URI.match(uri)
    if not m:
        raise HTTPException(400, "Not a Spotify track")
    if user["blocked"]:
        raise HTTPException(403, "You have been blocked by the host")
    s = db.get_settings()
    if not s["requests_open"]:
        raise HTTPException(403, "Requests are closed right now")
    if s["max_songs_per_user"] and db.count_user_active(user["id"]) >= s["max_songs_per_user"]:
        raise HTTPException(403, f"You already have {s['max_songs_per_user']} songs in the queue")

    # Look the track up ourselves rather than trusting details from the caller.
    track = await spotify.track(m.group(1))
    if s["repeat_gap_songs"]:
        check_not_repeated(track, s["repeat_gap_songs"])
    if s["no_duplicates"] and db.track_is_active(track["uri"]):
        raise HTTPException(409, "That song is already in the queue")
    if not s["allow_explicit"] and track["explicit"]:
        raise HTTPException(403, "Explicit songs aren't allowed")
    if s["max_track_minutes"] and track["duration_ms"] > s["max_track_minutes"] * 60_000:
        raise HTTPException(403, f"Songs longer than {s['max_track_minutes']} minutes aren't allowed")

    was_empty = not upcoming()
    item_id = db.add_item(user["id"], track)
    queue_log.added(item_id)

    # Interrupt auto-mode (fallback playlist / radio) if the queue was empty. It fades the
    # music out first, so it runs after the response: the guest doesn't wait for the fade.
    if (was_empty and playback.is_in_auto_mode()
            and s["auto_play"] and s.get("interrupt_auto_mode", True) and playback.can_play()):
        background.add_task(interrupt_auto_mode)
    return item_id, track


def check_not_repeated(track: dict, gap: int) -> None:
    """Refuse a song (or another version of it) that's waiting in the queue or played recently."""
    key = song_key(track["title"], track["artists"])
    if any(song_key(i["title"], i["artists"]) == key for i in db.items_with_status("queued", "sent")):
        raise HTTPException(409, f"A version of \"{track['title']}\" is already in the queue")
    recent = db.recently_played(gap)
    wait = songs_until_allowed(track, recent, gap)
    if wait is None:
        return
    when = "is playing right now" if song_key(recent[0]["title"], recent[0]["artists"]) == key else "played recently"
    raise HTTPException(409, f"\"{track['title']}\" {when}. To give other songs a turn, it can be requested "
                             f"again after {wait} more song{'s' if wait != 1 else ''}.")


async def interrupt_auto_mode() -> None:
    try:
        await playback.interrupt_auto_mode()
    except Exception as e:
        log.warning("Could not interrupt auto-mode: %s", e)
