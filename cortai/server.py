"""Painel web local (stdlib only). `python cortai.py serve` e abre o navegador."""

from __future__ import annotations

import json
import math
import os
import re
import socket
import threading
import webbrowser
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, unquote, urlsplit

from pipeline.config import Config, DEFAULTS
from pipeline.render import validate_size
from pipeline.util import confined_path, log, replace_text

from .dashboard import snapshot
from .db import DB

from .pages_home import HOME_PAGE as PAGE


LOGIN_PAGE = r"""<!doctype html>
<html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>cortai — entrar</title>
<style>
:root{--bg:#0b0c0f;--card:#14161b;--line:#23262e;--fg:#e8eaed;--dim:#8b929e;--acc:#ffd400;--bad:#ff5c5c}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--bg);color:var(--fg);
font:14px/1.5 ui-sans-serif,system-ui,Segoe UI,Roboto,sans-serif}
form{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:28px;width:min(92vw,340px)}
h1{margin:0 0 4px;font-size:16px;font-weight:600}
h1 b{color:var(--acc)}
p{margin:0 0 18px;color:var(--dim);font-size:12px}
input{width:100%;padding:11px 13px;border-radius:9px;border:1px solid var(--line);background:#0f1116;color:var(--fg);font-size:14px}
input:focus{outline:none;border-color:#3a3f4b}
button{margin-top:12px;width:100%;padding:11px;border-radius:9px;border:1px solid #2f3540;background:#1b1e25;color:var(--fg);font-weight:600;cursor:pointer}
button:hover{border-color:#4a515f}
.err{margin-top:12px;color:var(--bad);font-size:12px}
</style></head><body>
<form method="post" action="/login">
  <h1>cortai <b>·</b> cortes</h1>
  <p>Painel privado</p>
  <input type="password" name="password" placeholder="Senha" autofocus autocomplete="current-password">
  <button type="submit">Entrar</button>
  {erro}
</form></body></html>"""


def _decode_body(body: bytes) -> str:
    """Decodifica o corpo do POST tolerando clientes que nao usam UTF-8.

    PowerShell 5.1 e curl lendo arquivo ANSI mandam acento em cp1252; sem isso
    o json.loads estoura "'utf-8' codec can't decode byte" e vira 400 sem sentido.
    """
    raw = body or b""
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    for enc in ("utf-8", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def _json_body(body: bytes) -> Any:
    """Le o corpo como JSON, com mensagem de erro que diz o que aconteceu."""
    text = _decode_body(body).strip()
    if not text:
        return {}
    try:
        payload = json.loads(text)
    except RecursionError as exc:
        raise ValueError("JSON aninhado demais") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"JSON inválido: {exc.msg} (linha {exc.lineno}, coluna {exc.colno})"
        ) from exc
    if not isinstance(payload, dict):
        raise ValueError(f"o corpo precisa ser um objeto JSON (veio {type(payload).__name__})")
    # RFC 8259 excludes infinities, NaN and non-interoperable lone surrogates.
    json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    return payload


def _deep_merge(base: dict, override: dict) -> dict:
    import copy

    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


LIMITS: dict[str, tuple[float, float]] = {
    "live.window_s": (30, 180),
    "live.cycle_s": (5, 60),
    "live.buffer_seconds": (120, 1800),
    "live.min_buffer_s": (20, 300),
    "moments.peak_z": (0.3, 4.0),
    "moments.min_sep_s": (5, 300),
    "moments.context_pre_s": (2, 60),
    "moments.context_post_s": (5, 90),
    "moments.min_clip_s": (5, 60),
    "moments.max_clip_s": (10, 90),
    "classify.min_score": (0, 10),
    "classify.frames": (1, 10),
    "render.fps": (15, 60),
    "render.crf": (14, 32),
    "render.karaoke_size": (40, 140),
    "render.karaoke_words": (1, 6),
    "render.karaoke_margin_v": (40, 700),
    "render.hook_size": (40, 160),
    "render.blur_sigma": (0, 60),
    "render.pip_scale": (0.15, 0.6),
    "render.pip_offset_y": (0, 1200),
    "branding.logo_width": (60, 600),
    "publish.auto_min_score": (0, 10),
    "publish.max_per_day": (0, 100),
    "publish.min_gap_minutes": (0, 1440),
    "maintenance.clip_retention_days": (1, 3650),
    "maintenance.keep_unpublished_days": (0, 3650),
    "maintenance.db_retention_days": (7, 3650),
    "maintenance.run_every_hours": (1, 168),
}


def _validate_config_shape(data: dict, defaults: dict) -> None:
    for key, value in data.items():
        expected = defaults.get(key)
        if isinstance(expected, dict):
            if not isinstance(value, dict):
                raise ValueError(f"{key} precisa ser um objeto")
            _validate_config_shape(value, expected)
        elif isinstance(expected, list) and not isinstance(value, list):
            raise ValueError(f"{key} precisa ser uma lista")


def _sanitize_config(data: dict) -> dict:
    """Evita config que quebra o pipeline (numero fora de faixa, enum invalido)."""
    for path, (lo, hi) in LIMITS.items():
        keys = path.split(".")
        node: dict | None = data
        for key in keys[:-1]:
            node = node.get(key) if isinstance(node, dict) else None
            if not isinstance(node, dict):
                break
        if isinstance(node, dict) and keys[-1] in node:
            try:
                value = float(node[keys[-1]])
                if not math.isfinite(value):
                    raise ValueError("numero nao finito")
                node[keys[-1]] = int(value) if value.is_integer() and lo >= 1 else value
                node[keys[-1]] = max(lo, min(hi, node[keys[-1]]))
            except (OverflowError, TypeError, ValueError):
                node[keys[-1]] = lo

    enums = {
        ("render", "mode"): {"pad_blur", "crop"},
        ("render", "pip_position"): {"tl", "tr", "bl", "br"},
        ("branding", "logo_position"): {"tl", "tr", "bl", "br"},
        ("publish", "privacy"): {"public", "unlisted", "private"},
        ("classify", "mode"): {"cascade", "llm", "jev"},
    }
    for (section, key), allowed in enums.items():
        node = data.get(section)
        if isinstance(node, dict) and key in node and (
            not isinstance(node[key], str) or node[key] not in allowed
        ):
            node[key] = sorted(allowed)[0]
    return data


def _cookie(token: str, secure: bool, max_age: int) -> str:
    parts = [
        f"cortai_session={token}",
        "Path=/",
        "HttpOnly",
        "SameSite=Strict",
        f"Max-Age={max_age}",
    ]
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


def _handler(cfg: Any, db: DB, auth: Any = None, cookie_secure: bool = False,
             *, local_port: int | None = None):
    out_dir = cfg.out_dir.resolve()
    config_lock = threading.Lock()

    def config_path() -> Path:
        from pipeline.util import ROOT

        return getattr(cfg, "path", None) or ROOT / "config.json"

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 15

        def log_message(self, *args: Any) -> None:  # silencia o log de cada request
            return

        def _trusted_request(self, *, mutation: bool = False) -> bool:
            hosts = self.headers.get_all("Host", [])
            host = hosts[0].lower() if len(hosts) == 1 else ""
            allowed = bool(host)
            if local_port is not None:
                port = local_port or cast(tuple[str, int], self.server.server_address)[1]
                loopback = {"localhost", "127.0.0.1", "[::1]"}
                allowed = host in {f"{name}:{port}" for name in loopback}
                if port in (80, 443):
                    allowed = allowed or host in loopback
            if mutation:
                origins = self.headers.get_all("Origin", [])
                if origins:
                    try:
                        origin = urlsplit(origins[0])
                        allowed = (
                            allowed and len(origins) == 1 and origin.scheme in ("http", "https")
                            and origin.netloc.lower() == host and not origin.path
                            and not origin.query and not origin.fragment
                        )
                    except ValueError:
                        allowed = False
                allowed = allowed and self.headers.get("Sec-Fetch-Site") != "cross-site"
            if not allowed:
                self.close_connection = True
                self._send(403, b"forbidden", "text/plain")
            return allowed

        def _read_body(self, limit: int = 64 * 1024) -> bytes | None:
            lengths = self.headers.get_all("Content-Length", [])
            raw = lengths[0] if lengths else "0"
            if (
                self.headers.get_all("Transfer-Encoding") or len(lengths) > 1
                or not re.fullmatch(r"[0-9]{1,12}", raw)
            ):
                self.close_connection = True
                self._send(400, b"bad content length", "text/plain")
                return None
            length = int(raw)
            if length > limit:
                self.close_connection = True
                self._send(413, b"request body too large", "text/plain")
                return None
            body = self.rfile.read(length)
            if len(body) != length:
                self.close_connection = True
                self._send(400, b"incomplete body", "text/plain")
                return None
            return body

        # -- helpers de sessao ------------------------------------------
        def _token(self) -> str | None:
            raw = self.headers.get("Cookie") or ""
            for part in raw.split(";"):
                name, _, value = part.strip().partition("=")
                if name == "cortai_session":
                    return value
            return None

        def _authed(self) -> bool:
            if auth is None or not auth.enabled:
                return True  # sem senha configurada: so roda em localhost
            return auth.validate(self._token())

        def _redirect(self, location: str, cookie: str | None = None) -> None:
            self.send_response(302)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            if cookie:
                self.send_header("Set-Cookie", cookie)
            self.end_headers()

        def _send(self, code: int, body: bytes, ctype: str, cache: bool = False) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store" if not cache else "private, max-age=3600")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            if not self._trusted_request() or self._read_body(0) is None:
                return
            path = unquote(self.path.split("?")[0])

            if path == "/login":
                body = LOGIN_PAGE.replace("{erro}", "").encode("utf-8")
                self._send(200, body, "text/html; charset=utf-8")
                return

            if path == "/logout":
                self._redirect("/login", _cookie("", cookie_secure, 0))
                return

            if not self._authed():
                if path.startswith("/api/"):
                    self._send(401, b'{"error":"unauthorized"}', "application/json; charset=utf-8")
                    return
                self._redirect("/login")
                return

            if path in ("/", "/index.html"):
                self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
                return

            if path == "/settings":
                from .pages import SETTINGS_PAGE

                self._send(200, SETTINGS_PAGE.encode("utf-8"), "text/html; charset=utf-8")
                return

            if path == "/api/assets":
                from .assets import list_assets

                body = json.dumps(list_assets(), ensure_ascii=False).encode("utf-8")
                self._send(200, body, "application/json; charset=utf-8")
                return

            if path == "/api/config":
                data = cfg.data
                if parse_qs(self.path.partition("?")[2]).get("editable") == ["1"]:
                    with config_lock:
                        data = Config.load(config_path(), apply_env=False).data
                body = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
                self._send(200, body, "application/json; charset=utf-8")
                return

            if path == "/api/state":
                body = json.dumps(snapshot(cfg, db), ensure_ascii=False).encode("utf-8")
                self._send(200, body, "application/json; charset=utf-8")
                return

            if path == "/media/asset":
                from .assets import MIME_TYPES, media_asset

                qs = parse_qs(self.path.partition("?")[2])
                rel = (qs.get("p") or [""])[0]
                file = media_asset(rel)
                if not file:
                    self._send(404, b"asset not found", "text/plain")
                    return
                self._send_file(file, MIME_TYPES[file.suffix.lower()], cache=True)
                return

            if path.startswith("/media/"):
                self._serve_media(path)
                return

            if path.startswith("/preview/"):
                self._serve_preview(path)
                return

            self._send(404, b"not found", "text/plain")

        def do_POST(self) -> None:  # noqa: N802
            if not self._trusted_request(mutation=True):
                return
            path = unquote(self.path.split("?")[0])
            if path != "/login" and not self._authed():
                self.close_connection = True
                self._send(401, b"unauthorized", "text/plain")
                return
            from .assets import MAX_ENCODED_BYTES

            limit = MAX_ENCODED_BYTES + 4096 if path == "/api/upload" else 64 * 1024
            body = self._read_body(limit)
            if body is None:
                return

            if path == "/login":
                self._handle_login(body)
                return

            if path == "/api/config":
                self._handle_save_config(body)
                return

            if path == "/api/upload":
                from .assets import save_b64

                try:
                    payload = _json_body(body)
                    result = save_b64(
                        str(payload.get("kind") or "bg"),
                        str(payload.get("name") or "arquivo.png"),
                        str(payload.get("data") or ""),
                    )
                except Exception as exc:
                    self._send(400, json.dumps({"ok": False, "error": str(exc)}).encode(),
                               "application/json; charset=utf-8")
                    return
                self._send(200, json.dumps(result).encode(), "application/json; charset=utf-8")
                return

            if path == "/api/preview":
                self._handle_preview(body)
                return

            if path == "/api/purge":
                from .maintenance import purge as run_purge

                try:
                    payload = _json_body(body)
                    dry_run = payload.get("dry_run", False)
                    if not isinstance(dry_run, bool):
                        raise ValueError("dry_run precisa ser booleano")
                except ValueError as exc:
                    self._send(400, json.dumps({"error": str(exc)}).encode(),
                               "application/json; charset=utf-8")
                    return
                try:
                    report = run_purge(cfg, db, dry_run=dry_run)
                    self._send(200, json.dumps(report, ensure_ascii=False).encode(),
                               "application/json; charset=utf-8")
                except Exception as exc:
                    self._send(500, json.dumps({"error": str(exc)}).encode(),
                               "application/json; charset=utf-8")
                return

            mtpl = re.match(r"^/api/templates/([^/]+)$", path)
            if mtpl:
                self._handle_save_template(mtpl.group(1), body)
                return

            mstpl = re.match(r"^/api/streams/([^/]+)/template$", path)
            if mstpl:
                try:
                    payload = _json_body(body)
                    template = payload.get("template")
                    if template is not None and not isinstance(template, str):
                        raise ValueError("template precisa ser texto")
                    db.set_template(mstpl.group(1), template)
                    self._send(200, b'{"ok":true}', "application/json; charset=utf-8")
                except Exception as exc:
                    self._send(400, json.dumps({"ok": False, "error": str(exc)}).encode(),
                               "application/json; charset=utf-8")
                return

            m = re.match(r"^/api/clip/(\d+)/feedback$", path)
            if not m:
                if path == "/api/streams":
                    self._handle_add_stream(body)
                    return
                mstop = re.match(r"^/api/streams/([^/]+)/stop$", path)
                if mstop:
                    slug = mstop.group(1)
                    if not db.stop_stream(slug):
                        self._send(404, b'{"ok":false,"error":"live nao cadastrada"}',
                                   "application/json; charset=utf-8")
                        return
                    body_out = json.dumps({"ok": True, "slug": slug}).encode()
                    self._send(200, body_out, "application/json; charset=utf-8")
                    return
                mpub = re.match(r"^/api/clip/(\d+)/publish$", path)
                if mpub:
                    from .publish import publish_clip

                    try:
                        state = publish_clip(db, cfg, int(mpub.group(1)), force=True)
                        code = 202
                    except Exception as exc:
                        state = {"state": "error", "error": str(exc)}
                        code = 400
                    self._send(code, json.dumps(state).encode(), "application/json; charset=utf-8")
                    return
                self._send(404, b"not found", "text/plain")
                return
            try:
                payload = _json_body(body)
                raw_vote = payload.get("vote")
                if type(raw_vote) not in (int, str) or raw_vote not in (-1, 0, 1, "-1", "0", "1"):
                    raise ValueError("invalid vote")
                vote = int(raw_vote)
                clip_id = int(m.group(1))
                if clip_id > 2**63 - 1:
                    raise ValueError("invalid feedback")
            except (OverflowError, TypeError, ValueError):
                self._send(400, b"bad body", "text/plain")
                return
            ok = db.set_feedback(clip_id, vote)
            stats = db.feedback_stats()
            body = json.dumps({"ok": ok, **stats}).encode("utf-8")
            self._send(200 if ok else 404, body, "application/json; charset=utf-8")

        def _handle_add_stream(self, body: bytes) -> None:
            from .streams import add

            try:
                payload = _json_body(body)
                url = str(payload.get("url") or "").strip()
                title = str(payload.get("title") or "").strip()
                platform = payload.get("platform") or None
                slug, sid = add(db, url, platform, title)
            except ValueError as exc:
                self._send(400, json.dumps({"ok": False, "error": str(exc)}).encode(),
                           "application/json; charset=utf-8")
                return
            except Exception as exc:
                self._send(500, json.dumps({"ok": False, "error": str(exc)}).encode(),
                           "application/json; charset=utf-8")
                return
            out = json.dumps({"ok": True, "slug": slug, "id": sid}).encode()
            self._send(200, out, "application/json; charset=utf-8")

        def do_DELETE(self) -> None:  # noqa: N802
            if not self._trusted_request(mutation=True):
                return
            path = unquote(self.path.split("?")[0])
            if not self._authed():
                self.close_connection = True
                self._send(401, b"unauthorized", "text/plain")
                return
            if self._read_body() is None:
                return
            masset = re.match(r"^/api/assets/([a-z]+)/(.+)$", path)
            if masset:
                from .assets import delete as delete_asset

                try:
                    ok = delete_asset(masset.group(1), masset.group(2))
                except ValueError:
                    ok = False
                self._send(200 if ok else 404, json.dumps({"ok": ok}).encode(),
                           "application/json; charset=utf-8")
                return

            mstream = re.match(r"^/api/streams/([^/]+)$", path)
            if mstream:
                from .streams import remove as remove_stream

                try:
                    report = remove_stream(db, cfg, mstream.group(1))
                except Exception as exc:
                    log(f"[streams] falha ao remover: {exc}")
                    self._send(500, json.dumps({"ok": False, "error": str(exc)}).encode(),
                               "application/json; charset=utf-8")
                    return
                body = json.dumps(report, ensure_ascii=False).encode()
                self._send(200 if report.get("ok") else 404, body,
                           "application/json; charset=utf-8")
                return

            m = re.match(r"^/api/templates/([^/]+)$", path)
            if not m:
                self._send(404, b"not found", "text/plain")
                return
            from pipeline.util import load_json
            from .templates import delete as delete_template

            try:
                name = m.group(1)
                with config_lock:
                    cfg_path = config_path()
                    current = load_json(cfg_path, {}) or {}
                    if not delete_template(current, name):
                        self._send(400, b'{"ok":false,"error":"template default"}',
                                   "application/json; charset=utf-8")
                        return
                    replace_text(cfg_path, json.dumps(current, ensure_ascii=False, indent=2), bind_mount=True)
                    cfg.data = Config.from_file_data(current).data
            except Exception as exc:
                self._send(400, json.dumps({"ok": False, "error": str(exc)}).encode(),
                           "application/json; charset=utf-8")
                return
            self._send(200, b'{"ok":true}', "application/json; charset=utf-8")

        def _handle_save_config(self, body: bytes) -> None:
            from pipeline.util import load_json

            try:
                payload = _json_body(body)
                _validate_config_shape(payload, DEFAULTS)
                with config_lock:
                    path = config_path()
                    current = load_json(path, {}) or {}
                    merged = _sanitize_config(_deep_merge(current, payload))
                    effective = Config.from_file_data(merged).data
                    validate_size(effective["render"])
                    text = json.dumps(merged, ensure_ascii=False, indent=2) + "\n"
                    if path.exists():
                        replace_text(path.with_name(path.name + ".bak"), path.read_text(encoding="utf-8"))
                    replace_text(path, text, bind_mount=True)
                    cfg.data = effective
            except Exception as exc:
                log(f"[config] falha ao salvar: {exc}")
                self._send(400, json.dumps({"ok": False, "error": str(exc)}).encode(),
                           "application/json; charset=utf-8")
                return
            self._send(200, b'{"ok":true}', "application/json; charset=utf-8")

        def _handle_preview(self, body: bytes) -> None:
            from .template_preview import preview_png

            try:
                payload = _json_body(body)
                _validate_config_shape(payload, DEFAULTS)
                if "render" in payload:
                    validate_size({**cfg["render"], **payload["render"]})
                png = preview_png(
                    cfg,
                    str(payload.get("template") or "default"),
                    hook=str(payload.get("hook") or "NAO E POSSIVEL"),
                    layout=str(payload.get("layout") or "pip"),
                    render_override=payload.get("render") or {},
                    branding_override=payload.get("branding") or {},
                    variables=payload.get("variables") or {},
                )
            except (TypeError, ValueError) as exc:
                self._send(400, json.dumps({"error": str(exc)}).encode(), "application/json; charset=utf-8")
                return
            except Exception as exc:
                log(f"[preview] {exc}")
                png = None
            if not png:
                self._send(500, b"preview failed", "text/plain")
                return
            self._send(200, png, "image/png")

        def _handle_save_template(self, name: str, body: bytes) -> None:
            from pipeline.util import load_json
            from .templates import save as save_template

            try:
                payload = _json_body(body)
                _validate_config_shape(payload, DEFAULTS)
                with config_lock:
                    path = config_path()
                    current = load_json(path, {}) or {}
                    effective = Config.from_file_data(current).data
                    saved = effective["templates"].get(name) or {}
                    validate_size({
                        **effective["render"], **(saved.get("render") or {}),
                        **payload.get("render", {}),
                    })
                    save_template(path, current, name, payload)
                    cfg.data = Config.load(path).data
            except Exception as exc:
                self._send(400, json.dumps({"ok": False, "error": str(exc)}).encode(),
                           "application/json; charset=utf-8")
                return
            self._send(200, b'{"ok":true}', "application/json; charset=utf-8")

        def _handle_login(self, body: bytes) -> None:
            from urllib.parse import parse_qs

            try:
                form = parse_qs(body.decode("utf-8", "replace"))
            except Exception:
                self._send(400, b"bad body", "text/plain")
                return
            password = (form.get("password") or [""])[0]
            ip = self.client_address[0] if self.client_address else "?"
            ok, result = auth.login(ip, password) if auth else (False, "auth indisponivel")
            if ok:
                self._redirect("/", _cookie(result, cookie_secure, auth.ttl))
                return
            msg = f'<div class="err">{escape(result or "")}</div>'
            body = LOGIN_PAGE.replace("{erro}", msg).encode("utf-8")
            self._send(200, body, "text/html; charset=utf-8")

        def _serve_preview(self, path: str) -> None:
            from .streams import stream_work

            slug = path.rsplit("/", 1)[-1].removesuffix(".mp4")
            known = {r["slug"] for r in db.streams(None)}
            if slug not in known or not stream_work(cfg.work_dir, slug):
                self._send(404, b"unknown stream", "text/plain")
                return
            from .preview import ensure

            file = ensure(cfg, slug)
            if not file or not file.exists():
                self._send(204, b"", "video/mp4")
                return
            self._send_file(file, "video/mp4")

        def _serve_media(self, path: str) -> None:
            name = path.rsplit("/", 1)[-1]
            stem, _, ext = name.partition(".")
            try:
                clip_id = int(stem)
                if not 0 < clip_id <= 2**63 - 1 or ext not in ("mp4", "jpg"):
                    raise ValueError("invalid clip id")
            except ValueError:
                self._send(400, b"bad id", "text/plain")
                return
            row = db.clip(clip_id)
            if not row or not row["path"]:
                self._send(404, b"clip not found", "text/plain")
                return

            target = Path(row["path"])
            if ext == "jpg":
                target = target.with_suffix(".jpg")
            resolved = confined_path(out_dir, target)
            if not resolved or not resolved.is_file():
                self._send(404, b"file missing", "text/plain")
                return

            ctype = "video/mp4" if ext == "mp4" else "image/jpeg"
            self._send_file(resolved, ctype, cache=True)

        def _send_file(self, file: Path, ctype: str, *, cache: bool = False) -> None:
            try:
                source = file.open("rb")
            except OSError:
                self._send(404, b"file missing", "text/plain")
                return
            with source:
                remaining = os.fstat(source.fileno()).st_size
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(remaining))
                self.send_header("Cache-Control", "private, max-age=3600" if cache else "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Cross-Origin-Resource-Policy", "same-origin")
                self.end_headers()
                while remaining:
                    chunk = source.read(min(remaining, 64 * 1024))
                    if not chunk:
                        self.close_connection = True
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)

    return Handler


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Cliente fechando conexao (reload da pagina, video trocando) nao e erro."""
        return


class _IPv6Server(_Server):
    address_family = socket.AF_INET6


def serve(
    cfg: Any,
    db: DB,
    port: int = 8787,
    open_browser: bool = True,
    host: str = "127.0.0.1",
    auth: Any = None,
    cookie_secure: bool = False,
) -> None:
    loopback = host in ("localhost", "127.0.0.1", "::1")
    if not loopback and (auth is None or not auth.enabled):
        raise ValueError("o painel sem senha precisa escutar em localhost")
    server_cls = _IPv6Server if ":" in host else _Server
    handler = _handler(cfg, db, auth, cookie_secure,
                       local_port=port if loopback and not (auth and auth.enabled) else None)
    httpd = server_cls((host, port), handler)
    shown = "127.0.0.1" if host == "0.0.0.0" else "[::1]" if host == "::" else host
    if ":" in shown and not shown.startswith("["):
        shown = f"[{shown}]"
    url = f"http://{shown}:{httpd.server_address[1]}/"
    if auth is not None and auth.enabled:
        log(f"[painel] {url}  (senha ativa, ctrl+c para sair)")
    else:
        log(f"[painel] {url}  (SEM SENHA — apenas local)")
    if open_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        log("[painel] encerrado")
    finally:
        httpd.server_close()
