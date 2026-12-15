"""Private history backup: integrity guard, manifest comparison, restore selection, missing-token
fallback, snapshot retention, token hygiene. The "private repo" is a local bare git repo."""
import gzip
import json
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from sniper import backup as bk
from sniper.db import DB, HISTORY_TABLES

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 15, 19, 0, tzinfo=timezone.utc)
TOKEN = "github_pat_TESTONLY0123456789abcdefghijklmnopqrstuvwxyz"


def make_db(path, n=3, ts=None):
    ts = ts or NOW.timestamp()
    db = DB(path)
    for i in range(n):
        db.upsert_listing({"item_id": f"v1|{i}|0", "title": f"2025 Prizm Cam Ward RC Silver #{i}",
                           "url": f"https://www.ebay.com/itm/{i}", "kind": "bin", "price": 10.0 + i,
                           "shipping": 1.0, "ship_known": True, "card_key": f"k{i}"}, ts - 100 * i)
        db.add_score(f"v1|{i}|0", ts - 100 * i, {"score": 70 + i, "tier": "investigate", "market_value": 40.0})
        db.add_alert({"item_id": f"v1|{i}|0", "kind": "deal", "tier": "investigate", "score": 70 + i,
                      "price": 10.0 + i, "title": f"Card {i}", "url": f"https://www.ebay.com/itm/{i}"}, ts - 100 * i)
        db.add_comps(f"k{i}", "active_ask", "active_ask",
                     [{"price": 30.0 + i, "title": "comp", "url": f"https://www.ebay.com/itm/c{i}"}], ts)
    db.add_run(ts, calls=1)
    db.close()
    return path


def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def remote(tmp_path):
    """A bare 'private repo' at <base>/owner/data.git with a README on main."""
    base = tmp_path / "remote"
    bare = base / "owner" / "data.git"
    bare.parent.mkdir(parents=True)
    git("init", "-q", "--bare", "-b", "main", str(bare))
    seed = tmp_path / "seed"
    git("init", "-q", "-b", "main", str(seed))
    (seed / "README.md").write_text("private history\n")
    git("add", "README.md", cwd=seed)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init", cwd=seed)
    git("push", "-q", str(bare), "main", cwd=seed)
    return base


def repo_for(remote, tmp_path, name="w"):
    return bk.DataRepo(repo="owner/data", branch="main", token="", workdir=tmp_path / name,
                       base_url=f"file://{remote}")


def remote_files(remote, tmp_path):
    chk = tmp_path / "check"
    shutil.rmtree(chk, ignore_errors=True)
    git("clone", "-q", f"file://{remote}/owner/data.git", str(chk))
    return chk


# ------------------------------------------------------------------ integrity guard
def test_manifest_of_healthy_db(tmp_path):
    m = bk.db_manifest(make_db(tmp_path / "a.db"), NOW)
    assert m["ok"] and m["integrity"] == "ok" and m["schema_version"] == 2
    assert m["counts"] == {"listings": 3, "price_history": 3, "alerts": 3, "comps": 3, "scores": 3,
                           "candidates": 0, "purchases": 0, "grading_submissions": 0, "sales": 0,
                           "telegram_updates": 0}   # ledger tables are guarded too (Phase 1)
    assert len(m["db_sha256"]) == 64 and m["last_run_ts"] == NOW.timestamp()


def test_corrupt_or_incomplete_db_is_refused(tmp_path, remote):
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"SQLite format 3\x00" + b"\x00garbage" * 500)
    assert not bk.db_manifest(bad)["ok"]
    res = bk.backup(bad, repo_for(remote, tmp_path), now=NOW)
    assert res.status == "refused"
    import sqlite3
    partial = tmp_path / "partial.db"
    c = sqlite3.connect(partial)
    c.execute("CREATE TABLE listings (item_id TEXT)")
    c.commit()
    c.close()
    m = bk.db_manifest(partial)
    assert not m["ok"] and any("missing tables" in e for e in m["errors"])


# ------------------------------------------------------------------ manifest comparison
def test_compare_manifests_rules(tmp_path):
    old = bk.db_manifest(make_db(tmp_path / "old.db", n=3), NOW)
    bigger = bk.db_manifest(make_db(tmp_path / "big.db", n=5, ts=NOW.timestamp() + 900), NOW)
    smaller = bk.db_manifest(make_db(tmp_path / "small.db", n=2, ts=NOW.timestamp() + 900), NOW)
    assert bk.compare_manifests(bigger, old) == []
    assert bk.compare_manifests(old, None) == []
    probs = bk.compare_manifests(smaller, old)
    assert probs and any("listings" in p for p in probs)
    # a drop that pruning explains is fine
    explained = json.loads(json.dumps(smaller))
    explained["pruned_totals"] = {t: 1 for t in HISTORY_TABLES}
    assert bk.compare_manifests(explained, old) == []
    # older lineage (pruning totals went back) is refused
    older = json.loads(json.dumps(bigger))
    old2 = json.loads(json.dumps(old))
    old2["pruned_totals"] = {t: 5 for t in HISTORY_TABLES}
    assert any("pruning total went back" in p for p in bk.compare_manifests(older, old2))
    # older last run is refused
    stale = bk.db_manifest(make_db(tmp_path / "stale.db", n=5, ts=NOW.timestamp() - 3600), NOW)
    assert any("older" in p for p in bk.compare_manifests(stale, old))


def test_prune_is_counted_for_the_guard(tmp_path):
    p = make_db(tmp_path / "p.db", n=3, ts=NOW.timestamp() - 200 * 86400)
    before = bk.db_manifest(p, NOW)
    db = DB(p)
    db.add_run(NOW.timestamp(), calls=1)
    removed = db.prune(NOW.timestamp())
    db.close()
    after = bk.db_manifest(p, NOW)
    assert removed["listings"] == 3 and after["counts"]["listings"] == 0
    assert after["pruned_totals"]["listings"] == 3
    assert bk.compare_manifests(after, before) == []   # retention pruning is not data loss


# ------------------------------------------------------------------ restore selection
def test_choose_restore():
    good = {"ok": True, "counts": {"listings": 5}, "pruned_totals": {}, "last_run_ts": 200, "schema_version": 2}
    smaller = {"ok": True, "counts": {"listings": 3}, "pruned_totals": {}, "last_run_ts": 300, "schema_version": 2}
    older = {"ok": True, "counts": {"listings": 6}, "pruned_totals": {}, "last_run_ts": 100, "schema_version": 2}
    assert bk.choose_restore(good, good) == "cache"
    assert bk.choose_restore(good, None) == "cache"
    assert bk.choose_restore(smaller, good) == "remote"     # cache smaller than the snapshot
    assert bk.choose_restore(older, good) == "remote"       # cache older than the snapshot
    assert bk.choose_restore(None, good) == "remote"        # cache expired / redeploy
    assert bk.choose_restore({"ok": False, "errors": ["x"]}, good) == "remote"
    assert bk.choose_restore(None, None) == "fresh"


# ------------------------------------------------------------------ backup end to end
def test_backup_push_layout_and_guard(tmp_path, remote):
    db = make_db(tmp_path / "state.db", n=3)
    res = bk.backup(db, repo_for(remote, tmp_path, "w1"), now=NOW)
    assert res.status == "pushed", res.reason
    chk = remote_files(remote, tmp_path)
    assert (chk / "README.md").exists()
    man = json.loads((chk / "latest" / "manifest.json").read_text())
    assert man["counts"]["listings"] == 3 and man["snapshot_day"] == "2026-12-15"
    assert (chk / "snapshots" / "2026-12-15" / man["file"]).exists()
    assert git("rev-list", "--count", "HEAD", cwd=chk) == "1"     # single commit, repo does not grow
    # unchanged DB: nothing pushed
    assert bk.backup(db, repo_for(remote, tmp_path, "w2"), now=NOW).status == "unchanged"
    # rows lost: refused, remote untouched
    shrunk = make_db(tmp_path / "shrunk.db", n=1, ts=NOW.timestamp() + 900)
    r = bk.backup(shrunk, repo_for(remote, tmp_path, "w3"), now=NOW + timedelta(minutes=15))
    assert r.status == "refused" and "drop" in r.reason
    chk = remote_files(remote, tmp_path)
    assert json.loads((chk / "latest" / "manifest.json").read_text())["counts"]["listings"] == 3
    # explicit rollback may replace it
    r = bk.backup(shrunk, repo_for(remote, tmp_path, "w4"), now=NOW + timedelta(minutes=15), allow_rollback=True)
    assert r.status == "pushed"


def test_gzip_and_daily_retention(tmp_path, remote):
    for d in range(5):
        db = make_db(tmp_path / f"d{d}.db", n=3 + d, ts=NOW.timestamp() + d * 86400)
        r = bk.backup(db, repo_for(remote, tmp_path, f"g{d}"), now=NOW + timedelta(days=d), keep=3, gzip_over_kb=0)
        assert r.status == "pushed", r.reason
    chk = remote_files(remote, tmp_path)
    days = sorted(p.name for p in (chk / "snapshots").iterdir())
    assert days == ["2026-12-17", "2026-12-18", "2026-12-19"]
    man = json.loads((chk / "latest" / "manifest.json").read_text())
    assert man["gzip"] and man["file"] == "deals.db.gz"
    with gzip.open(chk / "latest" / "deals.db.gz") as f:
        assert f.read(16).startswith(b"SQLite format 3")


def test_auto_restore_selection(tmp_path, remote):
    good = make_db(tmp_path / "good.db", n=4)
    assert bk.backup(good, repo_for(remote, tmp_path, "b1"), now=NOW).status == "pushed"
    dest = tmp_path / "state" / "sniper.db"
    # cache gone (expiry / redeploy) -> private snapshot
    res = bk.auto_restore(dest, repo_for(remote, tmp_path, "r1"))
    assert res.source == "remote:latest" and bk.db_manifest(dest)["counts"]["listings"] == 4
    # healthy, newer cache -> cache kept
    newer = make_db(tmp_path / "newer.db", n=5, ts=NOW.timestamp() + 900)
    shutil.copyfile(newer, dest)
    assert bk.auto_restore(dest, repo_for(remote, tmp_path, "r2")).source == "cache"
    assert bk.db_manifest(dest)["counts"]["listings"] == 5
    # stale, smaller cache -> snapshot wins
    stale = make_db(tmp_path / "stale.db", n=2, ts=NOW.timestamp() - 900)
    shutil.copyfile(stale, dest)
    assert bk.auto_restore(dest, repo_for(remote, tmp_path, "r3")).source == "remote:latest"
    # corrupt cache -> moved aside, snapshot restored
    dest.write_bytes(b"not a database at all" * 100)
    assert bk.auto_restore(dest, repo_for(remote, tmp_path, "r4")).source == "remote:latest"
    # explicit date
    res = bk.auto_restore(dest, repo_for(remote, tmp_path, "r5"), requested="2026-12-15")
    assert res.source == "snapshot:2026-12-15" and res.rollback
    res = bk.auto_restore(dest, repo_for(remote, tmp_path, "r6"), requested="1999-01-01")
    assert not res.rollback and any("no such snapshot" in n for n in res.notes)


def test_tampered_snapshot_is_not_restored(tmp_path, remote):
    assert bk.backup(make_db(tmp_path / "g.db"), repo_for(remote, tmp_path, "b"), now=NOW).status == "pushed"
    w = repo_for(remote, tmp_path, "t")
    d = w.clone()
    (d / "latest" / "deals.db").write_bytes(b"tampered")
    with pytest.raises(bk.BackupError):
        bk.materialize(d / "latest", tmp_path / "x.db")
    assert not (tmp_path / "x.db").exists()


# ------------------------------------------------------------------ token hygiene
def test_token_never_in_url_config_or_errors(tmp_path, remote):
    r = repo_for(remote, tmp_path, "tok")
    r.token = TOKEN
    assert TOKEN not in r.url
    env = r.env()
    assert any(k.startswith("GIT_CONFIG_KEY_") and v.endswith(".extraheader") for k, v in env.items())
    r.clone()   # file:// ignores the header; the point is where the token is NOT
    cfg_text = (r.dir / ".git" / "config").read_text()
    assert TOKEN not in cfg_text and "extraheader" not in cfg_text
    import base64
    b64 = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    assert r.scrub(f"fatal: bad {TOKEN} and {b64}") == "fatal: bad *** and ***"


def test_add_mask_in_actions(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    bk.DataRepo(token=TOKEN, workdir=Path("/tmp/unused")).mask()
    out = capsys.readouterr().out
    assert out.count("::add-mask::") == 2


# ------------------------------------------------------------------ CLIs: missing token, warnings
def _project(tmp_path):
    root = tmp_path / "proj"
    shutil.copytree(ROOT / "config", root / "config")
    (root / "state").mkdir(parents=True)
    return root


class TG:
    sent = []

    def send(self, text):
        TG.sent.append(text)
        return True


def test_missing_token_falls_back_to_cache(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("DATA_REPO_TOKEN", raising=False)
    root = _project(tmp_path)
    make_db(root / "state" / "sniper.db", n=3)
    before = bk.sha256_file(root / "state" / "sniper.db")
    assert bk.main_restore(["auto"], root=root) == 0
    assert bk.sha256_file(root / "state" / "sniper.db") == before
    TG.sent = []
    assert bk.main_backup([], root=root, telegram_factory=TG, now=NOW) == 0
    assert "DATA_REPO_TOKEN is not set" in caplog.text
    assert TG.sent == []                      # no token is a setup choice, not a failure
    assert not (root / "state" / ".integrity_failed").exists()


def test_backup_failure_warns_once_per_day_and_never_raises(tmp_path, monkeypatch, caplog):
    root = _project(tmp_path)
    make_db(root / "state" / "sniper.db", n=3)
    monkeypatch.setenv("DATA_REPO_TOKEN", TOKEN)
    monkeypatch.setenv("DATA_REPO_BASE_URL", f"file://{tmp_path}/nowhere")
    TG.sent = []
    for minute in (0, 15, 30):
        assert bk.main_backup([], root=root, telegram_factory=TG, now=NOW + timedelta(minutes=minute)) == 0
    assert len(TG.sent) == 1 and "history backup problem" in TG.sent[0]
    assert TOKEN not in caplog.text and TOKEN not in TG.sent[0]
    # next day: one more
    bk.main_backup([], root=root, telegram_factory=TG, now=NOW + timedelta(days=1))
    assert len(TG.sent) == 2


def test_corrupt_db_is_flagged_not_cached(tmp_path, monkeypatch):
    monkeypatch.delenv("DATA_REPO_TOKEN", raising=False)
    root = _project(tmp_path)
    (root / "state" / "sniper.db").write_bytes(b"SQLite format 3\x00" + b"\x01junk" * 400)
    TG.sent = []
    assert bk.main_backup([], root=root, telegram_factory=TG, now=NOW) == 0
    assert (root / "state" / ".integrity_failed").exists() and len(TG.sent) == 1


def test_cli_backup_and_restore_round_trip(tmp_path, remote, monkeypatch, capsys):
    root = _project(tmp_path)
    make_db(root / "state" / "sniper.db", n=4)
    monkeypatch.setenv("DATA_REPO_TOKEN", TOKEN)
    monkeypatch.setenv("DATA_REPO", "owner/data")
    monkeypatch.setenv("DATA_REPO_BASE_URL", f"file://{remote}")
    monkeypatch.setenv("SCAN_OUTCOME", "success")
    assert bk.main_backup([], root=root, telegram_factory=TG, now=NOW) == 0
    (root / "state" / "sniper.db").unlink()
    assert bk.main_restore(["list"], root=root) == 0
    assert "latest" in capsys.readouterr().out
    assert bk.main_restore(["restore", "2026-12-15"], root=root) == 0
    assert bk.db_manifest(root / "state" / "sniper.db")["counts"]["listings"] == 4
    assert bk.main_restore(["verify"], root=root) == 0
    # workflow-style explicit rollback sets the flag the backup step honours
    monkeypatch.setenv("RESTORE_SNAPSHOT", "latest")
    assert bk.main_restore(["auto"], root=root) == 0
    assert (root / "state" / ".rollback_restore").exists()
    # a failed scan is never backed up
    monkeypatch.setenv("SCAN_OUTCOME", "failure")
    assert bk.main_backup([], root=root, telegram_factory=TG, now=NOW) == 0


def test_warn_once_per_day(tmp_path):
    sent = []
    st = tmp_path / "s.json"
    assert bk.warn_once_per_day(st, "2026-12-15", lambda t: sent.append(t) or True, "a")
    assert not bk.warn_once_per_day(st, "2026-12-15", lambda t: sent.append(t) or True, "b")
    assert bk.warn_once_per_day(st, "2026-12-16", lambda t: sent.append(t) or True, "c")
    assert sent == ["a", "c"]
