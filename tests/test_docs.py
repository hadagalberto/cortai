"""Run the repository commands and configurations shown in the README offline."""

import json
import re
import shlex
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
from google_auth_oauthlib.flow import InstalledAppFlow

from cortai import capture, facecam, publish, publish_youtube, supervisor, worker
from cortai.asr import ASR
from cortai.llm import router_from_config
from cortai.maintenance import purge
from cortai.ring import RingBuffer
from pipeline.config import Config
from pipeline.util import load_dotenv

ROOT = Path(__file__).resolve().parents[1]


def code_blocks(file, language):
    return re.findall(
        rf"^```{language}\n(.*?)^```$", file.read_text(encoding="utf-8"), re.MULTILINE | re.DOTALL
    )


CLI_EXAMPLES = [
    args[2:]
    for block in code_blocks(ROOT / "README.md", "powershell")
    for line in block.splitlines()
    if (args := shlex.split(line, comments=True))[:2] == ["python", "cortai.py"]
]


@pytest.mark.parametrize("args", CLI_EXAMPLES, ids=shlex.join)
def test_readme_cli_examples(args, cli, db, cfg, tmp_path, monkeypatch, capsys):
    main, config = cli
    video = tmp_path / "gravacao.mp4"
    video.write_bytes(b"synthetic video")
    monkeypatch.chdir(tmp_path)
    stream = db.add_stream("canal1", "https://fixture.invalid/canal1", "other")
    db.add_stream("canal2", "https://fixture.invalid/canal2", "other")
    command = args[0]

    if command == "doctor":
        # Use the shipped provider settings while keeping all file paths synthetic.
        settings = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
        settings.update(work_dir=str(cfg.work_dir), out_dir=str(cfg.out_dir))
        config.write_text(json.dumps(settings), encoding="utf-8")
        monkeypatch.setenv("OPENROUTER_API_KEY", "fixture-openrouter")
        monkeypatch.setitem(main.__globals__, "find_exe", lambda name: name)
        # FFmpeg prints the filter name as its own line in help output.
        # https://www.ffmpeg.org/doxygen/trunk/opt__common_8c_source.html
        probe = Mock(return_value="Filter ass\n Render ASS subtitles\n")
        monkeypatch.setitem(main.__globals__, "run_cmd", probe)
        monkeypatch.setattr(capture, "streamlink_cmd", lambda: None)
        monkeypatch.setattr(facecam, "ensure_model", lambda: None)
        monkeypatch.setattr("shutil.disk_usage", lambda _: SimpleNamespace(free=10**10))
    elif command == "run":
        worker_type = Mock()
        monkeypatch.setattr(supervisor, "StreamWorker", worker_type)
        monkeypatch.setattr(supervisor, "time", SimpleNamespace(
            time=lambda: 1_700_000_000, sleep=Mock(side_effect=KeyboardInterrupt),
        ))
    elif command == "serve":
        server = Mock()
        monkeypatch.setattr("cortai.server.serve", server)
        if "--host" in args:
            monkeypatch.setenv("PANEL_PASSWORD", "synthetic panel password")
    elif command == "passwd":
        monkeypatch.setattr("getpass.getpass", Mock(return_value="synthetic new password"))
    elif command == "facecam":
        detect = Mock(return_value={"x": 0, "y": 0, "w": 200, "h": 200, "confidence": 0.9})
        monkeypatch.setattr(facecam, "detect", detect)
        ring = RingBuffer(cfg.work_dir / "canal1" / "ring")
        for i in range(2):
            (ring.root / f"seg_{i:08d}.ts").write_bytes(b"synthetic segment")
        monkeypatch.setattr("cortai.ring.find_exe", lambda name: name)
        monkeypatch.setattr("cortai.ring.run", lambda cmd: Path(cmd[-1]).write_bytes(b"synthetic probe"))
    elif command == "youtube":
        cred = tmp_path / "client_secret.json"
        cred.write_text(json.dumps({"installed": {
            "client_id": "fixture" + ".apps.googleusercontent.com",
            "client_secret": "synthetic-client-secret",
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
        }}), encoding="utf-8")
        token_path = cfg.work_dir / "youtube_token.json"
        monkeypatch.setattr(publish_youtube, "CLIENT_SECRET_CANDIDATES", [cred])
        monkeypatch.setattr(publish_youtube, "TOKEN_PATH", token_path)
        local_server = Mock(return_value=Mock(to_json=lambda: '{"refresh_token":"synthetic-refresh"}'))
        monkeypatch.setattr(InstalledAppFlow, "run_local_server", local_server)
        factory = Mock(wraps=InstalledAppFlow.from_client_secrets_file)
        monkeypatch.setattr(InstalledAppFlow, "from_client_secrets_file", factory)
    elif command in {"clips", "publish", "queue"}:
        # The example publishes clip 15. An explicit SQLite id keeps the fixture small.
        db.conn().execute(
            "INSERT INTO clips(id, stream_id, created_at, path, title) VALUES(15, ?, 1, ?, 'Fixture cut')",
            (stream, str(video)),
        )
        upload = Mock(return_value={"id": "sample", "url": "https://youtu.be/sample"})
        monkeypatch.setattr(publish_youtube, "upload", upload)
        if command == "queue":
            publish.enqueue(db, cfg, 15)
    elif command == "selftest":
        monkeypatch.setitem(main.__globals__, "find_exe", lambda name: name)
        monkeypatch.setitem(main.__globals__, "run_cmd", lambda cmd: Path(cmd[-1]).write_bytes(b"source"))
        monkeypatch.setattr(capture, "find_exe", lambda name: name)
        monkeypatch.setenv("OPENROUTER_API_KEY", "fixture-openrouter")

        def capture_media(cmd, log_path):
            for i in range(10):
                Path(cmd[-1] % (i + 1)).write_bytes(b"synthetic segment")
            return Mock(wait=Mock(return_value=0))

        monkeypatch.setattr(capture, "capture_process", capture_media)
        monkeypatch.setattr("cortai.ring.find_exe", lambda name: name)
        monkeypatch.setattr("cortai.ring.run", lambda cmd: Path(cmd[-1]).write_bytes(b"synthetic window"))
        monkeypatch.setattr(worker, "probe_duration", lambda _: 40)
        monkeypatch.setattr(worker.audio_mod, "extract_wav", Mock())
        samples = np.zeros(40 * 16_000, dtype=np.int16)
        # A short pulse at 13 s is inside the eligible region (5..15 s for a 40 s window).
        samples[13 * 16_000:14 * 16_000] = np.tile([8000, -8000], 8000)
        monkeypatch.setattr(worker.audio_mod, "read_wav", lambda _: samples)
        monkeypatch.setattr(worker.classify_mod, "extract_frames", Mock(side_effect=AssertionError(
            "selftest must use the heuristic path even when a provider key is configured",
        )))
        monkeypatch.setattr(worker, "make_thumb", lambda _: None)

        def render(_video, _start, _end, clip, *_args, **_kwargs):
            clip.parent.mkdir(parents=True)
            clip.write_bytes(b"synthetic clip")

        monkeypatch.setattr(worker, "render_clip", render)

    assert main(["--config", str(config), *args]) == 0
    output = capsys.readouterr().out

    if command == "doctor":
        assert "[OK] ASR: openrouter" in output and "[OK] FFmpeg com libass" in output
        assert "[AVISO] streamlink" in output and "[FAIL]" not in output
        probe.assert_called_once_with(["ffmpeg", "-hide_banner", "-h", "filter=ass"], timeout=10)
    elif command == "add":
        # Twitch channel path and YouTube watch id become different slugs.
        platform = "youtube" if "youtube.com" in args[-1] else "twitch"
        slug = "yt-EXEMPLO1234" if platform == "youtube" else "canal1"
        row = next(row for row in db.streams() if row["slug"] == slug)
        assert (row["url"], row["platform"]) == (args[-1], platform)
    elif command == "list":
        assert "canal1" in output and "canal2" in output
    elif command == "run":
        selected = ["canal1"] if "--only" in args else ["canal1", "canal2"]
        assert [call.args[0]["slug"] for call in worker_type.call_args_list] == selected
        assert worker_type.return_value.join.call_count == len(selected)
    elif command == "serve":
        settings = server.call_args.kwargs
        assert not settings["open_browser"] and settings["port"] == 8787
        assert settings["host"] == ("0.0.0.0" if "--host" in args else "127.0.0.1")
        assert settings["auth"].enabled == ("--host" in args)
        assert settings["cookie_secure"] == ("--secure-cookie" in args)
    elif command == "passwd":
        from cortai.auth import Auth
        assert Auth(cfg.work_dir / "panel_auth.json").login("192.0.2.10", "synthetic new password")[0]
    elif command == "rm":
        assert [row["slug"] for row in db.streams()] == ["canal2"]
    elif command == "clips":
        assert "15" in output and "Fixture cut" in output
    elif command == "facecam":
        expected_file = video if "--file" in args else cfg.work_dir / "canal1" / "facecam_probe.mp4"
        assert detect.call_args.args[0] == expected_file
        assert "lado=200px" in output
    elif command == "youtube":
        if "auth" in args:
            # OAuth uses the loopback flow with the YouTube upload scope.
            # https://developers.google.com/youtube/v3/guides/auth/installed-apps
            factory.assert_called_once_with(str(cred), ["https://www.googleapis.com/auth/youtube.upload"])
            assert local_server.call_args.kwargs["port"] == 0
            assert json.loads(token_path.read_text()) == {"refresh_token": "synthetic-refresh"}
        else:
            assert json.loads(output)["can_authorize"] is True
            assert json.loads(output)["authorized"] is False
            factory.assert_not_called()
    elif command == "publish":
        assert upload.call_args.kwargs["privacy"] == "unlisted"
        assert "publicado: https://youtu.be/sample" in output
    elif command == "queue":
        if "--drain" in args:
            assert json.loads(output) == [{"clip": 15, "ok": True, "url": "https://youtu.be/sample"}]
        else:
            assert "clipe 15 queued" in output
            upload.assert_not_called()
    elif command == "purge":
        report = json.JSONDecoder().raw_decode(output)[0]
        assert report["dry_run"] == ("--dry-run" in args)
        assert report["clips_removed"] == 0
    elif command == "selftest":
        clip, = (cfg.work_dir / "_selftest/out").rglob("*.mp4")
        assert clip.read_bytes() == b"synthetic clip"
        assert json.loads(clip.with_suffix(".json").read_text(encoding="utf-8"))["meta"]["layout"] == "game"
        assert "selftest passou" in output
    else:
        pytest.fail(f"Missing behavioral check for README example {args!r}")


def test_readme_environment_example_uses_file_values_and_typed_overrides(tmp_path, monkeypatch):
    snippet, = code_blocks(ROOT / "README.md", "dotenv")
    env_file = tmp_path / ".env"
    env_file.write_text(snippet, encoding="utf-8")
    monkeypatch.setenv("CORTAI_RENDER__KARAOKE_SIZE", "100")
    # Track every variable set by load_dotenv so it cannot leak into another test.
    for line in snippet.splitlines():
        key = line.partition("=")[0]
        if key != "CORTAI_RENDER__KARAOKE_SIZE":
            monkeypatch.setenv(key, "")
            monkeypatch.delenv(key)

    load_dotenv(env_file)
    options = Config.from_file_data({"render": {"mode": "pad_blur", "karaoke_size": 96}})
    assert options["render"]["mode"] == "crop"
    assert options["render"]["karaoke_size"] == 100  # Exported shell variable wins over .env and JSON.
    assert options["moments"]["peak_z"] == 1.7
    assert options["publish"]["auto"] is True
    assert options["publish"]["auto_min_score"] == 8
    assert options["asr"]["keyterms"] == ["GTA", "Trevor", "Franklin"]


@pytest.mark.parametrize("snippet", code_blocks(ROOT / "README.md", "json"), ids=[
    "asr", "llm", "auto-publish", "schedule", "maintenance",
])
def test_readme_json_examples_use_runtime_settings(snippet, tmp_path, db, monkeypatch):
    path = tmp_path / "settings.json"
    path.write_text(snippet, encoding="utf-8")
    data = json.loads(snippet)
    cfg = Config.load(path)
    monkeypatch.setenv("OPENROUTER_API_KEY", "fixture-openrouter")
    if "asr" in data:
        assert ASR(cfg["asr"]).chain == ["openrouter"]
    elif "llm" in data:
        provider, = router_from_config(cfg["llm"]).providers
        assert (provider.name, provider.kind, provider.model) == ("gemini", "openai", "google/gemini-2.5-flash")
        assert provider.base_url == "https://openrouter.ai/api/v1"
    elif "maintenance" in data:
        report = purge(cfg, db, dry_run=True)
        assert report["clip_retention_days"] == 30 and report["db_retention_days"] == 90
        assert cfg["maintenance"]["keep_unpublished_days"] == 0
        assert cfg["maintenance"]["run_every_hours"] == 6
    elif "auto" in data["publish"]:
        assert publish.should_auto_publish(cfg.data, 7.49) == (False, 7.5)
        assert publish.should_auto_publish(cfg.data, 7.5) == (True, 7.5)
        assert cfg["publish"]["privacy"] == "unlisted" and cfg["publish"]["category_id"] == "20"
    else:
        # At 19:30 local, the next listed hour is 20:00 on the same day.
        assert publish.next_slot(cfg.data, datetime(2026, 1, 20, 19, 30).timestamp()) == datetime(
            2026, 1, 20, 20
        ).timestamp()
        assert publish.min_gap(cfg.data) == 90 * 60
        assert (cfg["publish"]["max_attempts"], cfg["publish"]["retry_minutes"],
                cfg["publish"]["max_per_day"]) == (5, 5, 6)


def test_contributing_commands_match_ci():
    blocks = code_blocks(ROOT / "CONTRIBUTING.md", "bash")
    documented = [line for block in blocks for line in block.splitlines() if line]
    workflow = (ROOT / ".github/workflows/test.yml").read_text(encoding="utf-8")
    # These commands are executed by the workflow itself. Running pytest here would recurse.
    assert documented == re.findall(r"^\s+run: (.+)$", workflow, re.MULTILINE)
