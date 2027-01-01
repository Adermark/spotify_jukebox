# Must come first: it points the app at temporary folders before app modules load.
from tests.test_api import client  # noqa: F401

import logging
import os
import time

import pytest

from app import logfile


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setenv("LOG_DIR", str(tmp_path / "logs"))
    yield tmp_path / "logs"
    logfile.stop()


def aged(path, days):
    path.write_text("x")
    os.utime(path, (time.time() - days * 86400,) * 2)
    return path


def test_start_writes_a_session_file_and_removes_only_old_logs(folder):
    folder.mkdir()
    old, rotated = aged(folder / "jukebox-a.log", 5.1), aged(folder / "jukebox-a.log.1", 6)
    recent, other = aged(folder / "jukebox-b.log", 4.9), aged(folder / "notes.log", 50)
    path = logfile.start()
    logging.getLogger("jukebox").warning("Håkan went wrong")
    assert "Håkan went wrong" in path.read_text(encoding="utf-8")
    assert not old.exists() and not rotated.exists()
    assert recent.exists() and other.exists()  # other programs' files are left alone


def test_routine_requests_and_secrets_stay_out(folder, caplog):
    caplog.set_level(logging.INFO)
    caplog.set_level(logging.INFO, "uvicorn.access")
    caplog.set_level(logging.INFO, "httpx")
    path = logfile.start()
    access, http = logging.getLogger("uvicorn.access"), logging.getLogger("httpx")
    line = '%s - "%s %s HTTP/%s" %d'
    access.info(line, "1.2.3.4:5", "GET", "/api/state", "1.1", 200)
    access.info(line, "1.2.3.4:5", "GET", "/static/app.js", "1.1", 304)
    http.info('HTTP Request: GET https://api.spotify.com/v1/me/player "HTTP/1.1 200 OK"')
    access.info(line, "1.2.3.4:5", "GET", "/api/state", "1.1", 500)
    access.info(line, "1.2.3.4:5", "GET", "/callback?code=abc123&state=xyz", "1.1", 307)
    http.info('HTTP Request: GET https://api.spotify.com/v1/search?q=a "HTTP/1.1 429 Too Many Requests"')
    lines = path.read_text(encoding="utf-8").splitlines()[1:]  # the first names the file
    assert len(lines) == 3
    assert "500" in lines[0] and "code=***&state=***" in lines[1] and "429" in lines[2]


def test_runs_without_a_log_file_if_the_folder_cant_be_made(folder):
    folder.write_text("a file is in the way")
    assert logfile.start() is None
