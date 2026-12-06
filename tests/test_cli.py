import json
import runpy
import argparse
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import Mock

from cortai.db import DB
from pipeline import util


def test_public_panel_requires_configured_password(cfg, monkeypatch, capsys):
    source = Path(__file__).resolve().parents[1] / "cortai.py"
    serve = Mock()
    monkeypatch.setattr("cortai.server.serve", serve)
    cmd_serve = runpy.run_path(str(source))["cmd_serve"]
    args = argparse.Namespace(host="0.0.0.0", no_browser=True, secure_cookie=False, port=8787)
    assert cmd_serve(cfg, args) == 1
    assert "PANEL_PASSWORD" in capsys.readouterr().out
    assert not (cfg.work_dir / "panel_auth.json").exists()
    serve.assert_not_called()


def test_cli_publish_reports_pending_or_failed_without_success(cfg, capsys, monkeypatch):
    source = Path(__file__).resolve().parents[1] / "cortai.py"
    cmd_publish = runpy.run_path(str(source))["cmd_publish"]
    monkeypatch.setitem(cmd_publish.__globals__, "db_for", Mock())
    args = argparse.Namespace(clip=1, privacy=None)
    publish = Mock(side_effect=[
        {"state": "queued", "error": "synthetic quota delay"},
        {"state": "done", "url": "https://example.invalid/video"},
    ])
    monkeypatch.setattr("cortai.publish.publish_clip", publish)
    assert cmd_publish(cfg, args) == 1
    assert capsys.readouterr().out.strip() == "synthetic quota delay"
    assert cmd_publish(cfg, args) == 0
    assert "https://example.invalid/video" in capsys.readouterr().out


def test_cli_add_and_stop_use_the_configured_database(
    cfg, tmp_path, monkeypatch, capsys
):
    config = tmp_path / "cli-config.json"
    config.write_text(json.dumps({"work_dir": str(cfg.work_dir)}), encoding="utf-8")
    monkeypatch.setattr(util, "load_dotenv", lambda: None)

    with ExitStack() as opened:

        def open_db(path):
            db = DB(path)
            opened.enter_context(closing(db.conn()))
            return db

        monkeypatch.setattr("cortai.db.DB", open_db)
        source = Path(__file__).resolve().parents[1] / "cortai.py"
        main = runpy.run_path(str(source))["main"]
        args = ["--config", str(config)]
        url = "https://live.example.invalid/Demo/"

        assert main([*args, "add", "--url", url, "--title", "Demo live"]) == 0
        assert "live cadastrada: demo" in capsys.readouterr().out
        assert main([*args, "rm", "demo"]) == 0
        assert "demo parada" in capsys.readouterr().out

        # The CLI derives the slug from the last URL component and stops the same stored row.
        state = open_db(cfg.work_dir / "cortai.db")
        (row,) = state.streams(None)
        assert (row["slug"], row["url"], row["title"], row["status"]) == (
            "demo",
            url,
            "Demo live",
            "stopped",
        )
