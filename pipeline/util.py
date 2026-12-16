from __future__ import annotations

import errno
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import IO, Any

ROOT = Path(__file__).resolve().parent.parent
COMMAND_OUTPUT_LIMIT = 64 * 1024


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def confined_path(root: Path, path: Path) -> Path | None:
    """Resolve a path strictly below a configured directory, including symlinks."""
    try:
        root, path = root.resolve(), path.resolve()
        return path if path != root and path.is_relative_to(root) else None
    except (OSError, RuntimeError, ValueError):
        return None


def load_dotenv(path: Path | None = None) -> None:
    """Carrega .env simples (KEY=value) sem depender de python-dotenv."""
    p = path or (ROOT / ".env")
    if not p.exists():
        return
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip().strip("'\"")
        if key and key not in os.environ:
            os.environ[key] = val


def find_exe(name: str) -> str:
    """Acha ffmpeg/ffprobe mesmo quando o PATH do processo esta desatualizado."""
    found = shutil.which(name)
    if found:
        return found
    local = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        Path(local) / "Microsoft" / "WinGet" / "Links" / f"{name}.exe",
        Path(r"C:\ProgramData\chocolatey\bin") / f"{name}.exe",
        Path("/usr/bin") / name,
        Path("/usr/local/bin") / name,
    ]
    if local:
        packages = Path(local) / "Microsoft" / "WinGet" / "Packages"
        if packages.exists():
            candidates += sorted(packages.glob(f"Gyan.FFmpeg*/**/bin/{name}.exe"))
    for c in candidates:
        if c.exists():
            return str(c)
    raise FileNotFoundError(
        f"{name} nao encontrado. Instale com: winget install Gyan.FFmpeg"
    )


def _read_tail(pipe: IO[bytes], tail: bytearray) -> None:
    with pipe:
        while chunk := pipe.read(8192):
            tail.extend(chunk)
            del tail[:-COMMAND_OUTPUT_LIMIT]


def run_bounded(cmd: Sequence[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
    cmd = [str(c) for c in cmd]
    deadline = time.monotonic() + timeout
    proc = subprocess.Popen(
        cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.stdout is not None and proc.stderr is not None
    stdout, stderr = bytearray(), bytearray()
    readers = [
        threading.Thread(target=_read_tail, args=(pipe, tail), daemon=True)
        for pipe, tail in ((proc.stdout, stdout), (proc.stderr, stderr))
    ]
    try:
        for reader in readers:
            reader.start()
        code = proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        for reader in readers:
            reader.join(timeout=max(0.0, deadline - time.monotonic()))
            if reader.is_alive():
                raise subprocess.TimeoutExpired(cmd, timeout)
    except BaseException:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        raise

    def decode(tail: bytearray) -> str:
        return tail.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")

    return subprocess.CompletedProcess(cmd, code, decode(stdout), decode(stderr))


def run(cmd: Sequence[str], quiet: bool = True, *, timeout: float = 300) -> str:
    proc = run_bounded(cmd, timeout=timeout)
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-25:]
        raise RuntimeError(
            f"comando falhou ({proc.returncode}): {' '.join(proc.args[:4])} ...\n"
            + "\n".join(tail)
        )
    if not quiet and proc.stderr:
        log(proc.stderr)
    return proc.stdout


def load_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    # utf-8-sig: aceita arquivo salvo no Notepad (com BOM)
    return json.loads(path.read_text(encoding="utf-8-sig"))


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def write_concat_list(destination: Path, files: Sequence[Path]) -> None:
    entries = []
    for file in files:
        path = file.resolve().as_posix()
        if "\r" in path or "\n" in path:
            raise ValueError("caminho invalido para concat")
        entries.append("file '" + path.replace("'", r"'\''") + "'\n")
    destination.write_text("".join(entries), encoding="utf-8")


def replace_text(path: Path, text: str, *, bind_mount: bool = False) -> None:
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="\n", dir=path.parent,
        prefix=f".{path.name}.", delete=False,
    ) as output:
        temp = Path(output.name)
        try:
            output.write(text)
            output.close()
            try:
                temp.replace(path)
            except OSError as exc:
                if not bind_mount or exc.errno != errno.EBUSY:
                    raise
                # A single-file bind mount cannot be replaced by rename.
                path.write_text(text, encoding="utf-8", newline="\n")
        finally:
            output.close()
            temp.unlink(missing_ok=True)


def hhmmss(seconds: float) -> str:
    seconds = max(0.0, seconds)
    h, rem = divmod(int(seconds), 3600)
    m, s = divmod(rem, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:d}:{s:02d}"


def clip_tag(seconds: float) -> str:
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}-{m:02d}-{s:02d}"
