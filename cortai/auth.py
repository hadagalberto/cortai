"""Autenticacao do painel: senha com PBKDF2, sessao assinada, bloqueio por tentativa."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from pipeline.util import replace_text

ITERATIONS = 200_000
SESSION_TTL = 12 * 3600
MAX_FAILS = 5
LOCK_SECONDS = 300


def hash_password(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytes.fromhex(salt), ITERATIONS
    )
    return f"pbkdf2_sha256${ITERATIONS}${salt}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iters, salt, digest = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        calc = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt), int(iters)
        )
        return hmac.compare_digest(calc.hex(), digest)
    except Exception:
        return False


class Auth:
    """Estado de autenticacao persistido em work/panel_auth.json."""

    def __init__(self, path: Path):
        self.path = path
        self.password_hash: str | None = None
        self.secret: str = secrets.token_hex(32)
        self.ttl = SESSION_TTL
        self._fails: dict[str, list[float]] = {}
        self._lock = threading.RLock()
        self._load()

    # -- persistencia ---------------------------------------------------
    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            password_hash = data.get("password_hash")
            secret = data["secret"]
            ttl = int(data.get("ttl") or SESSION_TTL)
            if (
                not isinstance(secret, str) or not re.fullmatch(r"[0-9a-f]{64}", secret) or ttl <= 0
                or (password_hash is not None and not isinstance(password_hash, str))
            ):
                raise ValueError("invalid authentication state")
            self.password_hash, self.secret, self.ttl = password_hash, secret, ttl
        except (AttributeError, KeyError, OSError, TypeError, ValueError) as exc:
            raise ValueError("nao foi possivel ler a autenticacao do painel") from exc

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        replace_text(
            self.path,
            json.dumps(
                {
                    "password_hash": self.password_hash,
                    "secret": self.secret,
                    "ttl": self.ttl,
                },
                indent=2,
            ),
        )

    def set_password(self, password: str) -> None:
        with self._lock:
            old_hash, old_secret = self.password_hash, self.secret
            self.password_hash = hash_password(password)
            self.secret = secrets.token_hex(32)
            try:
                self.save()
            except OSError:
                self.password_hash, self.secret = old_hash, old_secret
                raise

    @property
    def enabled(self) -> bool:
        return bool(self.password_hash)

    # -- sessao ---------------------------------------------------------
    def _sign(self, payload: str) -> str:
        return hmac.new(
            self.secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
        ).hexdigest()

    def issue(self) -> str:
        exp = int(time.time()) + self.ttl
        payload = str(exp)
        return f"{payload}.{self._sign(payload)}"

    def validate(self, token: str | None) -> bool:
        if not token or not re.fullmatch(r"[0-9]{1,20}\.[0-9a-f]{64}", token):
            return False
        payload, _, sig = token.partition(".")
        if not hmac.compare_digest(sig, self._sign(payload)):
            return False
        try:
            return int(payload) > time.time()
        except ValueError:
            return False

    # -- anti forca bruta -----------------------------------------------
    def locked(self, ip: str) -> int:
        """Devolve segundos restantes de bloqueio (0 = liberado)."""
        with self._lock:
            now = time.monotonic()
            hits = [t for t in self._fails.get(ip, []) if now - t < LOCK_SECONDS]
            if hits:
                self._fails[ip] = hits
            else:
                self._fails.pop(ip, None)
            if len(hits) >= MAX_FAILS:
                return int(LOCK_SECONDS - (now - hits[0])) + 1
            return 0

    def record_fail(self, ip: str) -> None:
        with self._lock:
            now = time.monotonic()
            if len(self._fails) >= 1024:
                for addr, hits in list(self._fails.items()):
                    if now - hits[-1] >= LOCK_SECONDS:
                        del self._fails[addr]
            self._fails.setdefault(ip, []).append(now)

    def clear_fails(self, ip: str) -> None:
        with self._lock:
            self._fails.pop(ip, None)

    # -- login ----------------------------------------------------------
    def login(self, ip: str, password: str) -> tuple[bool, str | None]:
        """Devolve (ok, token_ou_msg)."""
        with self._lock:
            wait = self.locked(ip)
            if wait:
                return False, f"muitas tentativas. tente em {wait}s"
            if not self.enabled:
                return False, "senha nao configurada (python cortai.py passwd)"
            if not verify_password(password, self.password_hash or ""):
                self.record_fail(ip)
                return False, "senha incorreta"
            self.clear_fails(ip)
            return True, self.issue()


def config_path(cfg: Any) -> Path:
    return Path(cfg.work_dir) / "panel_auth.json"
