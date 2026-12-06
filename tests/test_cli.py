import json
import runpy
from contextlib import ExitStack, closing
from pathlib import Path

from cortai.db import DB
from pipeline import util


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
