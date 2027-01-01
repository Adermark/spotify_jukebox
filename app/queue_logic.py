"""Ordering of the jukebox queue. Pure functions, so the rules are easy to test."""
import re


def order_queue(
    items: list[dict],
    *,
    fair_rotation: bool,
    allow_consecutive: bool,
    last_user_id: int | None = None,
    last_turns: dict[int, float] | None = None,
) -> list[dict]:
    """Return queued items in play order.

    items: dicts with at least id, user_id, added_at, priority.
    last_user_id: who added the song playing / sent to Spotify last, so the
        "no consecutive" rule also applies across that boundary.
    last_turns: when each user's latest song was handed to the player.

    Rules, in order:
      1. Items the admin moved to the top (priority > 0) go first, newest pin first.
      2. Fair rotation: users stand in a line. After a song of yours, you go to the back.
         With nothing waiting, you join the back when you add a song. So everyone's 1st
         song comes before anyone's 2nd, and that stays true as songs are played.
      3. No consecutive: avoid the same user twice in a row when another user's song
         is available.
    """
    by_time = sorted(items, key=lambda i: (i["added_at"], i["id"]))
    pinned = sorted((i for i in by_time if i["priority"] > 0), key=lambda i: -i["priority"])
    rest = [i for i in by_time if i["priority"] <= 0]

    last = pinned[-1]["user_id"] if pinned else last_user_id
    if fair_rotation:
        # Pinned songs will have played by then, so they count as turns too.
        rest = _take_turns(rest, last_turns or {}, [i["user_id"] for i in pinned], last, allow_consecutive)
    elif not allow_consecutive:
        rest = _spread(rest, last)

    return pinned + rest


def _take_turns(items: list[dict], last_turns: dict[int, float], turns_before: list[int],
                last_user_id: int | None, allow_consecutive: bool) -> list[dict]:
    """Play the queue out: each time, the user who has been in line the longest gets a turn."""
    waiting: dict[int, list[dict]] = {}  # each user's songs, oldest first
    for item in items:
        waiting.setdefault(item["user_id"], []).append(item)
    # Place in line: real times first, then the turns given while playing the queue out.
    line = {user: (0, max(songs[0]["added_at"], last_turns.get(user, 0)), songs[0]["id"])
            for user, songs in waiting.items()}
    turn = 0
    for user in turns_before:
        turn += 1
        line[user] = (1, turn, 0)
    out = []
    while waiting:
        others = [u for u in waiting if allow_consecutive or u != last_user_id]
        user = min(others or waiting, key=line.__getitem__)
        out.append(waiting[user].pop(0))
        if not waiting[user]:
            del waiting[user]
        turn += 1
        line[user] = (1, turn, 0)
        last_user_id = user
    return out


def _spread(items: list[dict], last_user_id: int | None) -> list[dict]:
    """Greedily pick the earliest item whose user differs from the previous one."""
    remaining = list(items)
    out = []
    while remaining:
        idx = next((k for k, it in enumerate(remaining) if it["user_id"] != last_user_id), 0)
        item = remaining.pop(idx)
        out.append(item)
        last_user_id = item["user_id"]
    return out


# "Song - Remastered 2011", "Song (Live)", "Song [Radio Edit]", "Song - feat. X": the same song.
_VERSION_SUFFIX = re.compile(r"\s+-\s+.*$")
_BRACKETS = re.compile(r"[(\[].*?[)\]]")
_NON_WORD = re.compile(r"[\W_]+")


def song_key(title: str, artists: str) -> str:
    """A rough identity for a song, so different versions of it count as the same song.

    Uses the title without version notes and the first artist. It can't be perfect: a
    "Part 2" after a dash also counts as the same song.
    """
    def clean(text: str) -> str:
        return _NON_WORD.sub(" ", text).strip().lower()
    name = clean(_BRACKETS.sub(" ", _VERSION_SUFFIX.sub("", title))) or clean(title)
    return f"{name}|{clean((artists or '').split(',')[0])}"


def songs_until_allowed(track: dict, recent: list[dict], gap: int) -> int | None:
    """How many more songs must play before track may be requested again, or None if it may.

    recent: the last played songs, newest first (the one playing now first).
    """
    key = song_key(track["title"], track["artists"])
    for played_ago, item in enumerate(recent[:gap]):
        if song_key(item["title"], item["artists"]) == key:
            return gap - played_ago
    return None
