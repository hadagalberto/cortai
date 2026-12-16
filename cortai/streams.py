"""Cadastro de lives: normaliza URL, descobre plataforma e gera slug."""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from pipeline.util import confined_path

if TYPE_CHECKING:
    from .db import DB


def detect_platform(url: str) -> str:
    try:
        host = (urlsplit(url).hostname or "").rstrip(".").lower()
    except ValueError:
        return "other"
    for domain, platform in (
        ("twitch.tv", "twitch"), ("youtube.com", "youtube"), ("youtu.be", "youtube"),
        ("kick.com", "kick"), ("tiktok.com", "tiktok"),
    ):
        if host == domain or host.endswith("." + domain):
            return platform
    return "other"


def valid_slug(slug: str) -> bool:
    return bool(
        re.fullmatch(r"[\w.-]{1,200}", slug)
        and slug.strip(".")
        and not slug.endswith(".")
        and not re.match(r"(?i)^(con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])(?:\.|$)", slug)
    )


def stream_work(root: Path, slug: str) -> Path | None:
    if not valid_slug(slug):
        return None
    path = root / slug
    if path.is_symlink() or not confined_path(root, path):
        return None
    return path


def web_url(url: str) -> str:
    if not isinstance(url, str) or any(c.isspace() or ord(c) < 32 for c in url) or "\\" in url:
        raise ValueError("url invalida")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None:
        raise ValueError("url invalida: use http:// ou https:// sem credenciais")
    if parts.port is not None and not 0 < parts.port <= 65535:
        raise ValueError("porta invalida")
    return url


def make_slug(url: str, platform: str) -> str:
    if platform == "youtube":
        m = re.search(r"[?&]v=([\w-]{6,})", url)
        if m:
            return f"yt-{m.group(1)}"[:40]
        m = re.search(r"/(?:channel|c|@)([\w.-]+)", url)
        if m:
            return f"yt-{m.group(1).lower()}"[:40]
    tail = url.rstrip("/").split("/")[-1].split("?")[0]
    slug = re.sub(r"[^\w.-]+", "-", tail).strip("-").lower() or "live"
    return slug[:40]


def add(
    db: DB, url: str, platform: str | None = None, title: str = "", slug: str | None = None
) -> tuple[str, int]:
    url = (url or "").strip()
    web_url(url)
    if platform is not None and not isinstance(platform, str):
        raise ValueError("plataforma invalida")
    plat = platform or detect_platform(url)
    final_slug = slug or make_slug(url, plat)
    sid = db.add_stream(final_slug, url, plat, title)
    return final_slug, sid


def remove(db: DB, cfg: Any, slug: str) -> dict[str, Any]:
    """Tira o canal do painel e apaga clipes, thumbs e o buffer de work/."""
    work = stream_work(Path(cfg.work_dir), slug)
    report = db.remove_stream(slug)
    if not report.get("ok"):
        return report

    removed = 0
    for raw in report.pop("files", []):
        path = Path(raw)
        if not path.name:
            continue
        if not path.is_absolute() and not confined_path(Path(cfg.out_dir), path):
            path = Path(cfg.out_dir) / path.name
        for extra in (path, *(path.with_suffix(s) for s in (".jpg", ".json", ".txt", ".ass"))):
            try:
                if confined_path(Path(cfg.out_dir), extra) and extra.is_file():
                    extra.unlink()
                    removed += 1
            except OSError:
                pass

    if work is not None:
        shutil.rmtree(work, ignore_errors=True)
    report["files"] = removed
    return report


def list_all(db: DB) -> list[dict[str, Any]]:
    return [
        {
            "slug": r["slug"],
            "url": r["url"],
            "platform": r["platform"],
            "title": r["title"],
            "status": r["status"],
        }
        for r in db.streams(None)
    ]
