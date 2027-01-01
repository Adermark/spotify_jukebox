"""Logs every change to the queue and the order it gives, so complaints about the order can be checked."""
import logging

from .player import upcoming

log = logging.getLogger("jukebox.queue")

_logged: list[int] = []  # the waiting songs, in the order last logged


def _clean(text: str) -> str:
    return " ".join(text.split())  # one line per entry, whatever a name contains


def describe(item: dict) -> str:
    return _clean(f"\"{item['title']}\" ({item['added_by']})")


def added(item_id: int) -> None:
    queue = upcoming()
    for place, item in enumerate(queue, start=1):
        if item["id"] == item_id:
            log.info("Added: %s, place %d of %d", describe(item), place, len(queue))
    log_order()


def removed(item: dict, by: str) -> None:
    log.info("Removed by %s: %s", _clean(by), describe(item))
    log_order()


def moved_to_top(item: dict) -> None:
    log.info("Moved to the top by the host: %s", describe(item))
    log_order()


def log_order() -> None:
    """Log the queue if the waiting songs or their order changed since last time."""
    global _logged
    queue = upcoming()
    waiting = [i["id"] for i in queue if i["status"] == "queued"]
    if waiting == _logged:
        return
    _logged = waiting
    songs = [describe(i) + (" [already at the player]" if i["status"] == "sent" else "") for i in queue]
    log.info("Order now: %s", " | ".join(f"{n}. {s}" for n, s in enumerate(songs, start=1)) or "empty")
