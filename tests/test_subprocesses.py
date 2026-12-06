import subprocess
import sys
from unittest.mock import Mock

import pytest

from cortai import capture, classify
from pipeline.util import run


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
