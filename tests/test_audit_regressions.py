import os
from fnmatch import fnmatchcase
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest
from packaging.requirements import Requirement
from packaging.version import Version

from cortai import chatlive, facecam, preview, template_preview, twitch_irc
from cortai.dashboard import snapshot
from cortai.streams import detect_platform
from pipeline import ingest


@pytest.mark.parametrize(("name", "vulnerable", "fixed"), [
    ("requests", "2.31", "2.33.0"),  # https://github.com/psf/requests/security/advisories/GHSA-gc5v-m9x4-r6x2
    ("streamlink", "6.0", "8.4.0"),  # https://github.com/streamlink/streamlink/security/advisories/GHSA-hgqw-6m45-hw5f
    ("yt-dlp", "2026.1.31", "2026.7.4"),  # https://github.com/yt-dlp/yt-dlp/security/advisories/GHSA-6v4j-43gg-vj32
])
def test_requirements_exclude_versions_with_known_advisories(name, vulnerable, fixed):
    lines = (Path(__file__).resolve().parents[1] / "requirements.txt").read_text().splitlines()
    requirements = [Requirement(line) for line in lines if line and not line.startswith("#")]
    dependencies = {requirement.name: requirement for requirement in requirements}
    # The vendor's first fixed release must be allowed, and earlier releases excluded.
    requirement = dependencies[name]
    assert Version(fixed) in requirement.specifier
    assert all(Version(spec.version) >= Version(fixed) for spec in requirement.specifier
               if spec.operator in ("==", ">=", "~=", ">"))
    assert Version(vulnerable) not in requirement.specifier


def test_docker_context_excludes_local_credentials_and_backups():
    rules = (Path(__file__).resolve().parents[1] / ".dockerignore").read_text().splitlines()

    def excluded(name):
        # Docker applies the last matching path or exception rule.
        # https://docs.docker.com/build/concepts/context/#negating-matches
        matches = [rule for rule in rules if fnmatchcase(name, rule.removeprefix("!"))]
        return bool(matches and not matches[-1].startswith("!"))

    assert all(excluded(file) for file in (".env", ".env.local", "client_secret.json",
                                            "token.json", "config.json.bak"))
    assert not excluded(".env.example")


def test_platform_and_irc_channel_depend_on_authority_and_full_path():
    assert detect_platform("https://fixture.invalid/twitch.tv/demo") == "other"
    assert twitch_irc.channel_from_url("https://fixture.invalid/twitch.tv/demo") is None
    assert twitch_irc.channel_from_url("https://www.twitch.tv/videos/12345") is None
    assert twitch_irc.channel_from_url("https://www.twitch.tv/Demo_One?fixture=1") == "demo_one"


def test_live_chat_backs_off_and_closes_client_when_stream_ends(monkeypatch):
    stop = Event()
    downloader = Mock()
    downloader.get_chat.return_value = iter([{"message": "synthetic"}])
    monkeypatch.setattr("chat_downloader.ChatDownloader", Mock(return_value=downloader))

    def back_off(delay):
        assert delay == 5
        stop.set()

    monkeypatch.setattr(stop, "wait", back_off)

    def stop_if_recreated(*args, **kwargs):
        # Bound the test even if the EOF loop forgets to wait.
        if downloader.get_chat.call_count > 1:
            stop.set()
        return iter([{"message": "synthetic"}])

    downloader.get_chat.side_effect = stop_if_recreated
    client = chatlive.LiveChat("https://fixture.invalid/demo", stop)
    client.run()
    assert not client.alive and client.total == 1
    downloader.close.assert_called_once()


def test_twitch_irc_closes_socket_when_cancelled(monkeypatch):
    stop = Event()
    irc = twitch_irc.TwitchIRC("demo", stop)
    socket = Mock()

    def receive(_):
        stop.set()
        return b":user PRIVMSG #demo :synthetic message\r\n"

    def connect():
        irc._sock = socket
        irc.connected = True

    socket.recv.side_effect = receive
    monkeypatch.setattr(irc, "_connect", connect)
    irc.run()
    assert irc.total == 1
    assert not irc.connected
    socket.close.assert_called_once()


def test_facecam_uses_local_detector_when_default_jev_provider_has_no_key(cfg, monkeypatch):
    monkeypatch.setattr(facecam.jev, "ready", lambda: False)
    expected = {
        "x": 50, "y": 50, "w": 200, "h": 200,
        "face_px": 60, "frames_hit": 4, "frames_total": 10,
    }
    detect = Mock(return_value=expected)
    monkeypatch.setattr(facecam, "detect", detect)
    assert facecam.FacecamCache(cfg.work_dir, cfg["facecam"]).get(cfg.work_dir / "test.mp4") == expected
    detect.assert_called_once()


def test_preview_cache_tracks_variables_and_source_changes(cfg, monkeypatch):
    cfg.work_dir.mkdir()
    source = cfg.work_dir / "sample.mp4"
    source.write_bytes(b"first")
    monkeypatch.setattr(template_preview, "_sample_source", lambda cfg: (source, None))
    monkeypatch.setattr(template_preview, "_cache", None)

    def render(video, _, out, *args, variables, **kwargs):
        out.write_bytes(video.read_bytes() + b" " + variables["streamer"].encode())

    renderer = Mock(side_effect=render)
    monkeypatch.setattr(template_preview, "render_still", renderer)
    assert template_preview.preview_png(cfg, "default", variables={"streamer": "one"}) == b"first one"
    assert template_preview.preview_png(cfg, "default", variables={"streamer": "two"}) == b"first two"
    source.write_bytes(b"second")
    os.utime(source, (100, 100))
    assert template_preview.preview_png(cfg, "default", variables={"streamer": "two"}) == b"second two"
    assert template_preview.preview_png(cfg, "default", variables={"streamer": "two"}) == b"second two"
    assert renderer.call_count == 3
    assert list(cfg.work_dir.iterdir()) == [source]


def test_live_preview_keeps_previous_segment_on_media_failure(cfg, monkeypatch, clock):
    from cortai.ring import RingBuffer

    ring = RingBuffer(cfg.work_dir / "demo" / "ring")
    out = ring.root.parent / "preview.mp4"
    monkeypatch.setattr(preview, "time", clock)
    monkeypatch.setattr(preview, "find_exe", lambda name: name)
    remux = Mock(side_effect=RuntimeError("synthetic FFmpeg error"))
    monkeypatch.setattr(preview, "run", remux)
    assert preview.ensure(cfg, "demo") is None
    remux.assert_not_called()

    for i in range(4):
        (ring.root / f"seg_{i:08d}.ts").write_bytes(b"synthetic segment")
    out.write_bytes(b"previous video")
    os.utime(out, (clock.now - 10, clock.now - 10))
    assert preview.ensure(cfg, "demo") == out
    assert out.read_bytes() == b"previous video"
    remux.assert_called_once()

    def render(command):
        assert command[command.index("-protocol_whitelist") + 1] == "file"
        inputs = Path(command[command.index("-i") + 1]).read_text().splitlines()
        # Remux the newest three ordered segment paths and keep the output separate until it is ready.
        assert [Path(entry.removeprefix("file '").removesuffix("'")).name for entry in inputs] == [
            "seg_00000001.ts", "seg_00000002.ts", "seg_00000003.ts",
        ]
        assert Path(command[-1]) != out
        Path(command[-1]).write_bytes(b"new video")

    remux.side_effect = render
    assert preview.ensure(cfg, "demo") == out
    assert out.read_bytes() == b"new video"
    assert not (out.parent / "preview.tmp.mp4").exists()


def test_dashboard_handles_nonobject_metadata_and_unsafe_published_link(cfg, db, stream_id, monkeypatch):
    monkeypatch.setattr("cortai.dashboard.yt.status", lambda: {})
    db.add_clip(stream_id, meta=[], published={"state": "done", "url": "javascript:fixture"})
    db.add_clip(stream_id, published=[])
    rows = snapshot(cfg, db)["clips"]
    assert all(row["layout"] == "game" for row in rows)
    assert any(row["published"] == {"state": "done"} for row in rows)
    assert any(row["published"] is None for row in rows)


def test_ingest_reuses_media_only_for_matching_url(tmp_path, monkeypatch):
    from contextlib import nullcontext

    work = tmp_path / "download"
    previous = "https://fixture.invalid/first"
    current = "https://fixture.invalid/second"

    def downloader(options):
        output = Path(options["outtmpl"].replace("%(ext)s", "webm"))

        def extract(url, download):
            assert download is True
            output.write_bytes(url.encode())
            return {"id": url.rsplit("/", 1)[-1], "duration": 12}

        return nullcontext(Mock(extract_info=extract))

    provider = Mock(side_effect=downloader)
    monkeypatch.setattr("yt_dlp.YoutubeDL", provider)
    first = ingest.ingest(previous, None, work)
    assert first["video_id"] == "first"
    assert ingest.ingest(previous, None, work) == first
    second = ingest.ingest(current, None, work)
    assert second["video_id"] == "second"
    assert Path(second["source"]).read_bytes() == current.encode()
    assert provider.call_count == 2
