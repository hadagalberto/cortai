#!/usr/bin/env python
"""CLI do sistema de cortes para lives.

  python cortai.py add --url https://www.twitch.tv/canal
  python cortai.py run
  python cortai.py clips
  python cortai.py doctor
  python cortai.py selftest
"""

from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from pipeline.config import Config
from pipeline.util import ROOT, find_exe, load_dotenv, log, run as run_cmd

from cortai.db import DB
from cortai.streams import detect_platform, make_slug


def db_for(cfg: Config) -> DB:
    path = cfg.work_dir / "cortai.db"
    legacy = cfg.work_dir / "lives.db"
    if legacy.exists() and not path.exists():
        # migra o banco do nome antigo sem perder historico
        for suffix in ("", "-wal", "-shm"):
            src = Path(str(legacy) + suffix)
            if src.exists():
                src.replace(Path(str(path) + suffix))
        print("banco migrado: lives.db -> cortai.db")
    return DB(path)


def cmd_add(cfg: Config, args: argparse.Namespace) -> int:
    from cortai.streams import add

    db = db_for(cfg)
    platform = args.platform or detect_platform(args.url.strip())
    slug = args.slug or make_slug(args.url.strip(), platform)
    try:
        slug, sid = add(db, args.url, platform, args.title or "", slug)
    except ValueError as exc:
        print(f"erro: {exc}")
        return 1
    print(f"live cadastrada: {slug} (id {sid}, {platform})")
    return 0


def cmd_rm(cfg: Config, args: argparse.Namespace) -> int:
    db = db_for(cfg)
    if not db.stop_stream(args.slug):
        log(f"erro: live '{args.slug}' nao cadastrada. Confira com 'python cortai.py list'.")
        return 1
    print(f"{args.slug} parada")
    return 0


def cmd_list(cfg: Config, args: argparse.Namespace) -> int:
    from cortai.supervisor import status

    status(cfg, db_for(cfg))
    return 0


def cmd_run(cfg: Config, args: argparse.Namespace) -> int:
    from cortai.supervisor import run

    return run(
        cfg,
        db_for(cfg),
        only=args.only,
        source=args.source,
        once=args.once,
        minutes=args.minutes,
    )


def cmd_clips(cfg: Config, args: argparse.Namespace) -> int:
    db = db_for(cfg)
    rows = db.clips(limit=args.limit)
    if not rows:
        print("nenhum clipe ainda")
        return 0
    for r in rows:
        ts = time.strftime("%d/%m %H:%M:%S", time.localtime(r["created_at"]))
        print(f"[{r['id']:>3}] {ts}  score {r['score'] or 0:>4}  {r['title'] or '-'}")
        print(f"      {r['path']}")
    return 0


def cmd_doctor(cfg: Config, args: argparse.Namespace) -> int:
    from cortai.asr import ASR
    from cortai.capture import streamlink_cmd

    ok = True

    def check(label: str, good: bool, hint: str = "", *, optional: bool = False) -> None:
        nonlocal ok
        mark = "OK" if good else "AVISO" if optional else "FAIL"
        ok = ok and (good or optional)
        print(f"  [{mark}] {label}" + (f"  -> {hint}" if not good and hint else ""))

    print("binarios:")
    for exe in ("ffmpeg", "ffprobe"):
        try:
            path = find_exe(exe)
            check(exe, True)
            print(f"         {path}")
        except FileNotFoundError as exc:
            check(exe, False, str(exc))
            continue
        if exe == "ffmpeg":
            try:
                details = run_cmd([path, "-hide_banner", "-h", "filter=ass"], timeout=10)
                has_ass = any(line.strip() == "Filter ass" for line in details.splitlines())
                check("FFmpeg com libass", has_ass, "instale uma build com o filtro ass")
            except (OSError, RuntimeError, subprocess.TimeoutExpired):
                check("FFmpeg com libass", False, "nao foi possivel listar os filtros")

    check("streamlink (opcional, mas melhor p/ twitch)", streamlink_cmd() is not None,
          "python -m pip install streamlink", optional=True)
    try:
        import yt_dlp  # noqa: F401

        check("yt-dlp", True)
    except Exception:
        check("yt-dlp", False, "pip install yt-dlp")
    try:
        import chat_downloader  # noqa: F401

        check("chat-downloader (sinal de chat)", True)
    except Exception:
        check("chat-downloader", False, "python -m pip install chat-downloader", optional=True)
    try:
        import cv2  # noqa: F401

        from cortai.facecam import ensure_model

        model = ensure_model()
        check(f"facecam: opencv {cv2.__version__} + YuNet", bool(model),
              "sem modelo a deteccao local de facecam fica desligada", optional=True)
    except Exception:
        check("facecam: opencv-python-headless", False, "python -m pip install opencv-python-headless",
              optional=True)

    print("chaves:")
    check("OPENROUTER_API_KEY (juiz)", bool(os.environ.get("OPENROUTER_API_KEY")))
    asr = ASR(cfg["asr"])
    check("ASR: " + (" -> ".join(asr.chain) or "nenhum backend disponivel"), bool(asr),
          "confira asr.chain e as chaves dos provedores em .env")

    print("config:")
    providers = cfg["llm"].get("providers") or []
    check(f"providers configurados ({len(providers)})", bool(providers))
    for p in providers:
        key = bool(os.environ.get(p.get("key_env", "")))
        print(f"         {p['name']}: {p['model']} [{p['key_env']} {'ok' if key else 'vazio'}]")
    free = shutil.disk_usage(ROOT).free / 1e9
    need = float(cfg["live"]["buffer_seconds"]) * 0.5 / 60 * (cfg["live"].get("max_streams", 5))
    check(f"disco livre {free:.0f} GB", free > 5, "buffer de varias lives enche rapido")
    print(f"  [info] buffer ~{need:.0f} GB estimado para as lives configuradas")

    print("\npronto" if ok else "\nresolva os FAIL acima")
    return 0 if ok else 1


def cmd_selftest(cfg: Config, args: argparse.Namespace) -> int:
    """E2E sem internet: gera video sintetico, segmenta, detecta e corta."""
    from cortai import capture as cap
    from cortai.ring import RingBuffer
    from cortai.worker import process_cycle

    base = cfg.work_dir / "_selftest"
    if base.exists():
        shutil.rmtree(base)
    base.mkdir(parents=True)

    src = base / "source.mp4"
    log("[selftest] gerando video sintetico (40s, 2 explosioes de audio)")
    try:
        run_cmd([
            find_exe("ffmpeg"),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=1280x720:rate=30",
            "-f",
            "lavfi",
            "-i",
            "aevalsrc='0.02*random(0)+(0.9*random(0)+0.6*sin(2*PI*300*t))*"
            "(between(t,14,19)+between(t,28,34))':s=48000:d=40",
            "-t",
            "40",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-g",
            "60",
            "-keyint_min",
            "60",
            "-sc_threshold",
            "0",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(src),
        ])
    except RuntimeError as exc:
        log(f"erro: selftest nao conseguiu gerar o video sintetico. Confira 'python cortai.py doctor'. {exc}")
        return 1

    ring = RingBuffer(base / "ring", keep_seconds=120, segment_seconds=4)
    log("[selftest] segmentando (buffer circular)")
    proc = cap.capture_process(
        cap.build_capture_cmd(ring, source=str(src), realtime=False),
        base / "capture.log",
    )
    try:
        proc.wait(timeout=180)
    except KeyboardInterrupt:
        cap.stop_capture(proc)
        raise
    except subprocess.TimeoutExpired:
        cap.stop_capture(proc)
        print("FAIL: captura excedeu o tempo limite")
        return 1
    segs = ring.segments()
    log(f"[selftest] {len(segs)} segmentos, {ring.buffer_seconds():.0f}s no buffer")
    if len(segs) < 4:
        print("FAIL: buffer nao gerou segmentos suficientes")
        return 1

    test_cfg = Config(
        {
            **cfg.data,
            "live": {**cfg["live"], "window_s": 32, "cycle_s": 8, "min_buffer_s": 20},
            "classify": {**cfg["classify"], "jev": {"enabled": False}},
            "moments": {
                **cfg["moments"],
                "pre_roll_s": 6,
                "post_roll_s": 8,
                "min_clip_s": 8,
                "max_clip_s": 30,
                "min_sep_s": 10,
                "peak_z": 0.9,
            },
            "branding": {**cfg["branding"], "logo": "", "handle": "@canal_teste"},
        }
    )

    log("[selftest] rodando um ciclo (sem LLM/ASR: heuristica + legenda sintetica)")
    stub = {
        "text": "cara olha isso nao e possivel que aconteceu de novo eu nao acredito",
        "segments": [
            {"start": 0.4, "end": 3.2, "text": "cara olha isso nao e possivel", "words": []},
            {"start": 3.3, "end": 6.8, "text": "que aconteceu de novo", "words": []},
            {"start": 7.0, "end": 10.4, "text": "eu nao acredito nisso", "words": []},
        ],
        "language": "pt",
    }
    try:
        clips = process_cycle(
            ring=ring, work_dir=base / "cycle", cfg=test_cfg, router=None, asr=None,
            out_dir=base / "out", slug="selftest", force_keep=True, min_score=0.0,
            transcript_stub=stub,
        )
    except RuntimeError as exc:
        log(f"erro: selftest nao conseguiu processar o video sintetico: {exc}")
        return 1

    if not clips:
        print("FAIL: nenhum clipe gerado")
        return 1

    for c in clips:
        p = Path(c["path"])
        size_mb = p.stat().st_size / 1e6 if p.exists() else 0
        print(f"OK clipe: {p.name}  {size_mb:.1f} MB  score {c['score']}")
        print(f"   {p}")
    print("selftest passou")
    return 0


def cmd_serve(cfg: Config, args: argparse.Namespace) -> int:
    """Painel web local (ou na VPS, com senha)."""
    from cortai.auth import Auth, config_path
    from cortai.server import serve

    auth = Auth(config_path(cfg))
    seed = os.environ.get("PANEL_PASSWORD")
    if seed and not auth.enabled:
        if len(seed) < 8:
            print("PANEL_PASSWORD curta: minimo 8 caracteres")
            return 1
        auth.set_password(seed)
        print("senha do painel definida a partir de PANEL_PASSWORD")

    public = args.host not in ("127.0.0.1", "localhost", "::1")
    if public and not auth.enabled:
        print("defina PANEL_PASSWORD ou rode 'python cortai.py passwd' antes de expor o painel")
        return 1

    if public and not args.secure_cookie:
        print("aviso: sem TLS, a senha trafega em texto claro na rede.")
        print("       use um proxy com HTTPS na frente (nginx/caddy) e --secure-cookie")
    db = db_for(cfg)
    try:
        serve(
            cfg, db, port=args.port, open_browser=not args.no_browser, host=args.host,
            auth=auth, cookie_secure=args.secure_cookie,
        )
    except OSError as exc:
        log(f"erro: nao foi possivel iniciar o painel em {args.host}:{args.port}: {exc}. "
            "Confira --host ou escolha outra --port.")
        return 1
    return 0


def cmd_youtube(cfg: Config, args: argparse.Namespace) -> int:
    """Configura a publicacao no YouTube (OAuth2)."""
    import json as _json

    from cortai import publish_youtube as yt

    if args.action == "status":
        print(_json.dumps(yt.status(), indent=2, ensure_ascii=False))
        return 0
    try:
        result = yt.authorize(port=args.port)
    except Exception as exc:
        print(f"erro: {exc}")
        return 1
    print(f"autorizado. token salvo em {result['token_path']}")
    print("para usar no servidor, copie esse arquivo para o mesmo caminho la.")
    return 0


def cmd_queue(cfg: Config, args: argparse.Namespace) -> int:
    """Mostra/processa a fila de publicacao."""
    import json as _json

    from cortai.publish import run_queue

    db = db_for(cfg)
    if args.drain:
        # drenar e "publica agora": tambem antecipa o que estava esperando o intervalo
        db.conn().execute(
            "UPDATE publish_queue SET next_try=? WHERE state='queued' AND (error IS NULL OR error='')",
            (time.time(),),
        )
        results = run_queue(db, cfg, limit=args.limit, force=True)
        print(_json.dumps(results, indent=2, ensure_ascii=False))
        return int(any(not result["ok"] for result in results))
    rows = db.conn().execute(
        "SELECT id, clip_id, state, attempts, next_try, publish_at, error"
        " FROM publish_queue ORDER BY id DESC LIMIT 20"
    ).fetchall()
    if not rows:
        print("fila vazia")
        return 0
    import time as _t

    for r in rows:
        when = _t.strftime("%d/%m %H:%M", _t.localtime(r["next_try"]))
        print(f"#{r['id']} clipe {r['clip_id']} {r['state']:<10} tent {r['attempts']} prox {when}"
              + (f" | {r['error'][:50]}" if r["error"] else ""))
    return 0


def cmd_purge(cfg: Config, args: argparse.Namespace) -> int:
    """Aplica a retencao: apaga clipes antigos, orfaos, log e custo."""
    import json as _json

    from cortai.maintenance import purge

    report = purge(cfg, db_for(cfg), dry_run=args.dry_run)
    print(_json.dumps(report, indent=2, ensure_ascii=False))
    if args.dry_run:
        print("\n(simulacao: nada foi apagado; rode sem --dry-run para aplicar)")
    return 0


def cmd_publish(cfg: Config, args: argparse.Namespace) -> int:
    from cortai.publish import publish_clip

    db = db_for(cfg)
    try:
        state = publish_clip(db, cfg.data, args.clip, privacy=args.privacy, background=False, force=True)
    except Exception as exc:
        print(f"erro: {exc}")
        return 1
    if state.get("state") == "done" and state.get("url"):
        print(f"publicado: {state['url']}")
        return 0
    print(state.get("error") or "clipe aguardando publicacao")
    return 1


def cmd_passwd(cfg: Config, args: argparse.Namespace) -> int:
    import getpass

    from cortai.auth import Auth, config_path

    auth = Auth(config_path(cfg))
    try:
        pw = getpass.getpass("nova senha do painel: ")
        if len(pw) < 8:
            print("senha curta: minimo 8 caracteres")
            return 1
        if pw != getpass.getpass("repita: "):
            print("as senhas nao conferem")
            return 1
    except EOFError:
        log("erro: execute passwd em um terminal interativo.")
        return 1
    auth.set_password(pw)
    print(f"senha definida ({auth.path})")
    return 0


def cmd_facecam(cfg: Config, args: argparse.Namespace) -> int:
    """Detecta (ou redetecta) a facecam de uma live, para conferir o enquadramento."""
    from cortai.facecam import FacecamCache, detect
    from cortai.ring import RingBuffer
    from cortai.streams import stream_work

    if args.file:
        window = Path(args.file).expanduser().resolve()
        if not window.is_file():
            print(f"arquivo de video nao encontrado: {window}")
            return 1
    elif not args.slug:
        print("informe o slug da live ou use --file gravacao.mp4")
        return 1
    else:
        work = stream_work(cfg.work_dir, args.slug)
        if work is None:
            print("slug invalido")
            return 1
        ring = RingBuffer(work / "ring", keep_seconds=int(cfg["live"]["buffer_seconds"]))
        window = work / "facecam_probe.mp4"
        if window.exists():
            window.unlink()
        try:
            materialized = ring.materialize(25, window)
        except RuntimeError as exc:
            log(f"erro: nao foi possivel ler o buffer de {args.slug}: {exc}")
            return 1
        if not materialized:
            print(f"sem buffer suficiente para {args.slug} (a live esta rodando?)")
            return 1

    try:
        rect = detect(window, samples=int(cfg["facecam"].get("samples", 20)),
                      pad=float(cfg["facecam"].get("pad", 2.6)))
    except RuntimeError as exc:
        log(f"erro: nao foi possivel analisar o video {window}: {exc}")
        return 1
    if not rect:
        print("nenhuma facecam detectada (rosto nao aparece ou nao esta num canto)")
        return 1

    print(f"facecam: x={rect['x']:.0f} y={rect['y']:.0f} "
          f"lado={rect['w']:.0f}px  confianca={rect['confidence']}")
    if not args.file:
        cache = FacecamCache(cfg.work_dir / args.slug, cfg["facecam"])
        cache.current = rect
        from pipeline.util import save_json

        save_json(cache.path, rect)
        print(f"salvo em {cache.path}")
    return 0


def port_number(value: str) -> int:
    port = int(value)
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError("porta precisa estar entre 0 e 65535 (0 = automatica)")
    return port


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="cortai.py", description=__doc__)
    parser.add_argument("--config", default=None)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_add = sub.add_parser("add", help="cadastra uma live")
    p_add.add_argument("--url", required=True)
    p_add.add_argument("--platform", default=None)
    p_add.add_argument("--slug", default=None)
    p_add.add_argument("--title", default="")

    p_rm = sub.add_parser("rm", help="para uma live")
    p_rm.add_argument("slug")

    sub.add_parser("list", help="lista lives")

    p_run = sub.add_parser("run", help="roda o supervisor")
    p_run.add_argument("--only", default=None)
    p_run.add_argument(
        "--source", default=None, help="override: arquivo/lavfi no lugar do stream"
    )
    p_run.add_argument("--once", action="store_true", help="roda por um ciclo e sai")
    p_run.add_argument("--minutes", type=float, default=None, help="duracao maxima")

    p_clips = sub.add_parser("clips", help="lista clipes gerados")
    p_clips.add_argument("--limit", type=int, default=20)

    sub.add_parser("doctor", help="checa ambiente")
    sub.add_parser("selftest", help="teste E2E offline")

    p_face = sub.add_parser("facecam", help="detecta a facecam de uma live")
    p_face.add_argument("slug", nargs="?", default=None)
    p_face.add_argument("--file", default=None, help="video local em vez do buffer")

    p_serve = sub.add_parser("serve", help="painel web para acompanhar")
    p_serve.add_argument("--port", type=port_number, default=8787)
    p_serve.add_argument("--host", default="127.0.0.1", help="0.0.0.0 para expor na rede")
    p_serve.add_argument("--secure-cookie", action="store_true", help="use atras de HTTPS")
    p_serve.add_argument("--no-browser", action="store_true")

    sub.add_parser("passwd", help="define a senha do painel")

    p_yt = sub.add_parser("youtube", help="configura publicacao no YouTube")
    p_yt.add_argument("action", choices=["auth", "status"])
    p_yt.add_argument("--port", type=port_number, default=0, help="porta do retorno do OAuth")

    p_pub = sub.add_parser("publish", help="envia um clipe para o YouTube")
    p_pub.add_argument("--clip", type=int, required=True)
    p_pub.add_argument("--privacy", default=None, choices=["public", "unlisted", "private"])

    p_purge = sub.add_parser("purge", help="apaga clipes antigos e limpa o banco")
    p_purge.add_argument("--dry-run", action="store_true", help="so mostra o que sairia")

    p_queue = sub.add_parser("queue", help="fila de publicacao")
    p_queue.add_argument("--drain", action="store_true", help="processa os vencidos agora")
    p_queue.add_argument("--limit", type=int, default=10)

    args = parser.parse_args(argv)
    config_path = Path(args.config) if args.config else ROOT / "config.json"
    try:
        load_dotenv()
    except (OSError, ValueError) as exc:
        log(f"erro ao ler .env: {exc}")
        return 1
    try:
        if args.config and not config_path.is_file():
            raise ValueError("arquivo nao encontrado")
        cfg = Config.load(config_path)
    except (OSError, TypeError, ValueError, RecursionError) as exc:
        log(f"erro na configuracao {config_path}: {exc}")
        return 1

    handlers = {
        "add": cmd_add,
        "rm": cmd_rm,
        "list": cmd_list,
        "run": cmd_run,
        "clips": cmd_clips,
        "doctor": cmd_doctor,
        "selftest": cmd_selftest,
        "facecam": cmd_facecam,
        "serve": cmd_serve,
        "passwd": cmd_passwd,
        "youtube": cmd_youtube,
        "publish": cmd_publish,
        "purge": cmd_purge,
        "queue": cmd_queue,
    }
    try:
        return handlers[args.cmd](cfg, args)
    except KeyboardInterrupt:
        log(f"{args.cmd}: operacao cancelada")
        return 130
    except (OSError, sqlite3.Error, subprocess.TimeoutExpired, ValueError) as exc:
        log(f"erro em {args.cmd}: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
