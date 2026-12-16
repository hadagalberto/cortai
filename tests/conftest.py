import json
import os
import runpy
import socket
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

from cortai.db import DB
from pipeline.config import Config


@dataclass
class Clock:
    now: float = 1_700_000_000.0
    strftime = staticmethod(time.strftime)
    localtime = staticmethod(time.localtime)

    def time(self) -> float:
        return self.now

    monotonic = time


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch, tmp_path):
    from cortai import publish_youtube

    def offline(*args, **kwargs):
        pytest.fail("The suite must use fakes for network I/O")

    for name in ("connect", "connect_ex", "bind", "sendto"):
        monkeypatch.setattr(socket.socket, name, offline)
    for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr"):
        monkeypatch.setattr(socket, name, offline)
    for key in tuple(os.environ):
        if key.startswith("CORTAI_") or key in {
            "OPENROUTER_API_KEY",
            "GROQ_API_KEY",
            "OPENAI_API_KEY",
            "PANEL_PASSWORD",
        }:
            monkeypatch.delenv(key)
    monkeypatch.setattr(publish_youtube, "CLIENT_SECRET_CANDIDATES", [tmp_path / "client_secret.json"])
    monkeypatch.setattr(publish_youtube, "TOKEN_PATH", tmp_path / "youtube_token.json")


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def cfg(tmp_path):
    config = Config.load(tmp_path / "missing-config.json")
    return Config(
        {
            **config.data,
            "work_dir": str(tmp_path / "work"),
            "out_dir": str(tmp_path / "out"),
        }
    )


@pytest.fixture
def db(cfg):
    state = DB(cfg.work_dir / "cortai.db")
    try:
        yield state
    finally:
        state.conn().close()


@pytest.fixture
def stream_id(db):
    return db.add_stream("demo", "https://live.example.invalid/demo", "other", "Demo")


@pytest.fixture
def cli(cfg, db, tmp_path, monkeypatch):
    from pipeline import util

    config = tmp_path / "cli.json"
    config.write_text(json.dumps(cfg.data), encoding="utf-8")
    monkeypatch.setattr(util, "load_dotenv", lambda: None)
    main = runpy.run_path(str(Path(__file__).resolve().parents[1] / "cortai.py"))["main"]
    monkeypatch.setitem(main.__globals__, "db_for", lambda cfg: db)
    return main, config
