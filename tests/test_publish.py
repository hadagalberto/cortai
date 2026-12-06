import json
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest

from cortai import publish


@pytest.fixture(autouse=True)
def publication_time(monkeypatch, clock):
    monkeypatch.setattr(publish, "_paused_until", 0.0)
    monkeypatch.setattr(publish, "time", clock)
    monkeypatch.setattr("cortai.db.time", clock)


@pytest.fixture
def make_clip(tmp_path, db, stream_id):
    def create(name):
        path = tmp_path / f"{name}.mp4"
        path.write_bytes(b"synthetic clip")
        clip = db.add_clip(
            stream_id,
            path=str(path),
            title=name,
            caption="Demo",
            hashtags="#test #clip",
        )
        return clip, path

    return create


def queue_row(db, job):
    return (
        db.conn().execute("SELECT * FROM publish_queue WHERE id=?", (job,)).fetchone()
    )


def test_queue_uploads_with_metadata_and_publishes_scheduled_clip(
    db, cfg, clock, make_clip, monkeypatch
):
    clip, path = make_clip("A short clip")
    schedule = int(clock.now) + 600
    job = db.enqueue_publish(clip, privacy="public", publish_at=schedule)
    link = "https://video.example.invalid/fixture"
    upload = Mock(return_value={"url": link, "id": "fixture"})
    monkeypatch.setattr(publish.yt, "upload", upload)
    cfg["publish"]["description_footer"] = "Footer"

    # The only clip in the empty SQLite database gets the first autoincrement ID.
    assert publish.run_queue(db, cfg) == [{"clip": 1, "ok": True, "url": link}]
    assert upload.call_args.args == (path,)
    params = upload.call_args.kwargs
    assert (params["title"], params["description"], params["tags"]) == (
        "A short clip",
        "Demo\n\n#test #clip\n\nFooter",
        ["test", "clip"],
    )
    # YouTube requires privacyStatus=private with publishAt: https://developers.google.com/youtube/v3/docs/videos#status.publishAt
    assert params["privacy"] == "private"
    assert datetime.fromisoformat(
        params["publish_at"].replace("Z", "+00:00")
    ) == datetime.fromtimestamp(
        schedule,
        timezone.utc,
    )
    assert queue_row(db, job)["state"] == "done"
    assert db.clip(clip)["status"] == "published"
    assert json.loads(db.clip(clip)["published"])["url"] == link


def test_queue_backs_off_and_counts_the_final_failure(
    db, cfg, clock, make_clip, monkeypatch
):
    clip, _ = make_clip("Retry")
    cfg["publish"].update(max_attempts=3, retry_minutes=2)
    upload = Mock(side_effect=RuntimeError("synthetic upload failure"))
    monkeypatch.setattr(publish.yt, "upload", upload)
    job = publish.enqueue(db, cfg, clip)["job"]

    # Three failed uploads yield two retries (2 and 4 minutes) then a terminal failure.
    for attempt, wait in enumerate((120, 240), start=1):
        assert not publish.run_queue(db, cfg)[0]["ok"]
        row = queue_row(db, job)
        assert (row["state"], row["attempts"], row["next_try"]) == (
            "queued",
            attempt,
            clock.now + wait,
        )
        clock.now += wait - 1
        assert publish.run_queue(db, cfg) == []
        assert upload.call_count == attempt
        clock.now += 1
    assert not publish.run_queue(db, cfg)[0]["ok"]
    row = queue_row(db, job)
    assert (row["state"], row["attempts"]) == ("failed", 3)
    assert json.loads(db.clip(clip)["published"])["state"] == "error"
    assert db.pending_publishes() == 0


def test_youtube_quota_pauses_both_jobs_without_counting_an_attempt(
    db, cfg, clock, make_clip, monkeypatch
):
    first, _ = make_clip("First")
    second, _ = make_clip("Second")
    one = publish.enqueue(db, cfg, first)["job"]
    clock.now += 1
    two = publish.enqueue(db, cfg, second)["job"]
    reset = clock.now + 3600
    monkeypatch.setattr(publish, "quota_reset_at", lambda: reset)
    upload = Mock(side_effect=RuntimeError("cota diaria do YouTube esgotada"))
    monkeypatch.setattr(publish.yt, "upload", upload)

    assert len(publish.run_queue(db, cfg)) == 1
    upload.assert_called_once()
    # Quota is shared across jobs, and the configured reset is a delay rather than a failed upload.
    for job in (one, two):
        row = queue_row(db, job)
        assert (row["state"], row["attempts"], row["next_try"]) == ("queued", 0, reset)
    assert publish.run_queue(db, cfg, force=True) == []


@pytest.mark.parametrize("path_kind", ["missing", "unset", "directory"])
def test_enqueue_rejects_any_path_without_a_video_file(
    db, stream_id, tmp_path, cfg, path_kind
):
    path = {
        "missing": str(tmp_path / "missing.mp4"),
        "unset": None,
        "directory": str(tmp_path),
    }[path_kind]
    clip = db.add_clip(stream_id, path=path)
    # A path to a directory (including the default Path('')) cannot be uploaded as a video.
    with pytest.raises(ValueError, match="arquivo do clipe sumiu"):
        publish.enqueue(db, cfg, clip)
    assert db.pending_publishes() == 0


def test_queue_fails_without_upload_if_queued_file_disappears(
    db, cfg, make_clip, monkeypatch
):
    clip, path = make_clip("Removed")
    job = publish.enqueue(db, cfg, clip)["job"]
    path.unlink()
    upload = Mock()
    monkeypatch.setattr(publish.yt, "upload", upload)
    assert publish.run_queue(db, cfg) == [{"clip": clip, "ok": False, "error": "arquivo sumiu"}]
    upload.assert_not_called()
    assert queue_row(db, job)["state"] == "failed"
    assert json.loads(db.clip(clip)["published"]) == {
        "state": "error",
        "error": "arquivo sumiu",
    }


def test_manual_sync_publish_uploads_requested_clip_with_earlier_jobs_waiting(
    db, cfg, clock, make_clip, monkeypatch
):
    older, _ = make_clip("Older")
    target, path = make_clip("Target")
    waiting = publish.enqueue(db, cfg, older)["job"]
    clock.now += 1
    upload = Mock(return_value={"url": "https://video.example.invalid/manual"})
    monkeypatch.setattr(publish.yt, "upload", upload)

    result = publish.publish_clip(
        db, cfg, target, privacy="unlisted", background=False, force=True
    )

    # A synchronous clip request identifies a single job. Earlier jobs stay in the queue.
    assert upload.call_args.args == (path,)
    assert upload.call_args.kwargs["privacy"] == "unlisted"
    assert result["state"] == "done"
    assert queue_row(db, waiting)["state"] == "queued"


def test_concurrent_enqueue_and_legacy_duplicate_only_upload_once(db, cfg, make_clip, monkeypatch):
    clip, _ = make_clip("Concurrent")

    def enqueue():
        try:
            return publish.enqueue(db, cfg, clip)["job"]
        finally:
            db.conn().close()
            del db._local.conn

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(enqueue) for _ in range(2)]
        jobs = [future.result(timeout=5) for future in futures]
    # Both submissions represent the same clip and must share one durable job.
    assert jobs == [1, 1]
    assert db.pending_publishes() == 1
    duplicate = db.enqueue_publish(clip)
    upload = Mock(return_value={"id": "fixture", "url": "https://example.invalid/fixture"})
    monkeypatch.setattr(publish.yt, "upload", upload)
    assert len(publish.run_queue(db, cfg)) == 1
    upload.assert_called_once()
    assert queue_row(db, duplicate)["state"] == "done"
    assert publish.enqueue(db, cfg, clip)["state"] == "done"


def test_stale_queue_reader_cannot_unclaim_active_job(db, make_clip, clock):
    clip, _ = make_clip("Race")
    job = db.enqueue_publish(clip)
    assert db.claim_job(job)
    assert not db.defer_job(job, clock.now + 120)
    assert queue_row(db, job)["state"] == "uploading"
    duplicate = db.enqueue_publish(clip)
    assert not db.claim_job(duplicate)


def test_queue_serializes_uploads_and_recovers_interrupted_job(db, cfg, make_clip, monkeypatch):
    interrupted_clip, _ = make_clip("Interrupted")
    clip, _ = make_clip("Current")
    interrupted = db.enqueue_publish(interrupted_clip)
    assert db.claim_job(interrupted)
    job = db.enqueue_publish(clip)

    def upload(*args, **kwargs):
        # A concurrent drain must not treat the live upload as an interrupted one.
        assert publish.run_queue(db, cfg) == []
        assert queue_row(db, job)["state"] == "uploading"
        return {"url": "https://example.invalid/fixture"}

    uploader = Mock(side_effect=upload)
    monkeypatch.setattr(publish.yt, "upload", uploader)
    assert publish.run_queue(db, cfg) == [
        {"clip": clip, "ok": True, "url": "https://example.invalid/fixture"},
    ]
    uploader.assert_called_once()
    assert queue_row(db, interrupted)["state"] == "failed"
    assert queue_row(db, interrupted)["attempts"] == 0
    state = json.loads(db.clip(interrupted_clip)["published"])
    assert state["state"] == "error" and "confira o YouTube" in state["error"]


@pytest.mark.parametrize(("now", "expected"), [
    ((2026, 7, 1, 6, 59), (2026, 7, 1, 7, 0)),
    ((2026, 12, 1, 7, 59), (2026, 12, 1, 8, 0)),
    ((2026, 3, 8, 8, 30), (2026, 3, 9, 7, 0)),
])
def test_quota_reset_uses_pacific_midnight(now, expected):
    # Google's quota calculator says midnight Pacific, which is UTC−7 during
    # PDT and UTC−8 during PST. March 8 2026 is the US transition to daylight time.
    # https://developers.google.com/youtube/data/determine_quota_cost
    ts = datetime(*now, tzinfo=timezone.utc).timestamp()
    assert publish.quota_reset_at(ts) == datetime(*expected, tzinfo=timezone.utc).timestamp()


def test_daily_cap_uses_local_day_and_ignores_malformed_legacy_json(db, cfg, make_clip, clock, monkeypatch):
    from datetime import timedelta

    sent, _ = make_clip("Already uploaded")
    malformed, _ = make_clip("Legacy")
    clip, _ = make_clip("Waiting")
    db.update_clip(sent, published={"state": "done", "at": clock.now})
    db.update_clip(malformed, published="legacy value")
    cfg["publish"]["max_per_day"] = 1
    job = publish.enqueue(db, cfg, clip)["job"]
    upload = Mock()
    monkeypatch.setattr(publish.yt, "upload", upload)
    assert db.last_upload_at() == clock.now
    assert publish.run_queue(db, cfg) == []
    upload.assert_not_called()
    tomorrow = datetime.fromtimestamp(clock.now).date() + timedelta(days=1)
    expected = datetime.combine(tomorrow, datetime.min.time()).timestamp()
    assert queue_row(db, job)["next_try"] == expected
    assert queue_row(db, job)["attempts"] == 0
    assert publish.paused_until() == 0


def test_background_manual_publish_bypasses_automatic_schedule_and_gap(db, cfg, make_clip, monkeypatch, clock):
    previous, _ = make_clip("Previous")
    db.update_clip(previous, published={"state": "done", "at": clock.now})
    clip, _ = make_clip("Publish now")
    cfg["publish"].update(schedule_hours=[19, 20], min_gap_minutes=90)
    upload = Mock(return_value={"url": "https://example.invalid/manual"})
    monkeypatch.setattr(publish.yt, "upload", upload)
    state = publish.publish_clip(db, cfg, clip, force=True)
    assert state["scheduled_for"] is None
    # A later supervisor drain must honor the original manual request without a force flag.
    assert publish.run_queue(db, cfg)[0]["ok"]
    upload.assert_called_once()
    assert upload.call_args.kwargs["publish_at"] is None


def test_provider_quota_pause_survives_memory_restart(db, cfg, make_clip, clock, monkeypatch):
    first, _ = make_clip("Limited")
    later, _ = make_clip("Later")
    publish.enqueue(db, cfg, first)
    reset = clock.now + 3600
    monkeypatch.setattr(publish, "quota_reset_at", lambda: reset)
    upload = Mock(side_effect=RuntimeError("cota diaria do YouTube esgotada"))
    monkeypatch.setattr(publish.yt, "upload", upload)
    publish.run_queue(db, cfg)
    # A new process has an empty in-memory pause and must honor persisted queue state.
    monkeypatch.setattr(publish, "_paused_until", 0.0)
    waiting = publish.enqueue(db, cfg, later)["job"]
    assert publish.run_queue(db, cfg) == []
    assert queue_row(db, waiting)["next_try"] == reset
    upload.assert_called_once()


def test_queued_slot_still_schedules_when_less_than_ninety_seconds_away(db, cfg, make_clip, clock, monkeypatch):
    clip, _ = make_clip("Almost time")
    db.enqueue_publish(clip, privacy="public", publish_at=clock.now + 60)
    upload = Mock(return_value={"url": "https://example.invalid/future"})
    monkeypatch.setattr(publish.yt, "upload", upload)
    assert publish.run_queue(db, cfg)[0]["ok"]
    assert upload.call_args.kwargs["privacy"] == "private"
    slot = datetime.fromisoformat(upload.call_args.kwargs["publish_at"].replace("Z", "+00:00"))
    assert slot.timestamp() == clock.now + 60
