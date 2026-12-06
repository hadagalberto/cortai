import subprocess
import sys
from io import BytesIO
from unittest.mock import Mock

import pytest

from cortai import capture, classify
from cortai.ring import RingBuffer
from pipeline.util import run, write_concat_list


def test_media_command_retains_a_bounded_stdout_and_stderr_tail(capsys):
    # More than a pipe buffer on each stream. Both must drain, and the tail keeps diagnostics.
    output = run(
        [
            sys.executable,
            "-I",
            "-S",
            "-B",
            "-c",
            (
                "import sys; sys.stdout.write('o' * 262144 + 'out-end'); "
                "sys.stderr.write('e' * 262144 + 'err-end\\n')"
            ),
        ],
        quiet=False,
    )
    errors = capsys.readouterr().err
    assert output.endswith("out-end") and len(output) <= 65_536
    assert errors.rstrip().endswith("err-end") and len(errors) <= 65_537


def test_media_command_terminates_a_hung_subprocess():
    with pytest.raises(subprocess.TimeoutExpired):
        run(
            [sys.executable, "-I", "-S", "-B", "-c", "import time; time.sleep(2)"],
            timeout=0.2,
        )


def test_classifier_cannot_reuse_stale_frame_when_extraction_fails(
    tmp_path, monkeypatch
):
    (tmp_path / "f0.jpg").write_bytes(b"old frame from a different window")
    monkeypatch.setattr(classify, "find_exe", lambda name: "fixture-ffmpeg")
    # A failed extraction must contribute no inputs, even with a cache file from an earlier call.
    monkeypatch.setattr(
        classify, "run", Mock(side_effect=RuntimeError("invalid source"))
    )
    assert classify.extract_frames(tmp_path / "bad.mp4", 0, 1, tmp_path, count=1) == []


def test_stop_capture_escalates_after_bounded_grace_period():
    process = Mock()
    process.poll.return_value = None
    process.wait.side_effect = [subprocess.TimeoutExpired("ffmpeg", 5), -9]
    capture.stop_capture(process)
    process.terminate.assert_called_once_with()
    process.kill.assert_called_once_with()
    assert [args.kwargs["timeout"] for args in process.wait.call_args_list] == [5, 5]


def test_capture_log_discards_old_output_before_appending_new_warnings(tmp_path):
    path = tmp_path / "capture.log"
    path.write_bytes(b"o" * (256 * 1024))
    messages = tmp_path / "warning.txt"
    messages.write_bytes(b"a recent warning\n")
    # An already full log gives way to the new warning without growing on disk.
    capture._write_capture_log(messages.open("rb"), path)
    assert path.read_bytes() == b"a recent warning\n"


def test_capture_restricts_network_schemes_and_ffmpeg_nested_protocols(tmp_path, monkeypatch):
    ring = RingBuffer(tmp_path / "ring")
    monkeypatch.setattr(capture, "find_exe", lambda name: "fixture-ffmpeg")
    monkeypatch.setattr(capture, "streamlink_cmd", lambda: ["fixture-streamlink"])
    resolve = Mock(return_value=subprocess.CompletedProcess([], 0, "file:///synthetic.ts\n", ""))
    monkeypatch.setattr(capture, "run_bounded", resolve)
    valid = "https://live.example.invalid/master.m3u8"
    with pytest.raises(ValueError, match="url invalida"):
        capture.resolve_stream_url(valid)
    # Option arguments after -- are operands. FFmpeg permits only network/media protocols here.
    assert resolve.call_args.args[0][-3:] == ["--", valid, "best"]
    cmd = capture.build_capture_cmd(ring, url=valid)
    assert cmd[cmd.index("-i") + 1] == valid
    assert set(cmd[cmd.index("-protocol_whitelist") + 1].split(",")) == {
        "http", "https", "httpproxy", "tcp", "tls", "crypto",
    }
    with pytest.raises(ValueError, match="cabecalho"):
        capture.build_capture_cmd(ring, url=valid, headers={"X-Test": "two\r\nlines"})


def test_capture_falls_back_to_yt_dlp_after_streamlink_times_out(monkeypatch):
    from contextlib import nullcontext

    monkeypatch.setattr(capture, "streamlink_cmd", lambda: ["fixture-streamlink"])
    monkeypatch.setattr(capture, "run_bounded", Mock(side_effect=subprocess.TimeoutExpired([], 90)))
    stream = "https://live.example.invalid/feed.m3u8"
    extract = Mock(return_value={"_type": "playlist", "entries": [None, {"url": stream}]})
    monkeypatch.setattr("yt_dlp.YoutubeDL", Mock(return_value=nullcontext(Mock(extract_info=extract))))
    url = "https://live.example.invalid/demo"
    assert capture.resolve_stream_url(url) == stream
    extract.assert_called_once_with(url, download=False)


def test_concat_list_handles_an_apostrophe_in_the_media_directory(tmp_path):
    directory = tmp_path / "Director's media"
    directory.mkdir()
    segment = directory / "seg_00000001.ts"
    segment.write_bytes(b"synthetic segment")
    listing = tmp_path / "segments.txt"
    write_concat_list(listing, [segment])
    # FFmpeg documents closing the quote, escaping the apostrophe, and reopening it.
    # https://ffmpeg.org/ffmpeg-utils.html#Quoting-and-escaping
    assert listing.read_text(encoding="utf-8") == (
        f"file '{tmp_path.resolve().as_posix()}/Director'\\''s media/seg_00000001.ts'\n"
    )


def test_capture_log_redacts_urls_and_discards_oversized_lines(tmp_path):
    token = "fixture-signed-" + "0" * 24
    url = "https://example.invalid/test?token=" + token
    raw = (
        f"Opening '{url}'\n".encode()
        + b"x" * (16 * 1024) + token.encode() + b"\n"
        + b"next warning\n"
    )
    log_file = tmp_path / "capture.log"
    capture._write_capture_log(BytesIO(raw), log_file)
    assert log_file.read_bytes() == b"Opening '[url]'\n[capture line omitted]\nnext warning\n"


def test_media_command_uses_no_window_flag_when_available(monkeypatch):
    from pipeline.util import run_bounded

    process = Mock(stdout=BytesIO(b"fixture"), stderr=BytesIO())
    process.wait.return_value = 0
    popen = Mock(return_value=process)
    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    result = run_bounded(["fixture"], timeout=5)
    # Windows CREATE_NO_WINDOW is 0x08000000 in the subprocess documentation.
    # https://docs.python.org/3/library/subprocess.html#subprocess.CREATE_NO_WINDOW
    assert popen.call_args.kwargs["creationflags"] == 0x08000000
    assert result.stdout == "fixture"
