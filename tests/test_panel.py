import json
from http.client import HTTPResponse
from io import BytesIO
from urllib.parse import urlencode

import pytest

from cortai.auth import Auth
from cortai.server import _handler


class MemoryConnection:
    def __init__(self, raw):
        self.request = BytesIO(raw)
        self.response = BytesIO()

    def makefile(self, mode, *args):
        assert mode == "rb"
        return self.request

    def sendall(self, data):
        self.response.write(data)


class ResponseReader:
    def __init__(self, stream):
        self.stream = stream

    def makefile(self, mode):
        assert mode == "rb"
        self.stream.seek(0)
        return self.stream


def request(handler, method, path, body=b"", cookie=""):
    # Exercise the real HTTP parsing and response framing on byte streams with no sockets.
    headers = (
        f"{method} {path} HTTP/1.1\r\nHost: panel.example.invalid\r\n"
        f"Connection: close\r\nContent-Length: {len(body)}\r\nCookie: {cookie}\r\n\r\n"
    )
    connection = MemoryConnection(headers.encode("ascii") + body)
    handler(connection, ("192.0.2.5", 12345), None)
    with HTTPResponse(ResponseReader(connection.response)) as response:
        response.begin()
        return response.status, response.headers, response.read()


def test_panel_requires_login_and_cookie_expires(cfg, db, monkeypatch, clock):
    monkeypatch.setattr("cortai.auth.time", clock)
    auth_path = cfg.work_dir / "auth.json"
    secret_word = "synthetic panel password"
    Auth(auth_path).set_password(secret_word)
    auth = Auth(auth_path)
    handle = _handler(cfg, db, auth, cookie_secure=True)

    assert request(handle, "GET", "/api/config")[0] == 401
    rejected, headers, page = request(handle, "POST", "/login", b"password=wrong")
    assert rejected == 200 and b"senha incorreta" in page
    assert "Set-Cookie" not in headers
    status, headers, _ = request(
        handle, "POST", "/login", urlencode({"password": secret_word}).encode()
    )
    assert status == 302
    assert headers["Location"] == "/"
    cookie, *attrs = headers["Set-Cookie"].split("; ")
    assert {"HttpOnly", "SameSite=Strict", "Secure", "Max-Age=43200"} <= set(attrs)
    assert request(handle, "GET", "/api/config", cookie=cookie)[0] == 200
    # The signed expiry is exclusive at 12 hours, and changing it breaks the signature.
    assert request(handle, "GET", "/api/config", cookie=cookie + "b")[0] == 401
    clock.now += 12 * 3600
    assert request(handle, "GET", "/api/config", cookie=cookie)[0] == 401


def test_panel_requires_five_failed_attempts_for_per_ip_lockout(
    cfg, monkeypatch, clock
):
    monkeypatch.setattr("cortai.auth.time", clock)
    auth = Auth(cfg.work_dir / "auth.json")
    password = "another synthetic password"
    auth.set_password(password)
    for _ in range(5):
        assert auth.login("192.0.2.5", "wrong") == (False, "senha incorreta")
    ok, error = auth.login("192.0.2.5", password)
    assert not ok and "muitas tentativas" in error
    assert auth.login("192.0.2.6", password)[0]
    clock.now += 300
    assert auth.login("192.0.2.5", password)[0]


@pytest.mark.parametrize("body", [b"{", b"[]", b'{"url":"ftp://example.invalid/demo"}'])
def test_panel_rejects_bad_stream_requests_without_changing_state(cfg, db, body):
    status, _, payload = request(_handler(cfg, db), "POST", "/api/streams", body)
    assert status == 400
    assert json.loads(payload)["ok"] is False
    assert db.streams(None) == []


def test_panel_adds_then_stops_stream(cfg, db):
    http = _handler(cfg, db)
    status, _, payload = request(
        http, "POST", "/api/streams", b'{"url":"https://example.invalid/Demo?a=b"}'
    )
    assert status == 200
    assert json.loads(payload)["slug"] == "demo"
    assert request(http, "POST", "/api/streams/demo/stop")[0] == 200
    assert db.streams() == []
    (row,) = db.streams(None)
    assert row["status"] == "stopped"
