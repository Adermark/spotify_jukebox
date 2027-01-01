"""The fallback playlist: what plays when a jukebox song ends and the queue is empty."""
import re

from . import db

LINK = re.compile(r"(?:open\.spotify\.com/(?:intl-[\w-]+/)?|spotify:)(playlist|album)[/:]([A-Za-z0-9]{22})(?![A-Za-z0-9])")


def clean_link(text: str) -> str:
    """Turn a pasted Spotify link or URI into a plain link ("" = no fallback playlist)."""
    text = str(text or "").strip()
    if not text:
        return ""
    m = LINK.search(text)
    if not m:
        raise ValueError("That isn't a Spotify playlist or album link. In Spotify, use Share > Copy link to playlist.")
    return f"https://open.spotify.com/{m.group(1)}/{m.group(2)}"


def fallback_link() -> str:
    return db.get_settings()["fallback_playlist"]


def context_uri(link: str) -> str:
    """https://open.spotify.com/playlist/ID -> spotify:playlist:ID"""
    kind, id_ = LINK.search(link).groups()
    return f"spotify:{kind}:{id_}"
