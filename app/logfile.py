"""Writes a log file per session (one start of the jukebox) and removes old ones."""
import logging
import os
import re
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .config import PROJECT_DIR

KEEP_DAYS = 5
MAX_BYTES = 10_000_000  # a very long session continues in a new file; only the last two are kept

log = logging.getLogger("jukebox.logfile")

# Requests the pages and the playback loop repeat every few seconds. Only failures are worth keeping.
_ROUTINE = re.compile(r'"GET (/api/state|/api/admin/status|/static/\S*) HTTP/\S+" (2\d\d|304)'
                      r'|GET https://api\.spotify\.com/v1/me/player "HTTP/\S+ 2\d\d')
_SECRET = re.compile(r"([?&](?:token|code|state)=)[^&\s\"]+")

_handler: logging.Handler | None = None


def log_dir() -> Path:
    return Path(os.getenv("LOG_DIR") or PROJECT_DIR / "logs")


class _Formatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return _SECRET.sub(r"\1***", super().format(record))  # one-time login codes in links


def _worth_keeping(record: logging.LogRecord) -> bool:
    return record.levelno > logging.INFO or not _ROUTINE.search(record.getMessage())


def remove_old(folder: Path) -> None:
    """Delete the jukebox's own logs that were last written more than KEEP_DAYS ago."""
    for path in folder.glob("jukebox-*.log*"):
        try:
            if path.stat().st_mtime < time.time() - KEEP_DAYS * 86400:
                path.unlink()
        except OSError as e:
            log.warning("Couldn't remove the old log %s: %s", path.name, e)


def _loggers() -> list[logging.Logger]:
    """The root logger, plus uvicorn's, which don't pass their messages on to it."""
    uvicorn = [logging.getLogger(name) for name in ("uvicorn", "uvicorn.access")]
    return [logging.getLogger()] + [lg for lg in uvicorn if not lg.propagate]


def stop() -> None:
    global _handler
    if _handler:
        for name in (None, "uvicorn", "uvicorn.access"):
            logging.getLogger(name).removeHandler(_handler)
        _handler.close()
        _handler = None


def start() -> Path | None:
    """Start this session's log file. The jukebox runs without one if it can't be written."""
    global _handler
    stop()
    folder = log_dir()
    path = folder / time.strftime("jukebox-%Y-%m-%d_%H%M%S.log")
    try:
        folder.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(path, maxBytes=MAX_BYTES, backupCount=1, encoding="utf-8")
    except OSError as e:
        log.warning("Couldn't write a log file in %s: %s", folder, e)
        return None
    handler.setFormatter(_Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handler.addFilter(_worth_keeping)
    for logger in _loggers():
        logger.addHandler(handler)
    _handler = handler
    remove_old(folder)
    log.info("Logging this session to %s", path)
    return path
