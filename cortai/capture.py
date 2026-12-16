"""Resolve a URL do stream (streamlink -> yt-dlp) e monta o comando ffmpeg de captura."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import IO

from pipeline.util import find_exe, log, run_bounded

from .ring import RingBuffer
from .streams import web_url

CAPTURE_STALL_TIMEOUT = 90
CAPTURE_LOG_LIMIT = 256 * 1024
CAPTURE_LINE_LIMIT = 16 * 1024
_LOG_URL = re.compile(rb"https?://[^\s<>\"']+", flags=re.IGNORECASE)


def streamlink_cmd() -> list[str] | None:
    """Acha o streamlink mesmo com Scripts/ fora do PATH."""
    exe = shutil.which("streamlink")
    if exe:
        return [exe]
    try:
        import sysconfig

        for scripts in {sysconfig.get_path("scripts"), str(Path.home() / "AppData/Roaming/Python/Python315/Scripts")}:
            if not scripts:
                continue
            cand = Path(scripts) / "streamlink.exe"
            if cand.exists():
                return [str(cand)]
    except Exception:
        pass
    try:
        import streamlink_cli  # noqa: F401

        return [sys.executable, "-m", "streamlink"]
    except Exception:
        return None


def resolve_stream_url(url: str, quality: str = "best") -> str:
    """Devolve a URL direta (m3u8/flv) que o ffmpeg consome."""
    web_url(url)
    sl = streamlink_cmd()
    if sl:
        try:
            proc = run_bounded([*sl, "--stream-url", "--", url, quality], timeout=90)
        except (OSError, subprocess.TimeoutExpired):
            pass
        else:
            out = (proc.stdout or "").strip().splitlines()
            if proc.returncode == 0 and out:
                return web_url(out[-1])

    import yt_dlp

    with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True}) as ydl:
        info = ydl.extract_info(url, download=False)
        if info and info.get("_type") == "playlist":
            info = next((entry for entry in (info.get("entries") or []) if entry), None)
        direct = info.get("url") if info else None
        if not direct:
            raise RuntimeError("nao foi possivel resolver URL do stream")
        return web_url(direct)


def build_capture_cmd(
    ring: RingBuffer,
    url: str | None = None,
    source: str | None = None,
    headers: dict[str, str] | None = None,
    realtime: bool = True,
) -> list[str]:
    cmd = [find_exe("ffmpeg"), "-hide_banner", "-nostdin", "-loglevel", "warning"]

    if source:
        # override util para testes: arquivo local ou input lavfi
        if source.startswith(("lavfi:", "testsrc", "color=")):
            spec = source.split("lavfi:", 1)[-1]
            cmd += (["-re"] if realtime else []) + ["-f", "lavfi", "-i", spec]
        else:
            cmd += (["-re"] if realtime else []) + [
                *(["-stream_loop", "-1"] if realtime else []),
                "-i",
                source,
            ]
    else:
        if not url:
            raise ValueError("capture sem url e sem source")
        web_url(url)
        if url.startswith("http") and headers:
            if any("\r" in part or "\n" in part for item in headers.items() for part in item):
                raise ValueError("cabecalho de captura invalido")
            hdr = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
            cmd += ["-headers", hdr]
        cmd += [
            "-protocol_whitelist",
            "http,https,httpproxy,tcp,tls,crypto",
            "-reconnect",
            "1",
            "-reconnect_streamed",
            "1",
            "-reconnect_delay_max",
            "10",
            "-i",
            url,
        ]

    cmd += ring.sink_args()
    return cmd


def _write_capture_log(pipe: IO[bytes], log_path: Path) -> None:
    with pipe, log_path.open("ab") as output:
        while line := pipe.readline(CAPTURE_LINE_LIMIT + 1):
            if len(line) > CAPTURE_LINE_LIMIT:
                while line and not line.endswith(b"\n"):
                    line = pipe.readline(CAPTURE_LINE_LIMIT + 1)
                chunk = b"[capture line omitted]\n"
            else:
                chunk = _LOG_URL.sub(b"[url]", line)
            if output.tell() + len(chunk) > CAPTURE_LOG_LIMIT:
                output.seek(0)
                output.truncate()
            output.write(chunk)
            output.flush()


def capture_process(cmd: list[str], log_path: Path) -> subprocess.Popen[bytes]:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log(f"[capture] ffmpeg iniciado ({log_path.name})")
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.stdout is not None
    threading.Thread(target=_write_capture_log, args=(proc.stdout, log_path), daemon=True).start()
    return proc


def stop_capture(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
