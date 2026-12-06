import os
import socket
import time
from dataclasses import dataclass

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
def isolated_environment(monkeypatch):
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
