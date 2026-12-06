import json
import os

from cortai import maintenance
from cortai.db import DB
from cortai.ring import RingBuffer


def test_stream_upsert_reactivates_same_id_and_preserves_existing_state(db, stream_id):
    assert stream_id == 1  # SQLite assigns 1 to the first row in the empty table.
    db.set_template("demo", "portrait")
    db.set_stream_status("demo", "stopped")
    assert db.streams() == []
    url = "https://live.example.invalid/new-url"
    assert db.add_stream("demo", url, "other") == 1
    (row,) = db.streams()
    # Re-registration updates the stream address, retaining the channel title and template.
    assert (row["url"], row["title"], row["template"], row["status"]) == (
        url,
        "Demo",
        "portrait",
        "active",
    )


def test_persisted_dedupe_requires_half_the_window_for_the_same_stream(db, stream_id):
    # The first clip in the empty table has ID 1.
    db.add_clip(stream_id, start_ts=100, end_ts=120)
    secondary = db.add_stream("other", "https://live.example.invalid/other", "other")
    reopened = DB(db.path)
    try:
        assert reopened.overlapping_clip(stream_id, 110, 130) == 1  # 10 of 20 seconds.
        assert (
            reopened.overlapping_clip(stream_id, 111, 131) is None
        )  # 9 of 20 seconds.
        assert reopened.overlapping_clip(secondary, 100, 120) is None
    finally:
        reopened.conn().close()


def test_database_feedback_and_usage_aggregate_only_relevant_rows(
    db, stream_id, clock, monkeypatch
):
    monkeypatch.setattr("cortai.db.time", clock)
    ids = [db.add_clip(stream_id) for _ in range(4)]
    for clip, vote in zip(ids, (1, -1, 0)):
        assert db.set_feedback(clip, vote)
    assert not db.set_feedback(ids[0], 2)
    assert not db.set_feedback(ids[-1] + 1, 1)
    assert db.feedback_stats() == {"good": 1, "bad": 1, "rated": 2, "precision": 0.5}

    db.add_usage("demo", "asr", 0.1)
    clock.now += 10
    db.add_usage("demo", "asr", 0.2)
    db.add_usage(None, "llm", 0.3)
    # Only the two newer calls count, and the unassigned call is still included in the total.
    assert db.cost_summary(since=clock.now - 1) == {
        "usd": 0.5,
        "calls": 2,
        "by_kind": {"asr": 0.2, "llm": 0.3},
        "by_stream": {"demo": 0.2},
    }


def test_ring_retains_newest_segments_and_resets_only_capture_artifacts(tmp_path):
    ring = RingBuffer(tmp_path, keep_seconds=12, segment_seconds=4)
    segments = [tmp_path / f"seg_{i:08}.ts" for i in range(1, 11)]
    for segment in reversed(segments):
        segment.write_bytes(b"media fixture")
    ring.list_path.write_text("synthetic index", encoding="utf-8")
    unrelated = tmp_path / "other.txt"
    unrelated.touch()

    # Retain three segments of data plus four of headroom, in sequence order.
    assert ring.gc() == 3
    assert ring.buffer_seconds() == 28
    assert ring.window_files(8) == segments[-4:]
    assert ring.reset() == 7
    assert ring.segments() == []
    assert not ring.list_path.exists()
    assert unrelated.is_file()


def test_purge_keeps_unpublished_media_and_sidecars_and_counts_only_orphans(
    cfg, db, stream_id, clock, monkeypatch
):
    monkeypatch.setattr(maintenance, "time", clock)
    ago = clock.now - 40 * 86400
    cfg.out_dir.mkdir()
    for name in ("sent.mp4", "sent.json", "saved.mp4", "saved.json", "orphan.txt"):
        path = cfg.out_dir / name
        path.write_bytes(b"abc")
        os.utime(path, (ago, ago))
    sent = db.add_clip(
        stream_id,
        path=str(cfg.out_dir / "sent.mp4"),
        created_at=ago,
        status="published",
        published={"state": "done"},
    )
    saved = db.add_clip(stream_id, path=str(cfg.out_dir / "saved.mp4"), created_at=ago)

    def check_report(report):
        # One published clip with its sidecar and one orphan: three files of 3 bytes each.
        assert (
            report["clips_removed"],
            report["clips_kept_unpublished"],
            report["orphans_removed"],
            report["bytes_freed"],
        ) == (1, 1, 1, 9)

    check_report(maintenance.purge(cfg, db, dry_run=True))
    assert len(list(cfg.out_dir.iterdir())) == 5
    assert db.clip(sent)["status"] == "published"
    check_report(maintenance.purge(cfg, db))
    assert {path.name for path in cfg.out_dir.iterdir()} == {"saved.mp4", "saved.json"}
    assert db.clip(sent)["status"] == "purged"
    assert db.clip(saved)["status"] == "rendered"
    assert json.loads(db.clip(sent)["published"]) == {"state": "done"}


def test_purge_honors_unpublished_retention_when_shorter_than_published(
    cfg, db, stream_id, clock, monkeypatch
):
    monkeypatch.setattr(maintenance, "time", clock)
    cfg["maintenance"]["keep_unpublished_days"] = 7
    cfg.out_dir.mkdir()
    path = cfg.out_dir / "old.mp4"
    path.write_bytes(b"clip")
    clip = db.add_clip(stream_id, path=str(path), created_at=clock.now - 8 * 86400)

    # Eight days exceeds the explicit seven-day retention for unpublished clips.
    assert maintenance.purge(cfg, db)["clips_removed"] == 1
    assert not path.exists()
    assert db.clip(clip)["status"] == "purged"
