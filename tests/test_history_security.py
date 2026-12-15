"""History keeps what it should, duplicates are blocked by keys, and nothing private leaks
into the public repo, workflow artifacts or logs."""
import re
import sqlite3
import subprocess
from pathlib import Path

import yaml

from sniper.alerts import Telegram
from sniper.db import DB

ROOT = Path(__file__).resolve().parent.parent


def test_unique_keys_block_duplicates_and_history_keeps_details(tmp_path):
    db = DB(tmp_path / "h.db")
    rec = {"item_id": "v1|9|0", "title": "2024 Bowman Chrome Konnor Griffin 1st Auto /99",
           "url": "https://www.ebay.com/itm/9", "kind": "auction", "price": 40.0, "shipping": 2.0,
           "ship_known": True, "card_key": "griffin|bowman chrome|auto|/99"}
    db.upsert_listing(rec, 1000.0)
    db.upsert_listing({**rec, "price": 35.0}, 2000.0)
    db._log_price({**rec, "price": 35.0}, 2000.0)                      # same (item, ts) again
    db.add_score("v1|9|0", 2000.0, {"score": 81, "tier": "strong", "market_value": 90.0})
    db.add_score("v1|9|0", 2000.0, {"score": 81, "tier": "strong", "market_value": 90.0})
    a1 = db.add_alert({"item_id": "v1|9|0", "kind": "deal", "price": 35.0, "title": rec["title"], "url": rec["url"],
                       "score": 81}, 2000.0)
    a2 = db.add_alert({"item_id": "v1|9|0", "kind": "deal", "price": 35.0}, 2000.0)
    db.add_comps("k", "soldcomps", "sold", [{"price": 90.0, "date": "2026-12-01", "url": "u1", "title": "t"}] * 3, 2000.0)
    db.commit()
    c = db.conn
    assert c.execute("SELECT COUNT(*) FROM listings").fetchone()[0] == 1
    assert [tuple(r) for r in c.execute("SELECT ts, price FROM price_history ORDER BY ts")] == [(1000.0, 40.0), (2000.0, 35.0)]
    assert c.execute("SELECT COUNT(*) FROM scores").fetchone()[0] == 1
    assert a1 == a2 and c.execute("SELECT COUNT(*) FROM alerts").fetchone()[0] == 1
    assert c.execute("SELECT COUNT(*) FROM comps").fetchone()[0] == 1
    row = c.execute("SELECT title, url, first_price, price, first_seen, last_seen FROM listings").fetchone()
    assert row["title"].startswith("2024 Bowman") and row["url"].endswith("/9")
    assert (row["first_price"], row["price"], row["first_seen"], row["last_seen"]) == (40.0, 35.0, 1000.0, 2000.0)
    al = c.execute("SELECT title, url, price, score, ts FROM alerts").fetchone()
    assert tuple(al) == (rec["title"], rec["url"], 35.0, 81, 2000.0)
    # a re-alert at a later time (real price drop) is a new, allowed row
    db.add_alert({"item_id": "v1|9|0", "kind": "deal", "price": 30.0}, 3000.0)
    assert c.execute("SELECT COUNT(*) FROM alerts").fetchone()[0] == 2
    db.close()


def test_v1_database_upgrades_and_dedupes(tmp_path):
    p = tmp_path / "v1.db"
    c = sqlite3.connect(p)
    c.executescript("""CREATE TABLE price_history (item_id TEXT, ts REAL, price REAL, shipping REAL, bid_count INTEGER);
                       INSERT INTO price_history VALUES ('a', 1, 5, 0, 0), ('a', 1, 5, 0, 0), ('a', 2, 4, 0, 0);""")
    c.commit()
    c.close()
    db = DB(p)
    assert db.conn.execute("SELECT COUNT(*) FROM price_history").fetchone()[0] == 2
    assert db.get_meta("pruned_total:price_history") == "1" and db.get_meta("schema_version") == "2"
    db.close()


def test_alert_text_never_printed_when_telegram_missing(capsys):
    assert Telegram("", "").send("SECRET DEAL https://www.ebay.com/itm/123") is False
    assert "SECRET DEAL" not in capsys.readouterr().out


def test_workflow_is_private_and_minimal():
    wf = yaml.safe_load((ROOT / ".github" / "workflows" / "scan.yml").read_text())
    text = (ROOT / ".github" / "workflows" / "scan.yml").read_text()
    assert wf["permissions"] == {"contents": "read"}
    assert wf["concurrency"] == {"group": "scan", "cancel-in-progress": False}
    on = wf.get("on", wf.get(True))
    assert "restore_snapshot" in on["workflow_dispatch"]["inputs"]
    steps = wf["jobs"]["scan"]["steps"]
    uses = [s.get("uses", "") for s in steps]
    assert not any("upload-artifact" in u for u in uses)
    assert "origin data" not in text and "git push" not in text and "contents: write" not in text
    assert "secrets.DATA_REPO_TOKEN" in text and "codieshock-rgb/sports-card-sniper-data" in text
    assert steps[0]["with"]["persist-credentials"] is False
    tests_wf = yaml.safe_load((ROOT / ".github" / "workflows" / "tests.yml").read_text())
    assert tests_wf["permissions"] == {"contents": "read"}


def test_gitignore_covers_private_files():
    gi = (ROOT / ".gitignore").read_text().split()
    for pat in ("*.db", "*.db.gz", "data/", ".env", "state/"):
        assert pat in gi


SECRET_PATTERNS = [
    r"ghp_[A-Za-z0-9]{30,}", r"github_pat_[A-Za-z0-9_]{40,}", r"gh[osu]_[A-Za-z0-9]{30,}",
    r"\b\d{8,10}:AA[A-Za-z0-9_-]{30,}",                       # Telegram bot token
    r"v\^1\.1#i\^1#[A-Za-z0-9#^|_-]{20,}",                      # eBay user/app token
    r"(?i)(client_secret|api_key|password)\s*[:=]\s*['\"][A-Za-z0-9/+_-]{16,}['\"]",
    r"-----BEGIN (RSA |EC )?PRIVATE KEY-----",
]


def test_no_secrets_or_databases_in_tracked_files():
    files = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True).stdout.split()
    if not files:
        return   # not a git checkout
    assert not [f for f in files if f.endswith((".db", ".db.gz", ".sqlite")) or f.startswith(("state/", "data/"))]
    hits = []
    for f in files:
        if f == "tests/test_backup.py":   # contains an obviously fake test token
            continue
        try:
            text = (ROOT / f).read_text(errors="ignore")
        except OSError:
            continue
        hits += [f"{f}: {p}" for p in SECRET_PATTERNS if re.search(p, text)]
    assert hits == []
