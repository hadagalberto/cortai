import base64
import errno
import json
from unittest.mock import Mock
from http.client import HTTPResponse
from io import BytesIO
from urllib.parse import quote, urlencode

import pytest

from cortai.auth import Auth
from cortai import assets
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

    def settimeout(self, seconds):
        assert seconds > 0


class ResponseReader:
    def __init__(self, stream):
        self.stream = stream

    def makefile(self, mode):
        assert mode == "rb"
        self.stream.seek(0)
        return self.stream


def request(handler, method, path, body=b"", cookie="", *, host="panel.example.invalid",
            extra_headers="", length=None):
    # Exercise the real HTTP parsing and response framing on byte streams with no sockets.
    headers = (
        f"{method} {path} HTTP/1.1\r\nHost: {host}\r\n"
        f"Connection: close\r\nContent-Length: {len(body) if length is None else length}\r\n"
        f"Cookie: {cookie}\r\n{extra_headers}\r\n"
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


def test_failed_password_save_keeps_previous_password_and_session(cfg, monkeypatch):
    auth = Auth(cfg.work_dir / "panel_auth.json")
    auth.set_password("synthetic original")
    existing = auth.issue()
    old_state = auth.path.read_bytes()
    monkeypatch.setattr("cortai.auth.replace_text", Mock(side_effect=PermissionError))
    with pytest.raises(PermissionError):
        auth.set_password("synthetic replacement")

    # A failed write cannot change the active password or revoke sessions.
    assert auth.path.read_bytes() == old_state
    assert auth.validate(existing)
    assert auth.login("192.0.2.5", "synthetic original")[0]
    assert not auth.login("192.0.2.5", "synthetic replacement")[0]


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


def test_panel_reports_missing_stream_on_stop(cfg, db):
    status, _, payload = request(_handler(cfg, db), "POST", "/api/streams/missing/stop")
    # A stream removed since the panel last refreshed has no resource to stop (RFC 9110 §15.5.5).
    assert status == 404
    assert json.loads(payload) == {"ok": False, "error": "live nao cadastrada"}


@pytest.mark.parametrize(("failure", "expected_status"), [(errno.EBUSY, 200), (errno.EACCES, 400)])
def test_panel_saves_bind_mounted_config_only_for_busy_rename(
    cfg, db, tmp_path, monkeypatch, failure, expected_status
):
    cfg.path = tmp_path / "config.json"
    initial = b'{"render":{"fps":30}}'
    cfg.path.write_bytes(initial)
    replace = type(cfg.path).replace

    def replace_file(source, target):
        if target == cfg.path:
            raise OSError(failure, "synthetic rename failure")
        return replace(source, target)

    monkeypatch.setattr(type(cfg.path), "replace", replace_file)
    status, _, _ = request(_handler(cfg, db), "POST", "/api/config", b'{"render":{"fps":24}}')
    # A busy mount permits the in-place fallback. Permission errors leave the old file intact.
    assert status == expected_status
    assert cfg["render"]["fps"] == (24 if failure == errno.EBUSY else 30)
    if failure == errno.EBUSY:
        assert json.loads(cfg.path.read_text(encoding="utf-8")) == {"render": {"fps": 24}}
    else:
        assert cfg.path.read_bytes() == initial
    assert cfg.path.with_suffix(".json.bak").read_bytes() == initial
    assert list(tmp_path.glob(".config.json.*")) == []


def test_local_panel_validates_host_and_write_origin(cfg, db):
    http = _handler(cfg, db, local_port=8787)
    local = "127.0.0.1:8787"
    body = b'{"url":"https://fixture.invalid/demo"}'
    # A loopback connection can still carry an arbitrary DNS hostname or foreign Origin.
    assert request(http, "GET", "/api/config", host="untrusted.invalid:8787")[0] == 403
    for header in ("Origin: https://untrusted.invalid\r\n", "Sec-Fetch-Site: cross-site\r\n"):
        assert request(http, "POST", "/api/streams", body, host=local, extra_headers=header)[0] == 403
    assert db.streams(None) == []
    assert request(
        http, "POST", "/api/streams", body, host=local,
        extra_headers=f"Origin: http://{local}\r\n",
    )[0] == 200


@pytest.mark.parametrize(("headers", "length", "status"), [
    ("Content-Length: 3\r\n", 2, 400),
    ("Transfer-Encoding: chunked\r\n", 2, 400),
    ("", "-1", 400), ("", "1_0", 400), ("", 2, 400), ("", 65537, 413),
])
def test_panel_rejects_invalid_request_framing(cfg, db, headers, length, status):
    # RFC 9112 sections 6.2 and 6.3 define body framing and incomplete messages.
    actual, fields, _ = request(
        _handler(cfg, db), "POST", "/api/streams", b"{", extra_headers=headers, length=length,
    )
    assert actual == status
    assert fields["Connection"] == "close"
    assert db.streams(None) == []


def test_panel_media_serves_only_branding_assets_and_streams_clip(cfg, db, stream_id, tmp_path, monkeypatch):
    monkeypatch.setattr(assets, "ROOT", tmp_path)
    branding = tmp_path / "branding"
    branding.mkdir()
    monkeypatch.setattr(assets, "KINDS", {"bg": branding})
    private = tmp_path / "private.png"
    private.write_bytes(b"synthetic private file")
    exposure = quote("../private.png")
    http = _handler(cfg, db)
    assert request(http, "GET", "/media/asset?p=" + quote(str(private)))[0] == 404
    assert request(http, "GET", "/media/asset?p=branding/" + exposure)[0] == 404

    # Complete PNG fixture with a single pixel, including the PNG signature and IEND.
    encoded = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAFgAI/ScLbtAAAAABJRU5ErkJggg=="
    png = base64.b64decode(encoded)
    invalid = json.dumps({"kind": "bg", "name": "sample.png", "data": "!" + encoded}).encode()
    assert request(http, "POST", "/api/upload", invalid)[0] == 400
    plain = json.dumps({"kind": "bg", "name": "sample.png", "data": base64.b64encode(b"x" * 72).decode()}).encode()
    assert request(http, "POST", "/api/upload", plain)[0] == 400
    assert list(branding.iterdir()) == []
    valid = json.dumps({"kind": "bg", "name": "sample.png", "data": "data:image/png;base64," + encoded}).encode()
    assert request(http, "POST", "/api/upload", valid)[0] == 200
    status, headers, data = request(http, "GET", "/media/asset?p=branding/sample.png")
    assert (status, headers["Content-Type"], headers["X-Content-Type-Options"], data) == (200, "image/png", "nosniff", png)
    assert headers["Cache-Control"].startswith("private")

    cfg.out_dir.mkdir()
    clip = cfg.out_dir / "clip.mp4"
    content = b"x" * 65536 + b"tail"
    clip.write_bytes(content)
    clip_id = db.add_clip(stream_id, path=str(clip))
    monkeypatch.setattr(type(clip), "read_bytes", lambda self: pytest.fail("media should stream"))
    status, headers, data = request(http, "GET", f"/media/{clip_id}.mp4")
    assert (status, int(headers["Content-Length"]), data) == (200, 65540, content)
    assert request(http, "GET", f"/media/{clip_id}.unknown")[0] == 400
    assert request(http, "GET", "/media/9223372036854775808.mp4")[0] == 400


def test_panel_rejects_out_of_range_feedback_id(cfg, db):
    http = _handler(cfg, db)
    status, _, _ = request(http, "POST", "/api/clip/9223372036854775808/feedback", b'{"vote":1}')
    assert status == 400  # SQLite signed 64-bit integer boundary.


def test_mutations_reject_ambiguous_vote_and_purge_flag(cfg, db, stream_id, monkeypatch):
    clip = db.add_clip(stream_id)
    http = _handler(cfg, db)
    assert request(http, "POST", f"/api/clip/{clip}/feedback", b'{"vote":1.5}')[0] == 400
    assert db.clip(clip)["feedback"] is None
    assert request(http, "POST", f"/api/clip/{clip}/feedback", b'{"vote":1}')[0] == 200
    assert db.clip(clip)["feedback"] == 1
    monkeypatch.setattr("cortai.maintenance.purge", lambda *a, **kw: pytest.fail("invalid dry run"))
    assert request(http, "POST", "/api/purge", b'{"dry_run":null}')[0] == 400


def test_panel_edits_selected_config_and_keeps_overrides_out_of_file(cfg, db, tmp_path, monkeypatch):
    cfg.path = tmp_path / "custom.json"
    cfg.path.write_text('{"live":{"cycle_s":11}}', encoding="utf-8-sig")
    monkeypatch.setenv("CORTAI_LIVE__CYCLE_S", "17")
    # An env-only leaf must stay out of the editor's persisted payload.
    monkeypatch.setenv("CORTAI_LLM__ENV_ONLY", "fixture environment value")
    from pipeline import util

    monkeypatch.setattr(util, "ROOT", tmp_path / "unused")
    http = _handler(cfg, db)
    status, _, raw = request(http, "GET", "/api/config?editable=1")
    editable = json.loads(raw)
    assert status == 200 and editable["live"]["cycle_s"] == 11
    assert "env_only" not in editable["llm"]
    assert request(http, "POST", "/api/config", b'{"live":{"window_s":90}}')[0] == 200
    assert json.loads(cfg.path.read_text(encoding="utf-8")) == {"live": {"cycle_s": 11, "window_s": 90}}
    assert cfg["live"]["cycle_s"] == 17 and cfg["live"]["min_buffer_s"] == 75
    assert request(http, "POST", "/api/templates/name", b'{"render":{"fps":24}}')[0] == 200
    assert cfg["templates"]["name"]["render"]["fps"] == 24
    assert request(http, "DELETE", "/api/templates/name")[0] == 200
    assert "name" not in cfg["templates"] and cfg["live"]["cycle_s"] == 17


@pytest.mark.parametrize("body", [b'{"live":null}', b'{"render":{"fps":NaN}}', b'{"out_dir":7}', b'{"x":1e999}'])
def test_malformed_config_does_not_replace_file(cfg, db, tmp_path, body):
    cfg.path = tmp_path / "config.json"
    good = b'{"render":{"fps":30}}'
    cfg.path.write_bytes(good)
    assert request(_handler(cfg, db), "POST", "/api/config", body)[0] == 400
    assert cfg.path.read_bytes() == good


def test_password_change_revokes_sessions_and_rejects_non_ascii_signature(cfg):
    auth = Auth(cfg.work_dir / "auth.json")
    auth.set_password("synthetic old password")
    cookie = auth.issue()
    assert auth.validate(cookie)
    assert not auth.validate(cookie.partition(".")[0] + ".é")
    auth.set_password("synthetic new password")
    reopened = Auth(auth.path)
    assert not reopened.validate(cookie)
    assert reopened.validate(reopened.issue())
    auth.path.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="autenticacao"):
        Auth(auth.path)


def test_panel_rejects_oversized_render_before_starting_preview(cfg, db, monkeypatch):
    preview = Mock(return_value=b"synthetic preview")
    monkeypatch.setattr("cortai.template_preview.preview_png", preview)
    http = _handler(cfg, db)
    assert request(http, "POST", "/api/preview", b'{"render":{"width":999999,"height":999999}}')[0] == 400
    preview.assert_not_called()
    assert request(http, "POST", "/api/preview", b'{"render":{"width":640,"height":480}}')[0] == 200
    preview.assert_called_once()


def test_ipv6_panel_uses_ipv6_address_family_and_actual_bound_port(cfg, db, monkeypatch, capsys):
    import socket
    from cortai import server

    assert server._IPv6Server.address_family == socket.AF_INET6
    fake = Mock(server_address=("::1", 34567, 0, 0))
    ipv6 = Mock(return_value=fake)
    monkeypatch.setattr(server, "_IPv6Server", ipv6)
    monkeypatch.setattr(server, "_Server", Mock(side_effect=AssertionError("IPv4 server")))
    server.serve(cfg, db, port=0, host="::1", open_browser=False)
    assert ipv6.call_args.args[0] == ("::1", 0)
    assert "http://[::1]:34567/" in capsys.readouterr().err
    fake.server_close.assert_called_once()
