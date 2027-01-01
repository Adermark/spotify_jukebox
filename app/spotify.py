import asyncio
import base64
import logging
import time
from urllib.parse import urlencode

import httpx

from . import db
from .config import config

AUTH_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
API_URL = "https://api.spotify.com/v1"
SCOPES = "user-read-playback-state user-modify-playback-state user-read-currently-playing"

CACHE_SECONDS = 24 * 3600  # how long search results and song details are remembered
# How long to wait when a 429 doesn't say.
DEFAULT_WAIT_SECONDS = 5
DEFAULT_QUOTA_WAIT_SECONDS = 600

log = logging.getLogger("jukebox.spotify")


class SpotifyError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class NotConnected(SpotifyError):
    def __init__(self):
        super().__init__(503, "Spotify is not connected yet. The host needs to log in on the admin page.")


class SpotifyLimited(SpotifyError):
    """Spotify refuses this kind of request until retry_at (a 429)."""

    def __init__(self, what: str, reason: str, retry_at: float):
        super().__init__(429, f"{what} is unavailable for {describe_wait(retry_at - time.time())}: {reason}")
        self.what = what
        self.reason = reason
        self.retry_at = retry_at

    @property
    def retry_after(self) -> int:
        return max(1, round(self.retry_at - time.time()))

    def payload(self) -> dict:
        # The web page shows a clock time instead, in the visitor's own time zone.
        return {"detail": str(self), "what": self.what, "reason": self.reason, "retry_at": self.retry_at}


def describe_wait(seconds: float) -> str:
    if seconds < 90:
        return f"{max(1, round(seconds))} seconds"
    if seconds < 90 * 60:
        return f"about {round(seconds / 60)} minutes"
    return f"about {round(seconds / 3600)} hours"


class Cache:
    """Remembers up to `size` values for CACHE_SECONDS, dropping the oldest first."""

    def __init__(self, size: int):
        self.size = size
        self._items: dict = {}  # key -> (expires_at, value), oldest first

    def get(self, key):
        expires_at, value = self._items.get(key, (0, None))
        return value if expires_at > time.time() else None

    def put(self, key, value) -> None:
        self._items.pop(key, None)
        self._items[key] = (time.time() + CACHE_SECONDS, value)
        if len(self._items) > self.size:
            del self._items[next(iter(self._items))]


def request_group(path: str) -> str:
    """Spotify limits groups of endpoints separately, so a used-up search quota must not stop the player."""
    return path.split("/")[1]


def simplify_track(t: dict) -> dict:
    images = t.get("album", {}).get("images") or []
    return {
        "uri": t["uri"],
        "title": t["name"],
        "artists": ", ".join(a["name"] for a in t.get("artists", [])),
        # Images come largest first; pick a small one for lists.
        "album_art": images[-2]["url"] if len(images) > 1 else (images[0]["url"] if images else None),
        "duration_ms": t["duration_ms"],
        "explicit": bool(t.get("explicit")),
    }


class Spotify:
    def __init__(self):
        self.http = httpx.AsyncClient(timeout=10)
        self._refresh_lock = asyncio.Lock()
        self._searches = Cache(500)  # normalised query -> tracks
        self._tracks = Cache(5000)   # track uri -> track
        self._albums = Cache(5000)   # track uri -> album uri

    async def close(self):
        await self.http.aclose()

    # --- OAuth ------------------------------------------------------------------

    def auth_url(self, state: str) -> str:
        return AUTH_URL + "?" + urlencode({
            "client_id": config.client_id,
            "response_type": "code",
            "redirect_uri": config.redirect_uri,
            "scope": SCOPES,
            "state": state,
        })

    def _basic_auth(self) -> dict:
        raw = f"{config.client_id}:{config.client_secret}".encode()
        return {"Authorization": "Basic " + base64.b64encode(raw).decode()}

    async def check_app_credentials(self, client_id: str, client_secret: str) -> str | None:
        """Ask Spotify whether a client id/secret pair is valid. Returns an error message or None."""
        raw = f"{client_id}:{client_secret}".encode()
        try:
            r = await self.http.post(
                TOKEN_URL,
                headers={"Authorization": "Basic " + base64.b64encode(raw).decode()},
                data={"grant_type": "client_credentials"},
            )
        except httpx.HTTPError as e:
            return f"Couldn't reach Spotify to check them: {e}"
        if r.status_code == 200:
            return None
        if r.status_code in (400, 401):
            return "Spotify doesn't accept that Client ID and Client secret. Check that both were copied completely."
        return f"Spotify answered {r.status_code}: {r.text[:200]}"

    async def exchange_code(self, code: str) -> None:
        r = await self.http.post(TOKEN_URL, headers=self._basic_auth(), data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": config.redirect_uri,
        })
        if r.status_code != 200:
            raise SpotifyError(r.status_code, f"Token exchange failed: {r.text}")
        data = r.json()
        db.save_auth(data["access_token"], data["refresh_token"], time.time() + data["expires_in"])

    async def _refresh(self, auth: dict) -> str:
        r = await self.http.post(TOKEN_URL, headers=self._basic_auth(), data={
            "grant_type": "refresh_token",
            "refresh_token": auth["refresh_token"],
        })
        if r.status_code != 200:
            if r.status_code in (400, 401):
                db.clear_auth()  # refresh token revoked; host must log in again
            raise SpotifyError(r.status_code, f"Token refresh failed: {r.text}")
        data = r.json()
        refresh_token = data.get("refresh_token") or auth["refresh_token"]
        db.save_auth(data["access_token"], refresh_token, time.time() + data["expires_in"])
        return data["access_token"]

    async def _access_token(self, force_refresh: bool = False) -> str:
        auth = db.get_auth()
        if auth is None:
            raise NotConnected()
        if not force_refresh and auth["expires_at"] - 60 > time.time():
            return auth["access_token"]
        async with self._refresh_lock:
            auth = db.get_auth()
            if auth is None:
                raise NotConnected()
            if not force_refresh and auth["expires_at"] - 60 > time.time():
                return auth["access_token"]  # another task refreshed while we waited
            return await self._refresh(auth)

    def is_connected(self) -> bool:
        return db.get_auth() is not None

    # --- API ----------------------------------------------------------------------

    # Calling on during a used-up quota can prolong the wait, which may be many hours. So the
    # end time is saved and survives restarts. It belongs to one Spotify app: a new one starts fresh.

    def _limits(self) -> dict:
        saved = db.get_state("spotify_limits") or {}
        return saved.get("groups", {}) if saved.get("client_id") == config.client_id else {}

    def _check_limit(self, path: str) -> None:
        limit = self._limits().get(request_group(path))
        if limit and limit["until"] > time.time():
            raise self._limited(path, limit)

    def _limited(self, path: str, limit: dict) -> SpotifyLimited:
        what = {"search": "Search", "tracks": "Adding songs"}.get(request_group(path), "Spotify playback control")
        reason = ("the jukebox has used up its Spotify requests for now" if limit["quota"]
                  else "Spotify asked the jukebox to slow down")
        return SpotifyLimited(what, reason, limit["until"])

    def _save_limit(self, path: str, r: httpx.Response) -> SpotifyLimited:
        try:
            quota = r.json()["error"]["reason"] == "QUOTA_EXCEEDED"
        except Exception:
            quota = False  # a plain rate limit has no reason
        try:
            wait = max(1, int(r.headers["Retry-After"]))
        except (KeyError, ValueError):
            wait = DEFAULT_QUOTA_WAIT_SECONDS if quota else DEFAULT_WAIT_SECONDS
        limit = {"until": time.time() + wait, "quota": quota}
        groups = {g: v for g, v in self._limits().items() if v["until"] > time.time()}
        groups[request_group(path)] = limit
        db.set_state("spotify_limits", {"client_id": config.client_id, "groups": groups})
        log.warning("Spotify refused %s (%s); not calling it again for %s s", path, "quota used up" if quota else "rate limit", wait)
        return self._limited(path, limit)

    async def _request(self, method: str, path: str, **kwargs):
        self._check_limit(path)
        token = await self._access_token()
        for attempt in range(2):
            r = await self.http.request(
                method, API_URL + path, headers={"Authorization": f"Bearer {token}"}, **kwargs
            )
            if r.status_code == 401 and attempt == 0:
                token = await self._access_token(force_refresh=True)
                continue
            break
        if r.status_code == 429:
            raise self._save_limit(path, r)
        if r.status_code >= 400:
            try:
                message = r.json()["error"]["message"]
            except Exception:
                message = r.text
            raise SpotifyError(r.status_code, message)
        if r.status_code == 204 or not r.content:
            return None
        try:
            return r.json()
        except ValueError:
            return None  # some player endpoints return non-JSON bodies

    def _remember(self, raw: dict) -> dict:
        track = simplify_track(raw)
        self._tracks.put(track["uri"], track)
        if album_uri := raw.get("album", {}).get("uri"):
            self._albums.put(track["uri"], album_uri)
        return track

    async def search(self, query: str, limit: int = 10) -> list[dict]:
        key = " ".join(query.lower().split())
        found = self._searches.get(key)
        if found is None:
            found = await self._search(query)
            self._searches.put(key, found)
        return [dict(t) for t in found[:limit]]

    async def _search(self, query: str) -> list[dict]:
        # Always the most Spotify gives (10), so a remembered search fits any limit.
        # No market=from_token: that requires the user-read-private scope (403 otherwise).
        data = await self._request("GET", "/search", params={"q": query, "type": "track", "limit": 10})
        return [self._remember(t) for t in data["tracks"]["items"] if t]

    async def track(self, track_id: str) -> dict:
        known = self._tracks.get(f"spotify:track:{track_id}")
        return dict(known or self._remember(await self._request("GET", f"/tracks/{track_id}")))

    async def playback(self) -> dict | None:
        return await self._request("GET", "/me/player")

    async def add_to_queue(self, uri: str) -> None:
        await self._request("POST", "/me/player/queue", params={"uri": uri})

    async def devices(self) -> list[dict]:
        return (await self._request("GET", "/me/player/devices"))["devices"]

    async def queue(self) -> tuple[str | None, list[str]]:
        """(currently playing uri, upcoming uris). Upcoming = manually queued songs, then the
        rest of the playlist/album."""
        data = await self._request("GET", "/me/player/queue") or {}
        current = (data.get("currently_playing") or {}).get("uri")
        return current, [t.get("uri") for t in data.get("queue") or []]

    async def play_now(self, uri: str, device_id: str | None = None, position_ms: int = 0) -> None:
        if not device_id:
            raise SpotifyError(404, "No Spotify device found. Open Spotify on the host device first.")
        # Start the track inside its album rather than with {"uris": [uri]}: the Windows desktop
        # client accepts a bare-uris play (204) but stays silent. If our queue then runs dry,
        # Spotify simply continues the album.
        album_uri = self._albums.get(uri)
        if not album_uri:
            album_uri = (await self._request("GET", f"/tracks/{uri.rsplit(':', 1)[-1]}"))["album"]["uri"]
            self._albums.put(uri, album_uri)
        await self._request("PUT", "/me/player/play", params={"device_id": device_id}, json={
            "context_uri": album_uri,
            "offset": {"uri": uri},
            "position_ms": max(0, position_ms),
        })

    async def play_context(self, uri: str, device_id: str | None = None, shuffle: bool = False) -> None:
        """Play a whole playlist or album, on repeat."""
        if not device_id:
            raise SpotifyError(404, "No Spotify device found. Open Spotify on the host device first.")
        await self._request("PUT", "/me/player/play", params={"device_id": device_id}, json={"context_uri": uri})
        for path, state in (("shuffle", str(shuffle).lower()), ("repeat", "context")):
            try:
                await self._request("PUT", f"/me/player/{path}", params={"state": state, "device_id": device_id})
            except SpotifyError:
                pass  # some devices don't support it; the music plays anyway

    async def pause(self) -> None:
        await self._request("PUT", "/me/player/pause")

    async def resume(self, device_id: str | None = None) -> None:
        await self._request("PUT", "/me/player/play", params={"device_id": device_id} if device_id else None)

    async def skip(self) -> None:
        await self._request("POST", "/me/player/next")

    async def set_volume(self, percent: int, device_id: str | None = None) -> None:
        params = {"volume_percent": max(0, min(100, percent))}
        if device_id:
            params["device_id"] = device_id
        await self._request("PUT", "/me/player/volume", params=params)


spotify = Spotify()
