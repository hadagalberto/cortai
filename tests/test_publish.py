import json
from datetime import datetime, timezone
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
    assert publish.run_queue(db, cfg) == []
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
