from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from .util import find_exe, log, run


def probe_duration(path: Path) -> float:
    out = run(
        [
            find_exe("ffprobe"),
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "csv=p=0",
            str(path),
        ]
    )
    return float(out.strip().splitlines()[0])


def _pick_source_file(work: Path) -> Path | None:
    for ext in ("mp4", "mkv", "webm", "ts", "mov"):
        p = work / f"source.{ext}"
        if p.exists() and p.stat().st_size > 0:
            return p
    return None


def ingest(url: str | None, file: str | None, work: Path) -> dict[str, Any]:
    """Baixa o VOD (ou aceita arquivo local) e devolve metadados basicos."""
    work.mkdir(parents=True, exist_ok=True)

    if file:
        src = Path(file).expanduser().resolve()
        if not src.exists():
            raise FileNotFoundError(f"arquivo nao existe: {src}")
        return {
            "source": str(src),
            "source_kind": "local",
            "title": src.stem,
            "video_id": src.stem,
            "duration_s": probe_duration(src),
        }

    if not url:
        raise ValueError("informe --url ou --file")

    meta = _load_meta(work)
    if meta and meta.get("url") == url:
        log(f"[ingest] reutilizando {Path(meta['source']).name}")
        return meta

    import yt_dlp

    log("[ingest] baixando video")
    opts = {
        "format": (
            "bv*[height<=1080][vcodec^=avc1][ext=mp4]+ba[ext=m4a]/"
            "bv*[height<=1080]+ba/b[height<=1080]/b"
        ),
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "retries": 5,
    }
    with TemporaryDirectory(prefix="download-", dir=work) as scratch:
        staging = Path(scratch)
        opts["outtmpl"] = str(staging / "source.%(ext)s")
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            if info and info.get("_type") == "playlist":
                info = next((entry for entry in (info.get("entries") or []) if entry), None)
        downloaded = _pick_source_file(staging)
        if not downloaded or not info:
            raise RuntimeError("download terminou sem arquivo de video reconhecivel")
        duration = float(info.get("duration") or probe_duration(downloaded))
        path = downloaded.replace(work / downloaded.name)

    meta = {
        "source": str(path),
        "source_kind": "url",
        "url": url,
        "title": info.get("title") or path.stem,
        "video_id": str(info.get("id") or path.stem),
        "uploader": info.get("uploader"),
        "duration_s": duration,
        "webpage_url": info.get("webpage_url") or url,
        "extractor": info.get("extractor_key"),
    }
    _save_meta(work, meta)
    log(f"[ingest] ok: {meta['duration_s'] / 60:.1f} min")
    return meta


def _load_meta(work: Path) -> dict[str, Any] | None:
    import json

    p = work / "meta.json"
    if not p.exists():
        return None
    try:
        meta = json.loads(p.read_text(encoding="utf-8"))
        source = Path(meta["source"])
    except (KeyError, OSError, TypeError, ValueError):
        return None
    if not source.is_file() or source.stat().st_size == 0:
        return None
    return meta


def _save_meta(work: Path, meta: dict[str, Any]) -> None:
    import json

    (work / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )
