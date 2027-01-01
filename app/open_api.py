"""Open API: search and add songs from other programs, such as a local AI model with tool calling.

There's no login: callers say who they are with a name, just like guests on the web page,
and the host's rules apply the same way. The host can turn it off under Settings.

It's its own small app (mounted at /api/open), so its OpenAPI description lists only these
endpoints. Point a tool-calling setup at /api/open/openapi.json; people can try it at /api/open/docs.
"""
import re

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, model_validator

from . import db
from .adding import add_song
from .player import upcoming
from .playback import playback
from .spotify import SpotifyError, SpotifyLimited, spotify

_WORDS = re.compile(r"\w+")

open_app = FastAPI(
    title="Jukebox",
    version="1.0",
    description=(
        "Search Spotify and add songs to the shared jukebox queue. No login: give the name of the "
        "person the song is for, like guests do on the web page. The host's rules apply, such as how "
        "many songs one person can have waiting. When a request is refused, `detail` explains why in "
        "words you can pass on to the person."
    ),
)
# Browser-based AI tools call the API from their own page. Nothing here uses cookies.
open_app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "POST"], allow_headers=["*"])


@open_app.exception_handler(SpotifyError)
async def spotify_error_handler(request: Request, exc: SpotifyError):
    if isinstance(exc, SpotifyLimited):
        return JSONResponse(exc.payload(), status_code=429, headers={"Retry-After": str(exc.retry_after)})
    status = exc.status if 400 <= exc.status < 600 else 502
    return JSONResponse({"detail": str(exc)}, status_code=status)


@open_app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    """One readable sentence instead of FastAPI's list of field errors."""
    problems = []
    for e in exc.errors():
        field = ".".join(str(x) for x in e.get("loc", ()) if x not in ("body", "query"))
        message = str(e.get("msg", "")).removeprefix("Value error, ")
        problems.append(f"{field}: {message}" if field else message)
    return JSONResponse({"detail": "; ".join(problems) or "Invalid request"}, status_code=422)


def require_enabled() -> None:
    if not db.get_settings()["open_api"]:
        raise HTTPException(403, "The host has turned off the jukebox API")
    if not spotify.is_connected():
        raise HTTPException(503, "The jukebox isn't connected to Spotify yet")


# --- models -----------------------------------------------------------------------------

class Song(BaseModel):
    uri: str = Field(description="Spotify track URI, e.g. spotify:track:4uLU6hMCjMI75M1A2tKUQC")
    title: str
    artists: str
    duration_seconds: int


class QueuedSong(BaseModel):
    position: int = Field(description="1 = plays next")
    title: str
    artists: str
    added_by: str
    locked: bool = Field(description="Already handed to the speakers, so it can't move any more")


class NowPlaying(BaseModel):
    title: str
    artists: str
    added_by: str | None = Field(description="Who added it, or null if it isn't a jukebox song (fallback music)")
    playing: bool = Field(description="false when paused")


class QueueInfo(BaseModel):
    now_playing: NowPlaying | None
    queue: list[QueuedSong]
    requests_open: bool
    max_songs_per_person: int = Field(description="0 = no limit")


class AddRequest(BaseModel):
    name: str = Field(min_length=1, max_length=30, description="Who the song is for, as they'd write their name")
    uri: str | None = Field(None, description="Spotify track URI from search_songs. Give this or query.")
    query: str | None = Field(None, max_length=100,
                              description="Search words, e.g. 'Dancing Queen ABBA'. The best match is added. "
                                          "Give this or uri.")

    @model_validator(mode="after")
    def one_of_uri_or_query(self):
        if not (self.uri or (self.query or "").strip()):
            raise ValueError("Give either uri or query")
        return self


class AddResult(BaseModel):
    message: str = Field(description="A sentence to tell the person")
    song: Song
    position: int = Field(description="Place in the queue, 1 = plays next. It can change as others add songs.")
    added_by: str


def best_match(query: str, results: list[dict]) -> dict:
    """The result whose title and artists contain the most of the query's words.

    Spotify's own order isn't enough: asked for a single result, it can return a different
    song than the top one of a longer list ("dancing queen abba" gave "Wannabe").
    Ties keep Spotify's order.
    """
    words = set(_WORDS.findall(query.lower()))
    def score(track: dict) -> int:
        return len(words & set(_WORDS.findall(f"{track['title']} {track['artists']}".lower())))
    return max(results, key=score)  # max keeps the first of equal scores


def song(track: dict) -> Song:
    return Song(uri=track["uri"], title=track["title"], artists=track["artists"],
                duration_seconds=round(track["duration_ms"] / 1000))


# --- endpoints --------------------------------------------------------------------------

@open_app.get("/search", operation_id="search_songs", response_model=list[Song],
              dependencies=[Depends(require_enabled)])
async def search_songs(q: str = Query(min_length=1, max_length=100, description="Song, artist or both"),
                       limit: int = Query(5, ge=1, le=10, description="How many results")):
    """Search Spotify for songs. Use a result's uri with add_song."""
    return [song(t) for t in await spotify.search(q.strip(), limit=limit)]


@open_app.get("/queue", operation_id="get_queue", response_model=QueueInfo,
              dependencies=[Depends(require_enabled)])
async def get_queue():
    """What's playing now and the songs waiting, in play order, with who added each."""
    np = playback.now_playing
    s = db.get_settings()
    return QueueInfo(
        now_playing=NowPlaying(title=np["title"], artists=np["artists"], added_by=np.get("added_by"),
                               playing=bool(np.get("is_playing"))) if np else None,
        queue=[QueuedSong(position=n, title=i["title"], artists=i["artists"], added_by=i["added_by"],
                          locked=i["status"] != "queued")
               for n, i in enumerate(upcoming(), start=1)],
        requests_open=s["requests_open"],
        max_songs_per_person=s["max_songs_per_user"],
    )


@open_app.post("/queue", operation_id="add_song", response_model=AddResult,
               dependencies=[Depends(require_enabled)])
async def add_to_queue(body: AddRequest, background: BackgroundTasks):
    """Add a song to the queue for someone. Give a uri from search_songs, or a query to add the best match."""
    name = " ".join(body.name.split())
    if not name:
        raise HTTPException(422, "Give the name of the person the song is for")
    uri = body.uri
    if not uri:
        results = await spotify.search(body.query.strip(), limit=10)
        if not results:
            raise HTTPException(404, f"No song found for \"{body.query.strip()}\"")
        uri = best_match(body.query, results)["uri"]
    user = db.user_by_name(name)
    item_id, track = await add_song(user, uri, background)
    position = next((n for n, i in enumerate(upcoming(), start=1) if i["id"] == item_id), 0)
    return AddResult(
        message=f"Added \"{track['title']}\" by {track['artists']} for {user['name']}. "
                f"It's number {position} in the queue.",
        song=song(track), position=position, added_by=user["name"],
    )
