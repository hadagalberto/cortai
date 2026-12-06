import json
from datetime import datetime
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from cortai import supervisor, worker


@pytest.fixture
def cycle(cfg, db, stream_id, clock, monkeypatch):
    monkeypatch.setattr(worker, "time", clock)
    cfg["classify"]["mode"] = "heuristic"
    cfg["moments"].update(
        context_pre_s=5, context_post_s=10, min_clip_s=5, max_clip_s=12
    )
    cfg["live"].update(window_s=32, cycle_s=8)
    ring = Mock()
    ring.materialize.return_value = True
    monkeypatch.setattr(worker, "probe_duration", lambda video: 32)
    monkeypatch.setattr(worker.audio_mod, "extract_wav", Mock())
    monkeypatch.setattr(
        worker.audio_mod, "read_wav", lambda wav: np.zeros(32 * 16_000, dtype=np.int16)
    )
    signals = np.zeros(32)
    signals[18] = 4
    monkeypatch.setattr(
        worker.moments_mod,
        "score_series",
        lambda *args: {
            "score": signals,
            "loudness": signals,
            "flux": np.zeros(32),
            "chat": np.zeros(32),
        },
    )

    def render(video, start, end, path, *_args, **_kwargs):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"synthetic media")

    rendered = Mock(side_effect=render)
    monkeypatch.setattr(worker, "render_clip", rendered)
    monkeypatch.setattr(worker, "make_thumb", lambda path: None)
    return {
        "ring": ring,
        "work_dir": cfg.work_dir,
        "cfg": cfg,
        "router": None,
        "asr": None,
        "db": db,
        "stream_id": stream_id,
        "slug": "demo",
        "recent": [],
        "transcript_stub": {"text": "demo", "segments": []},
    }, rendered


def test_worker_renders_mature_peak_persists_clip_and_dedupes_next_window(
    cycle, db, cfg, clock
):
    kwargs, rendered = cycle
    (clip,) = worker.process_cycle(**kwargs)
    _, start, end, path, *_ = rendered.call_args.args
    # The 18 s peak has 5 s of pre-context. The 15 s context is capped to a
    # 12 s clip at 13..25, and 4 z of loudness scores 3 + 4 * 1.4 = 8.6.
    assert (start, end, clip["score"]) == (13, 25, 8.6)
    assert (clip["start_ts"], clip["end_ts"]) == (clock.now - 19, clock.now - 7)
    # The 18 s peak in the 32 s window occurred 14 s ago, and the score is encoded in tenths.
    peak_time = datetime.fromtimestamp(clock.now - 14)
    expected_path = cfg.out_dir / f"{peak_time:%Y-%m-%d}" / "demo" / f"demo_{peak_time:%H%M%S}_086.mp4"
    assert path == expected_path and path.is_file()
    assert path.with_suffix(".txt").read_text(encoding="utf-8") == "Pico @ 5s"
    sidecar = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
    assert (sidecar["slug"], sidecar["meta"]["layout"], sidecar["text"]) == (
        "demo",
        "game",
        "demo",
    )
    (row,) = db.clips()
    # This is the first inserted clip in a fresh SQLite database.
    assert clip["id"] == 1
    assert (row["id"], row["status"], row["path"]) == (
        1,
        "rendered",
        str(expected_path),
    )
    assert worker.process_cycle(**kwargs) == []
    rendered.assert_called_once()


def test_worker_leaves_no_clips_when_gate_rejects_or_render_fails(cycle, db):
    kwargs, rendered = cycle
    assert worker.process_cycle(**kwargs, min_score=9) == []
    rendered.assert_not_called()
    rendered.side_effect = RuntimeError("synthetic encoder failure")
    assert worker.process_cycle(**{**kwargs, "recent": []}) == []
    rendered.assert_called_once()
    assert db.clips() == []
    assert not kwargs["cfg"].out_dir.exists()


def test_worker_restarts_only_after_capture_stalls(
    cfg, db, stream_id, clock, monkeypatch
):
    monkeypatch.setattr(worker, "time", clock)
    row = db.conn().execute("SELECT * FROM streams WHERE id=?", (stream_id,)).fetchone()
    stop = Mock(spec=Event)
    stop.wait.return_value = False
    stop.is_set.return_value = False
    instance = worker.StreamWorker(
        row, cfg, db, None, None, stop, source_override="demo.mp4"
    )
    old_process = Mock()
    old_process.poll.return_value = None
    instance._proc = old_process
    instance._capture_started = clock.now
    terminate = Mock()
    start = Mock(return_value=Mock())
    monkeypatch.setattr(worker, "stop_capture", terminate)
    monkeypatch.setattr(worker, "capture_process", start)
    monkeypatch.setattr(worker, "build_capture_cmd", lambda *args, **kwargs: ["ffmpeg"])

    # An empty buffer is normal during startup, but 90 seconds without a segment
    # means the still-running process can no longer supply video.
    clock.now += 89
    instance._ensure_capture()
    terminate.assert_not_called()
    start.assert_not_called()
    clock.now += 1
    instance._ensure_capture()
    terminate.assert_called_once_with(old_process)
    start.assert_called_once()


def test_jev_can_reject_candidate_without_copy_provider(cycle, monkeypatch):
    kwargs, rendered = cycle
    kwargs["cfg"]["classify"]["mode"] = "jev"
    monkeypatch.setattr(worker.classify_mod.jev, "ready", lambda: True)
    monkeypatch.setattr(worker.classify_mod, "extract_frames", Mock(return_value=["fixture"]))
    decide = Mock(return_value={"answers": {"viral": {"score": 1}, "evento": {"noul": 0.1}}})
    monkeypatch.setattr(worker.classify_mod.jev, "decide", decide)
    # The audio-only heuristic would accept the 4 z peak. Jev rejects it with 2.5/10.
    assert worker.process_cycle(**kwargs) == []
    decide.assert_called_once()
    rendered.assert_not_called()


def test_worker_stops_before_render_if_cancelled_during_classification(cycle, monkeypatch):
    kwargs, rendered = cycle
    stop = Event()
    heuristic = worker.classify_mod.heuristic

    def cancelled(*args):
        stop.set()
        return heuristic(*args)

    monkeypatch.setattr(worker.classify_mod, "heuristic", cancelled)
    assert worker.process_cycle(**kwargs, stop=stop) == []
    rendered.assert_not_called()


def test_supervisor_reloads_selected_config_and_waits_for_old_worker(
    cfg, db, stream_id, tmp_path, monkeypatch, clock
):
    # Legacy databases can contain slugs created before validation was added.
    db.conn().execute(
        "INSERT INTO streams(slug, url, platform, status, created_at)"
        " VALUES('../outside', 'https://fixture.invalid/demo', 'other', 'active', 1)"
    )
    cfg.path = tmp_path / "selected.json"
    settings = {**cfg.data, "publish": {"min_gap_minutes": 23}}
    cfg.path.write_text(json.dumps(settings), encoding="utf-8")

    first_worker = Mock()
    first_worker.is_alive.side_effect = [True, True, False]
    replacement = Mock()
    spawn = Mock(side_effect=[first_worker, replacement])
    monkeypatch.setattr(supervisor, "StreamWorker", spawn)
    queue = Mock()
    monkeypatch.setattr("cortai.publish.run_queue", queue)

    def refresh_iteration(action):
        clock.now += 5
        if action == "stop":
            db.set_stream_status("demo", "stopped")
        elif action == "restart":
            _, _, _, _, _, stop = spawn.call_args.args
            assert stop.is_set()
            db.set_stream_status("demo", "active")
        elif action == "check":
            assert spawn.call_count == 1
        else:
            raise KeyboardInterrupt

    actions = iter(["stop", "restart", "check", "exit"])
    monkeypatch.setattr(supervisor, "time", SimpleNamespace(
        time=clock.time, strftime=clock.strftime, sleep=lambda _: refresh_iteration(next(actions)),
    ))

    assert supervisor.run(cfg, db) == 0
    # A reactivated stream keeps its first worker until it has shut down.
    assert [call.args[0]["slug"] for call in spawn.call_args_list] == ["demo", "demo"]
    first_worker.start.assert_called_once()
    replacement.start.assert_called_once()
    assert spawn.call_args.args[-1].is_set()
    replacement.join.assert_called_once_with(timeout=30)
    queue.assert_called_once()
    assert queue.call_args.args[1]["publish"]["min_gap_minutes"] == 23
