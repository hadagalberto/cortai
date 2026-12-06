import json
import runpy
import argparse
import errno
import subprocess
from contextlib import ExitStack, closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from cortai import capture, publish, publish_youtube, worker
from cortai.db import DB
from cortai.ring import RingBuffer
from pipeline import util


def test_public_panel_requires_configured_password(cfg, monkeypatch, capsys):
    source = Path(__file__).resolve().parents[1] / "cortai.py"
    serve = Mock()
    monkeypatch.setattr("cortai.server.serve", serve)
    cmd_serve = runpy.run_path(str(source))["cmd_serve"]
    args = argparse.Namespace(host="0.0.0.0", no_browser=True, secure_cookie=False, port=8787)
    assert cmd_serve(cfg, args) == 1
    assert "PANEL_PASSWORD" in capsys.readouterr().out
    assert not (cfg.work_dir / "panel_auth.json").exists()
    serve.assert_not_called()


def test_loopback_panel_uses_password_when_configured(cli, monkeypatch):
    main, path = cli
    serve = Mock()
    monkeypatch.setattr("cortai.server.serve", serve)
    args = ["--config", str(path), "serve", "--no-browser"]

    assert main(args) == 0
    assert serve.call_args.kwargs["host"] == "127.0.0.1"
    assert not serve.call_args.kwargs["auth"].enabled

    password = "synthetic loopback password"
    monkeypatch.setenv("PANEL_PASSWORD", password)
    assert main(args) == 0
    monkeypatch.delenv("PANEL_PASSWORD")

    assert main(args) == 0
    auth = serve.call_args.kwargs["auth"]
    assert auth.enabled and auth.login("127.0.0.1", password)[0]


def test_cli_publish_reports_pending_or_failed_without_success(cfg, capsys, monkeypatch):
    source = Path(__file__).resolve().parents[1] / "cortai.py"
    cmd_publish = runpy.run_path(str(source))["cmd_publish"]
    monkeypatch.setitem(cmd_publish.__globals__, "db_for", Mock())
    args = argparse.Namespace(clip=1, privacy=None)
    publish = Mock(side_effect=[
        {"state": "queued", "error": "synthetic quota delay"},
        {"state": "done", "url": "https://example.invalid/video"},
    ])
    monkeypatch.setattr("cortai.publish.publish_clip", publish)
    assert cmd_publish(cfg, args) == 1
    assert capsys.readouterr().out.strip() == "synthetic quota delay"
    assert cmd_publish(cfg, args) == 0
    assert "https://example.invalid/video" in capsys.readouterr().out


def test_cli_add_and_stop_use_the_configured_database(
    cfg, tmp_path, monkeypatch, capsys
):
    config = tmp_path / "cli-config.json"
    config.write_text(json.dumps({"work_dir": str(cfg.work_dir)}), encoding="utf-8")
    monkeypatch.setattr(util, "load_dotenv", lambda: None)

    with ExitStack() as opened:

        def open_db(path):
            db = DB(path)
            opened.enter_context(closing(db.conn()))
            return db

        monkeypatch.setattr("cortai.db.DB", open_db)
        source = Path(__file__).resolve().parents[1] / "cortai.py"
        main = runpy.run_path(str(source))["main"]
        args = ["--config", str(config)]
        url = "https://live.example.invalid/Demo/"

        assert main([*args, "add", "--url", url, "--title", "Demo live"]) == 0
        assert "live cadastrada: demo" in capsys.readouterr().out
        assert main([*args, "rm", "demo"]) == 0
        assert "demo parada" in capsys.readouterr().out

        # The CLI derives the slug from the last URL component and stops the same stored row.
        state = open_db(cfg.work_dir / "cortai.db")
        (row,) = state.streams(None)
        assert (row["slug"], row["url"], row["title"], row["status"]) == (
            "demo",
            url,
            "Demo live",
            "stopped",
        )


@pytest.mark.parametrize(("contents", "message"), [
    (None, "arquivo nao encontrado"),
    ('{"live":', "Expecting value"),
    ('["live"]', "objeto JSON"),
    ('{"work_dir": 123}', "work_dir"),
])
def test_cli_reports_bad_configuration(cli, contents, message, capsys):
    main, path = cli
    path.unlink()
    if contents is not None:
        path.write_text(contents, encoding="utf-8")

    assert main(["--config", str(path), "list"]) == 1
    captured = capsys.readouterr()
    assert str(path) in captured.err and message in captured.err
    assert "Traceback" not in captured.err
    if contents is not None:
        assert path.read_text(encoding="utf-8") == contents


def test_cli_reports_invalid_environment_override_without_echoing_value(cli, capsys, monkeypatch):
    main, path = cli
    monkeypatch.setenv("CORTAI_RENDER__FPS", "private invalid input")
    assert main(["--config", str(path), "list"]) == 1
    error = capsys.readouterr().err
    assert "CORTAI_RENDER__FPS" in error and "valor numerico invalido" in error
    assert "private invalid input" not in error
    monkeypatch.setenv("CORTAI_RENDER__FPS", "24")
    assert main(["--config", str(path), "list"]) == 0


def test_cli_add_uses_url_authority_and_clean_path(cli, db, capsys):
    main, path = cli
    args = ["--config", str(path), "add", "--url"]
    assert main([*args, "ftp://fixture.invalid/demo"]) == 1
    assert "http://" in capsys.readouterr().out
    assert db.streams(None) == []
    assert main([*args, "  https://fixture.invalid/twitch.tv/Demo?x=1  "]) == 0
    # A URL path cannot select the platform, and a query is separate from the path (RFC 3986 §3).
    (row,) = db.streams()
    assert (row["slug"], row["platform"]) == ("demo", "other")


def test_cli_stop_reports_unknown_slug(cli, db, stream_id, capsys):
    main, path = cli
    assert main(["--config", str(path), "rm", "missing"]) == 1
    assert "nao cadastrada" in capsys.readouterr().err
    assert [row["slug"] for row in db.streams()] == ["demo"]


@pytest.mark.parametrize("command", [("serve", "--no-browser"), ("youtube", "auth")])
def test_cli_rejects_out_of_range_port(cli, command, capsys):
    main, path = cli
    with pytest.raises(SystemExit) as exit:
        main(["--config", str(path), *command, "--port", "65536"])
    # TCP port numbers are 16 bit (RFC 9293 §3.1). Zero is reserved here for automatic selection.
    assert exit.value.code == 2
    error = capsys.readouterr().err
    assert "usage: cortai.py" in error
    assert "porta precisa estar entre 0 e 65535" in error


def test_cli_reports_panel_bind_error_and_accepts_another_port(cli, capsys, monkeypatch):
    main, path = cli
    serve = Mock(side_effect=[OSError(errno.EADDRINUSE, "address in use"), None])
    monkeypatch.setattr("cortai.server.serve", serve)
    args = ["--config", str(path), "serve", "--no-browser"]
    assert main(args) == 1
    error = capsys.readouterr().err
    assert "127.0.0.1:8787" in error and "outra --port" in error
    assert main([*args, "--port", "0"]) == 0
    assert serve.call_args.kwargs["port"] == 0
    assert serve.call_args.kwargs["open_browser"] is False


def test_cli_reports_password_prompt_eof(cli, cfg, monkeypatch, capsys):
    main, path = cli
    monkeypatch.setattr("getpass.getpass", Mock(side_effect=EOFError))
    assert main(["--config", str(path), "passwd"]) == 1
    assert "terminal interativo" in capsys.readouterr().err
    assert not (cfg.work_dir / "panel_auth.json").exists()


def test_cli_cancelled_password_confirmation_preserves_existing_password(cli, cfg, monkeypatch, capsys):
    from cortai.auth import Auth

    main, path = cli
    auth = Auth(cfg.work_dir / "panel_auth.json")
    auth.set_password("synthetic old password")
    original = auth.path.read_bytes()
    new_password = "synthetic new password"
    prompt = Mock(side_effect=[new_password, KeyboardInterrupt, new_password, new_password])
    monkeypatch.setattr("getpass.getpass", prompt)

    args = ["--config", str(path), "passwd"]
    # The shell convention for SIGINT is 128 + signal number (2).
    try:
        result = main(args)
    except KeyboardInterrupt:
        pytest.fail("passwd let the interruption escape the CLI")
    assert result == 130
    error = capsys.readouterr().err
    assert "passwd: operacao cancelada" in error and "Traceback" not in error
    assert auth.path.read_bytes() == original

    assert main(args) == 0
    assert Auth(auth.path).login("192.0.2.10", new_password)[0]


def test_cli_reports_video_input_and_generation_failures(cli, tmp_path, monkeypatch, capsys):
    main, path = cli
    base = ["--config", str(path)]
    assert main([*base, "facecam", "--file", str(tmp_path)]) == 1
    assert "arquivo de video nao encontrado" in capsys.readouterr().out

    video = tmp_path / "broken.mp4"
    video.write_bytes(b"not an MP4")
    monkeypatch.setattr("cortai.facecam.detect", Mock(side_effect=RuntimeError("invalid data")))
    assert main([*base, "facecam", "--file", str(video)]) == 1
    assert "nao foi possivel analisar o video" in capsys.readouterr().err

    monkeypatch.setitem(main.__globals__, "find_exe", lambda name: name)
    for error, message in [
        (RuntimeError("encoder unavailable"), "gerar o video sintetico"),
        (subprocess.TimeoutExpired("ffmpeg", 300), "timed out"),
    ]:
        monkeypatch.setitem(main.__globals__, "run_cmd", Mock(side_effect=error))
        assert main([*base, "selftest"]) == 1
        assert message in capsys.readouterr().err


def test_cli_reports_corrupt_facecam_buffer(cli, cfg, monkeypatch, capsys):
    main, path = cli
    ring = RingBuffer(cfg.work_dir / "demo" / "ring")
    for i in range(2):
        (ring.root / f"seg_{i:08d}.ts").write_bytes(b"invalid MPEG-TS")
    monkeypatch.setattr("cortai.ring.find_exe", lambda name: name)
    monkeypatch.setattr("cortai.ring.run", Mock(side_effect=RuntimeError("invalid data")))
    assert main(["--config", str(path), "facecam", "demo"]) == 1
    assert "nao foi possivel ler o buffer de demo: invalid data" in capsys.readouterr().err
    assert not (ring.root.parent / "facecam.json").exists()


def test_selftest_reports_media_processing_failure(cli, monkeypatch, capsys):
    main, path = cli
    monkeypatch.setitem(main.__globals__, "find_exe", lambda name: name)
    monkeypatch.setitem(main.__globals__, "run_cmd", lambda cmd: Path(cmd[-1]).write_bytes(b"source"))
    monkeypatch.setattr(capture, "find_exe", lambda name: name)

    def fake_capture(cmd, _):
        for i in range(4):
            Path(cmd[-1] % (i + 1)).write_bytes(b"synthetic segment")
        return Mock(wait=Mock(return_value=0))

    monkeypatch.setattr(capture, "capture_process", fake_capture)
    monkeypatch.setattr(worker, "process_cycle", Mock(side_effect=RuntimeError("decoder error")))
    assert main(["--config", str(path), "selftest"]) == 1
    assert "nao conseguiu processar o video sintetico: decoder error" in capsys.readouterr().err


def test_selftest_stops_capture_when_interrupted(cli, monkeypatch, capsys):
    main, path = cli
    monkeypatch.setitem(main.__globals__, "find_exe", lambda name: name)
    monkeypatch.setitem(main.__globals__, "run_cmd", lambda cmd: Path(cmd[-1]).write_bytes(b"source"))
    monkeypatch.setattr(capture, "find_exe", lambda name: name)
    process = Mock()
    process.poll.return_value = None
    process.wait.side_effect = [KeyboardInterrupt, 0]
    monkeypatch.setattr(capture, "capture_process", Mock(return_value=process))
    process_cycle = Mock()
    monkeypatch.setattr(worker, "process_cycle", process_cycle)

    # SIGINT exits with 128 + 2 and terminates the in-flight child before proceeding.
    try:
        result = main(["--config", str(path), "selftest"])
    except KeyboardInterrupt:
        pytest.fail("selftest let the interruption escape the CLI")
    assert result == 130
    error = capsys.readouterr().err
    assert "selftest: operacao cancelada" in error and "Traceback" not in error
    process.terminate.assert_called_once_with()
    process.kill.assert_not_called()
    process_cycle.assert_not_called()


def test_cli_distinguishes_missing_and_invalid_oauth_file(cli, tmp_path, monkeypatch, capsys):
    main, path = cli
    secret = tmp_path / "client_secret.json"
    monkeypatch.setattr(publish_youtube, "CLIENT_SECRET_CANDIDATES", [secret])
    authorize = Mock(side_effect=AssertionError("invalid OAuth files cannot open a browser"))
    monkeypatch.setattr("google_auth_oauthlib.flow.InstalledAppFlow.from_client_secrets_file", authorize)
    args = ["--config", str(path), "youtube", "auth"]
    assert main(args) == 1
    assert "client_secret.json nao encontrado" in capsys.readouterr().out
    secret.write_text('{"installed": {"client_id": "fixture-without-endpoints"}}', encoding="utf-8")
    assert main(args) == 1
    assert "credencial OAuth invalida" in capsys.readouterr().out
    authorize.assert_not_called()


@pytest.mark.parametrize("failure", [None, "provider", "missing media"])
def test_cli_queue_drain_exit_code_reflects_attempt_results(
    cli, cfg, db, stream_id, tmp_path, monkeypatch, capsys, failure
):
    main, path = cli
    video = tmp_path / "demo.mp4"
    video.write_bytes(b"synthetic media")
    clip = db.add_clip(stream_id, path=str(video))
    publish.enqueue(db, cfg.data, clip)
    url = "https://youtu.be/synthetic123"
    upload = Mock(return_value={"id": "synthetic123", "url": url})
    if failure == "provider":
        upload.side_effect = publish_youtube.YouTubeError("synthetic provider failure")
    elif failure == "missing media":
        video.unlink()
    monkeypatch.setattr(publish_youtube, "upload", upload)

    result = main(["--config", str(path), "queue", "--drain"])
    expected = {
        None: {"clip": clip, "ok": True, "url": url},
        "provider": {"clip": clip, "ok": False, "error": "synthetic provider failure"},
        "missing media": {"clip": clip, "ok": False, "error": "arquivo sumiu"},
    }
    assert result == int(failure is not None)
    assert json.loads(capsys.readouterr().out) == [expected[failure]]
    assert upload.call_count == int(failure != "missing media")


def test_doctor_fails_when_ffmpeg_does_not_support_ass(cli, cfg, monkeypatch, capsys):
    main, path = cli
    options = cfg.data
    options["llm"]["providers"] = [{
        "name": "fixture", "model": "synthetic model", "key_env": "OPENROUTER_API_KEY",
    }]
    options["asr"]["chain"] = ["openrouter"]
    path.write_text(json.dumps(options), encoding="utf-8")
    monkeypatch.setenv("OPENROUTER_API_KEY", "fixture-openrouter")
    monkeypatch.setitem(main.__globals__, "find_exe", lambda name: name)
    # FFmpeg emits an error with no help on stdout for an unknown filter.
    # https://www.ffmpeg.org/doxygen/trunk/opt__common_8c_source.html
    monkeypatch.setitem(main.__globals__, "run_cmd", Mock(return_value=""))
    monkeypatch.setattr("cortai.facecam.ensure_model", lambda: None)
    monkeypatch.setattr("cortai.capture.streamlink_cmd", lambda: ["streamlink"])
    monkeypatch.setattr("shutil.disk_usage", lambda _: SimpleNamespace(free=10**10))
    assert main(["--config", str(path), "doctor"]) == 1
    output = capsys.readouterr().out
    assert "[OK] ASR: openrouter" in output
    assert "[FAIL] FFmpeg com libass" in output
