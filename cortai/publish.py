"""Fila de publicacao: agendamento por horario, retry com backoff, um job por clipe."""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from pipeline.config import Config
from pipeline.util import log

from .db import DB
from . import publish_youtube as yt

_paused_until: float = 0.0
QUOTA_PAUSED = "pausado: limite do YouTube"


# -- utilidades -------------------------------------------------------
def _data(cfg: Any) -> dict[str, Any]:
    """Aceita Config ou dict — o resto do sistema passa os dois."""
    return getattr(cfg, "data", cfg) or {}


def is_quota_limit(msg: str) -> bool:
    """Limite diario do YouTube: nao e falha do clipe, volta sozinho depois."""
    m = (msg or "").lower()
    return "limite de uploads do canal" in m or "cota diaria do youtube" in m


def quota_reset_at(now: float | None = None) -> float:
    """Meia-noite do Pacifico (onde a cota do YouTube zera), em horario local."""
    pacific = datetime.fromtimestamp(time.time() if now is None else now, ZoneInfo("America/Los_Angeles"))
    midnight = (pacific + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.timestamp()


def _local_midnight(now: float, *, days: int = 0) -> float:
    return (datetime.fromtimestamp(now) + timedelta(days=days)).replace(
        hour=0, minute=0, second=0, microsecond=0,
    ).timestamp()


def paused_until() -> float:
    return _paused_until


def pause_until(ts: float) -> None:
    global _paused_until
    _paused_until = max(_paused_until, ts)


def uploaded_today(db: DB, now: float | None = None) -> int:
    """Quantos clipes foram publicados de meia-noite local pra ca."""
    start = _local_midnight(time.time() if now is None else now)
    row = db.conn().execute(
        "SELECT COUNT(*) c FROM clips WHERE CASE WHEN json_valid(published)"
        " THEN json_extract(published,'$.state')='done' AND json_extract(published,'$.at') >= ? END",
        (start,),
    ).fetchone()
    return int(row["c"] or 0)


def should_auto_publish(cfg: dict[str, Any], score: float) -> tuple[bool, float]:
    """Termometro: publica sozinho apenas se a nota passar do limiar."""
    cfg = _data(cfg)
    pub = cfg.get("publish") or {}
    if not pub.get("auto"):
        return False, 0.0
    limit = float(pub.get("auto_min_score") or 0.0)
    return float(score) >= limit, limit


def min_gap(cfg: dict[str, Any]) -> float:
    """Intervalo minimo entre posts, em segundos (0 = publica tudo junto)."""
    pub = _data(cfg).get("publish") or {}
    try:
        return max(0.0, float(pub.get("min_gap_minutes") or 0.0)) * 60
    except (TypeError, ValueError):
        return 0.0


def next_slot(cfg: dict[str, Any], now: float | None = None) -> float | None:
    """Proximo horario de pico configurado. None = publicar na hora."""
    cfg = _data(cfg)
    hours = (cfg.get("publish") or {}).get("schedule_hours") or []
    hours = sorted({int(h) for h in hours if 0 <= int(h) <= 23})
    if not hours:
        return None
    earliest = (time.time() if now is None else now) + 90
    base = datetime.fromtimestamp(earliest)
    for hour in hours:
        ts = base.replace(hour=hour, minute=0, second=0, microsecond=0).timestamp()
        if ts > earliest:
            return ts
    tomorrow = base + timedelta(days=1)
    return tomorrow.replace(hour=hours[0], minute=0, second=0, microsecond=0).timestamp()


def build_metadata(cfg: dict[str, Any], row: Any) -> dict[str, Any]:
    cfg = _data(cfg)
    pub = cfg.get("publish") or {}
    footer = pub.get("description_footer") or ""
    handle = (cfg.get("branding") or {}).get("handle") or ""

    title = (row["title"] or "").strip() or "Corte"
    if handle and handle.lower() not in title.lower():
        title = title[:90]

    caption = (row["caption"] or "").strip()
    tags_line = (row["hashtags"] or "").strip()
    parts = [p for p in (caption, tags_line, footer) if p]
    description = "\n\n".join(parts)

    tags = [t.lstrip("#") for t in tags_line.replace(",", " ").split() if t.startswith("#")]
    return {
        "title": title[:100],
        "description": description[:5000],
        "tags": tags,
        "privacy": str(pub.get("privacy") or "unlisted"),
        "category_id": str(pub.get("category_id") or "20"),
    }


def _mark(db: DB, clip_id: int, state: dict[str, Any], status: str | None = None) -> None:
    fields: dict[str, Any] = {"published": state}
    if status:
        fields["status"] = status
    db.update_clip(clip_id, **fields)


def _publication(raw: Any) -> dict[str, Any]:
    try:
        state = json.loads(raw or "null")
    except (TypeError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


# -- fila -------------------------------------------------------------
def enqueue(
    db: DB, cfg: dict[str, Any], clip_id: int, privacy: str | None = None, *,
    force: bool = False,
) -> dict[str, Any]:
    pub = _data(cfg).get("publish") or {}
    conn = db.conn()
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        row = db.clip(clip_id)
        if not row:
            raise ValueError("clipe nao existe")
        pending = conn.execute(
            "SELECT * FROM publish_queue WHERE clip_id=? AND state IN ('queued','uploading')"
            " ORDER BY id LIMIT 1", (clip_id,),
        ).fetchone()
        published = _publication(row["published"])
        if published.get("state") == "done":
            return published
        if pending:
            return {
                "state": pending["state"], "job": pending["id"],
                "scheduled_for": pending["publish_at"] or None, "at": pending["created_at"],
            }
        if not Path(row["path"] or "").is_file():
            raise ValueError(f"arquivo do clipe sumiu: {row['path']}")
        # Zero records an explicit manual publication in the existing nullable field.
        at = 0.0 if force else next_slot(cfg)
        gap = min_gap(cfg)
        if at and gap:
            occupied = db.pending_publish_times()
            while any(abs(at - t) < gap for t in occupied):
                at += gap
        job_id = db.enqueue_publish(clip_id, privacy or pub.get("privacy"), at)
        state = {"state": "queued", "job": job_id, "scheduled_for": at or None, "at": time.time()}
        _mark(db, clip_id, state)
    log(
        "[publish] clipe %s na fila%s" % (
            clip_id,
            f", agendado para {datetime.fromtimestamp(at):%d/%m %H:%M}" if at else "",
        )
    )
    return state


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


@contextmanager
def _queue_lock(path: Path) -> Iterator[bool]:
    # Keep the lock file in place. Closing its descriptor also releases the lock
    # if the worker exits, without keeping a SQLite write transaction open for uploads.
    with path.with_suffix(path.suffix + ".publish.lock").open("a+b") as lock:
        try:
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError):
            yield False
            return
        yield True


def run_queue(
    db: DB,
    cfg: Config | dict[str, Any],
    limit: int = 3,
    force: bool = False,
    *,
    job_id: int | None = None,
) -> list[dict[str, Any]]:
    """Processa jobs vencidos. Chamado pelo supervisor e pelo CLI."""
    with _queue_lock(db.path) as acquired:
        if not acquired:
            return []
        # An interrupted upload may already have reached YouTube. Require an
        # explicit retry so a restart cannot publish a duplicate silently.
        conn = db.conn()
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            jobs = conn.execute(
                "SELECT id, clip_id FROM publish_queue WHERE state='uploading'"
            ).fetchall()
            for job in jobs:
                row = db.clip(job["clip_id"])
                if row and _publication(row["published"]).get("state") == "done":
                    db.finish_job(job["id"], "done")
                    continue
                message = "upload interrompido: confira o YouTube antes de reenviar"
                db.finish_job(job["id"], "failed", message, count_attempt=False)
                _mark(db, job["clip_id"], {"state": "error", "error": message, "at": time.time()})
        return _run_queue(db, cfg, limit, force, job_id)


def _run_queue(
    db: DB, cfg: Config | dict[str, Any], limit: int, force: bool, job_id: int | None,
) -> list[dict[str, Any]]:
    cfg = _data(cfg)
    pub = cfg.get("publish") or {}
    max_attempts = int(pub.get("max_attempts") or 5)
    retry_base = float(pub.get("retry_minutes") or 5)
    configured_gap = 0.0 if force else min_gap(cfg)
    results: list[dict[str, Any]] = []

    jobs = db.due_publish_jobs(limit, job_id=job_id)
    persisted = db.conn().execute(
        "SELECT MAX(next_try) FROM publish_queue WHERE state='queued' AND next_try > ?"
        " AND (error=? OR lower(error) LIKE '%limite de uploads do canal%'"
        " OR lower(error) LIKE '%cota diaria do youtube%')",
        (time.time(), QUOTA_PAUSED),
    ).fetchone()[0]
    pause = max(_paused_until, persisted or 0.0)

    daily_cap = int(pub.get("max_per_day") or 0)
    for job in jobs:
        gap = 0.0 if job["publish_at"] == 0.0 else configured_gap
        if time.time() < pause:
            db.defer_job(job["id"], pause, QUOTA_PAUSED)
            continue
        if daily_cap > 0 and uploaded_today(db) >= daily_cap:
            reset = _local_midnight(time.time(), days=1)
            if db.defer_job(job["id"], reset, f"limite proprio de {daily_cap}/dia"):
                _mark(db, job["clip_id"], {"state": "queued", "waiting": "quota",
                                           "error": f"limite de {daily_cap}/dia",
                                           "retry_at": reset, "at": time.time()})
            log(f"[publish] {daily_cap} uploads hoje; volta em {datetime.fromtimestamp(reset):%d/%m %H:%M}")
            continue
        agendado = bool(job["publish_at"] and job["publish_at"] > time.time())
        if gap and not agendado:
            ultimo = db.last_upload_at()
            if ultimo and time.time() < ultimo + gap:
                alvo = ultimo + gap
                if db.defer_job(job["id"], alvo):
                    _mark(db, job["clip_id"], {"state": "queued", "waiting": "gap",
                                               "retry_at": alvo, "at": time.time()})
                continue
        if not db.claim_job(job["id"]):
            continue
        row = db.clip(job["clip_id"])
        if not row:
            db.finish_job(job["id"], "failed", "clipe nao existe", count_attempt=False)
            continue
        if _publication(row["published"]).get("state") == "done":
            db.finish_job(job["id"], "done")
            continue

        path = Path(row["path"] or "")
        if not path.is_file():
            message = "arquivo sumiu"
            db.finish_job(job["id"], "failed", message, count_attempt=False)
            _mark(db, row["id"], {"state": "error", "error": message})
            results.append({"clip": row["id"], "ok": False, "error": message})
            continue

        def progress(pct: float, clip_id: int = row["id"]) -> None:
            _mark(db, clip_id, {"state": "uploading", "progress": round(pct, 3), "at": time.time()})

        try:
            meta = build_metadata(cfg, row)
            if job["privacy"]:
                meta["privacy"] = job["privacy"]
            publish_at = _iso(job["publish_at"]) if agendado else None
            if publish_at:
                meta["privacy"] = "private"
            _mark(db, row["id"], {"state": "uploading", "at": time.time()})

            result = yt.upload(
                path,
                title=meta["title"],
                description=meta["description"],
                tags=meta["tags"],
                privacy=meta["privacy"],
                category_id=meta["category_id"],
                publish_at=publish_at,
                progress=progress,
            )
        except Exception as exc:
            attempts = int(job["attempts"]) + 1
            msg = str(exc)
            if is_quota_limit(msg):
                # o teto e do YouTube, nao do clipe: para a fila inteira e volta no reset
                reset = quota_reset_at()
                pause_until(reset)
                pause = reset
                db.finish_job(job["id"], "queued", msg, next_try=reset, count_attempt=False)
                _mark(db, row["id"], {
                    "state": "queued", "waiting": "quota", "error": msg,
                    "retry_at": reset, "at": time.time(),
                })
                log(
                    "[publish] limite do YouTube atingido; fila pausada ate "
                    f"{datetime.fromtimestamp(reset):%d/%m %H:%M}"
                )
                results.append({"clip": row["id"], "ok": False, "error": msg})
                continue
            if attempts >= max_attempts:
                db.finish_job(job["id"], "failed", msg)
                _mark(db, row["id"], {"state": "error", "error": msg, "at": time.time()})
                log(f"[publish] clipe {row['id']} desistiu apos {attempts} tentativas: {msg}")
            else:
                wait = retry_base * (2 ** (attempts - 1)) * 60
                db.finish_job(job["id"], "queued", msg, next_try=time.time() + wait)
                _mark(db, row["id"], {
                    "state": "queued", "error": msg,
                    "retry_in_min": round(wait / 60), "attempts": attempts, "at": time.time(),
                })
                log(f"[publish] clipe {row['id']} falhou, nova tentativa em {wait/60:.0f} min")
            results.append({"clip": row["id"], "ok": False, "error": msg})
            continue

        state = {"state": "done", "at": time.time(), "scheduled_for": job["publish_at"] or None, **result}
        conn = db.conn()
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            _mark(db, row["id"], state, status="published")
            db.finish_job(job["id"], "done")
        log(f"[publish] ok: {result['url']}")
        results.append({"clip": row["id"], "ok": True, "url": result["url"]})
        if gap and not agendado:
            # um post por ciclo: o proximo espera o intervalo
            break

    return results


# -- compatibilidade --------------------------------------------------
def publish_clip(
    db: DB, cfg: dict[str, Any], clip_id: int, privacy: str | None = None,
    background: bool = True, force: bool = False,
) -> dict[str, Any]:
    """Enfileira; com background=False processa na hora (CLI)."""
    state = enqueue(db, cfg, clip_id, privacy, force=force)
    if not background and state["state"] == "queued":
        run_queue(db, cfg, limit=1, force=force, job_id=state["job"])
        row = db.clip(clip_id)
        if row and row["published"]:
            try:
                return json.loads(row["published"])
            except Exception:
                pass
    return state
