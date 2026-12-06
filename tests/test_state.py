import json
import os
import sqlite3
from pathlib import Path

import pytest

from cortai import maintenance, streams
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
    command = ring.sink_args()
    # Limit the capture index to the same three segments plus four of headroom.
    assert command[command.index("-segment_list_size") + 1] == "7"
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


def test_stream_removal_rolls_back_with_queue_and_clips_intact(db, stream_id):
    clip = db.add_clip(stream_id)
    job = db.enqueue_publish(clip)
    db.conn().execute(
        "CREATE TRIGGER keep_stream BEFORE DELETE ON streams"
        " BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="synthetic failure"):
        db.remove_stream("demo")
    # The entire removal is one transaction, including the queue row deleted first.
    assert db.clip(clip) is not None
    assert db.due_publish_jobs()[0]["id"] == job
    assert db.streams()[0]["slug"] == "demo"


def test_removed_stream_cannot_receive_late_clip(db, stream_id):
    assert db.remove_stream("demo")["ok"] is True
    # A delayed worker cannot create a clip whose stream row no longer exists.
    with pytest.raises(sqlite3.IntegrityError):
        db.add_clip(stream_id)
    assert db.clips() == []


@pytest.mark.parametrize("slug", ["..", ".", "../outside", "folder\\nested", "NUL.txt", "stream."])
def test_stream_creation_rejects_unsafe_filesystem_names(db, slug):
    with pytest.raises(ValueError, match="slug"):
        db.add_stream(slug, "https://fixture.invalid/channel", "other")
    assert db.streams(None) == []


def test_stream_removal_confines_legacy_files_and_work_directory(cfg, db, tmp_path):
    # Pre-existing databases may contain slugs and paths created before validation.
    db.conn().execute(
        "INSERT INTO streams (slug,url,platform,created_at) VALUES (?,?,?,?)",
        ("..", "https://fixture.invalid/old", "other", 0),
    )
    sid = db.streams()[0]["id"]
    outside = tmp_path / "keep.mp4"
    outside.write_bytes(b"outside")
    cfg.out_dir.mkdir()
    clip = cfg.out_dir / "clip.mp4"
    clip.write_bytes(b"clip")
    db.add_clip(sid, path=str(outside))
    db.add_clip(sid, path=str(clip))
    result = streams.remove(db, cfg, "..")
    # Delete the legacy rows and only the media contained by out_dir.
    assert result["clips"] == 2 and result["files"] == 1
    assert outside.read_bytes() == b"outside"
    assert not clip.exists()
    assert db.streams(None) == []


def test_purge_preserves_external_paths_and_retries_failed_unlink(cfg, db, stream_id, clock, monkeypatch, tmp_path):
    monkeypatch.setattr(maintenance, "time", clock)
    created = clock.now - 40 * 86400
    outside = tmp_path / "outside.mp4"
    outside.write_bytes(b"outside")
    cfg.out_dir.mkdir()
    locked = cfg.out_dir / "locked.mp4"
    locked.write_bytes(b"locked")
    external_id = db.add_clip(stream_id, path=str(outside), created_at=created,
                              status="published", published={"state": "done"})
    clip_id = db.add_clip(stream_id, path=str(locked), created_at=created,
                         status="published", published={"state": "done"})
    unlink = Path.unlink

    def fail_locked(path, *args, **kwargs):
        if path == locked:
            raise PermissionError("synthetic file lock")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", fail_locked)
        report = maintenance.purge(cfg, db)
    assert report["clips_removed"] == report["bytes_freed"] == 0
    assert db.clip(clip_id)["status"] == "published"
    assert maintenance.purge(cfg, db)["bytes_freed"] == 6
    assert db.clip(clip_id)["status"] == "purged"
    assert db.clip(external_id)["status"] == "published"
    assert outside.read_bytes() == b"outside"


def test_purge_checks_clip_references_past_first_page(cfg, db, stream_id, clock, monkeypatch):
    monkeypatch.setattr(maintenance, "time", clock)
    cfg.out_dir.mkdir()
    protected = cfg.out_dir / "protected.mp4"
    protected.write_bytes(b"unpublished")
    age = clock.now - 40 * 86400
    os.utime(protected, (age, age))
    db.add_clip(stream_id, path=str(protected), created_at=age)
    # A synthetic page cap makes the same omission observable with two rows.
    original = db.clips
    monkeypatch.setattr(db, "clips", lambda **kwargs: original(limit=1))
    db.add_clip(stream_id, created_at=clock.now)
    assert maintenance.purge(cfg, db)["orphans_removed"] == 0
    assert protected.read_bytes() == b"unpublished"
