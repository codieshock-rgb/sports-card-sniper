"""Private history backup and restore.

Deal history (listings, price history, alerts, comps, scores) is private. It is never committed to
the public scanner repo, never uploaded as a workflow artifact and never printed in a log. It lives in
two places:

1. the GitHub Actions cache (fast, but evicted after 7 days unused and lost on a cache purge), and
2. a separate PRIVATE repo (default ``codieshock-rgb/sports-card-sniper-data``, branch ``main``),
   written after every successful scan with the repo secret ``DATA_REPO_TOKEN`` (a fine-grained
   PAT with Contents read/write on that one repo).

Layout of the private repo::

    README.md
    latest/deals.db.gz        (or deals.db when small)
    latest/manifest.json
    snapshots/YYYY-MM-DD/...  one per day (America/Detroit date, the last good backup of that day),
                              newest 30 kept

Every push is a single force-pushed commit (``--force-with-lease``), so the repo stays the size of
its files instead of growing by one database copy every 15 minutes. The dated snapshots are the
rollback history.

Safety rules:

* Nothing is pushed unless ``PRAGMA integrity_check`` is ``ok``, every expected table exists, and no
  history table lost rows compared with the last snapshot's manifest (rows removed by the normal
  retention pruning are counted in ``meta`` and allowed). An explicit restore (``restore_snapshot``)
  is the only thing that may replace the latest snapshot with smaller data.
* The token is passed to git through ``GIT_CONFIG_*`` environment variables as an
  ``http.extraheader``. It is never in a URL, a command line, ``.git/config`` or a log line, and in
  GitHub Actions both the token and its base64 form are registered with ``::add-mask::``.
* A missing token means "cache only" with a clear warning. A failed backup never fails the scan; it
  logs a warning and sends at most one Telegram warning per day.
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from .db import GUARDED_TABLES, HISTORY_TABLES, REQUIRED_TABLES, SCHEMA_VERSION
from .timeutil import iso_date, iso_utc

log = logging.getLogger(__name__)

DEFAULT_REPO = "codieshock-rgb/sports-card-sniper-data"
DEFAULT_BRANCH = "main"
DB_NAME = "deals.db"
MANIFEST = "manifest.json"
TOKEN_ENV = "DATA_REPO_TOKEN"


class BackupError(Exception):
    """A backup/restore step failed. The message is already scrubbed of secrets."""


def in_actions() -> bool:
    return os.environ.get("GITHUB_ACTIONS", "").lower() == "true"


def gh_warning(msg: str) -> None:
    """Log a warning and, in GitHub Actions, also show it as a run annotation."""
    log.warning(msg)
    if in_actions():
        print(f"::warning title=History backup::{msg}", flush=True)


# --------------------------------------------------------------------------- manifests
def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def db_manifest(path: str | Path, now: datetime | None = None) -> dict[str, Any]:
    """Inspect a database file read-only: integrity, tables, row counts, pruning totals, last run."""
    path = Path(path)
    now = now or datetime.now(timezone.utc)
    m: dict[str, Any] = {"ok": False, "errors": [], "created_at": iso_utc(now), "created_ts": now.timestamp()}
    if not path.exists() or path.stat().st_size == 0:
        m["errors"].append("database file missing or empty")
        return m
    m["db_bytes"] = path.stat().st_size
    m["db_sha256"] = sha256_file(path)
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            res = [r[0] for r in conn.execute("PRAGMA integrity_check").fetchall()]
            m["integrity"] = "ok" if res == ["ok"] else "; ".join(res[:5])
            if m["integrity"] != "ok":
                m["errors"].append(f"integrity_check: {m['integrity']}")
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            missing = [t for t in REQUIRED_TABLES if t not in tables]
            if missing:
                m["errors"].append("missing tables: " + ", ".join(missing))
            m["counts"] = {t: int(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
                           for t in GUARDED_TABLES if t in tables}
            meta = dict(conn.execute("SELECT key, value FROM meta").fetchall()) if "meta" in tables else {}
            m["pruned_totals"] = {t: int(meta.get(f"pruned_total:{t}", 0) or 0) for t in HISTORY_TABLES}
            try:
                m["schema_version"] = int(meta.get("schema_version", 0) or 0)
            except ValueError:
                m["schema_version"] = 0
            last = conn.execute("SELECT MAX(ts) FROM runs").fetchone()[0] if "runs" in tables else None
            m["last_run_ts"] = float(last) if last else 0.0
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        m["errors"].append(f"not a readable SQLite database ({exc.__class__.__name__})")
    m["ok"] = not m["errors"]
    return m


def compare_manifests(new: dict, old: dict | None) -> list[str]:
    """Reasons `new` must NOT replace `old` (empty list = safe).

    A history table may only shrink by the rows the retention pruning recorded since `old`;
    the pruning totals, schema version and last run time must not go backwards.
    """
    if not old:
        return []
    problems: list[str] = []
    if not new.get("ok"):
        problems.append("new database failed verification: " + "; ".join(new.get("errors") or ["unknown"]))
        return problems
    if int(new.get("schema_version", 0)) < int(old.get("schema_version", 0)):
        problems.append(f"schema version went back ({old.get('schema_version')} -> {new.get('schema_version')})")
    if float(new.get("last_run_ts") or 0) + 1 < float(old.get("last_run_ts") or 0):
        problems.append("database is older than the last snapshot (last run time went back)")
    oc, nc = old.get("counts") or {}, new.get("counts") or {}
    op, np_ = old.get("pruned_totals") or {}, new.get("pruned_totals") or {}
    for t in GUARDED_TABLES:   # history + ledger (ledger tables are never pruned)
        if t not in oc:
            continue
        pruned_since = int(np_.get(t, 0)) - int(op.get(t, 0))
        if pruned_since < 0:
            problems.append(f"{t}: pruning total went back ({op.get(t, 0)} -> {np_.get(t, 0)}), older database")
            continue
        if t not in nc:
            problems.append(f"{t}: table missing")
        elif nc[t] + pruned_since < oc[t]:
            problems.append(f"{t}: {oc[t]} rows -> {nc[t]} (only {pruned_since} explained by pruning)")
    return problems


def choose_restore(cache_m: dict | None, remote_m: dict | None) -> str:
    """'cache' when the cached DB is present, healthy and not older/smaller than the private
    snapshot; otherwise 'remote' when there is a snapshot; otherwise whatever is usable."""
    cache_ok = bool(cache_m and cache_m.get("ok"))
    remote_ok = bool(remote_m and remote_m.get("ok", True) and remote_m.get("counts") is not None)
    if cache_ok and (not remote_ok or not compare_manifests(cache_m, remote_m)):  # type: ignore[arg-type]
        return "cache"
    if remote_ok:
        return "remote"
    return "cache" if cache_ok else "fresh"


# --------------------------------------------------------------------------- git transport
@dataclass
class DataRepo:
    """Shallow clone of the private data repo, authenticated through an env-only extraheader."""
    repo: str = DEFAULT_REPO
    branch: str = DEFAULT_BRANCH
    token: str = ""
    workdir: Path = field(default_factory=lambda: Path(tempfile.mkdtemp(prefix="sniper-data-")))
    base_url: str = "https://github.com"   # tests point this at a local bare repo
    head: str | None = None

    @property
    def url(self) -> str:
        return f"{self.base_url}/{self.repo}.git"   # never contains the token

    @property
    def dir(self) -> Path:
        return self.workdir / "repo"

    def _auth_value(self) -> str:
        return "AUTHORIZATION: basic " + base64.b64encode(f"x-access-token:{self.token}".encode()).decode()

    def mask(self) -> None:
        if self.token and in_actions():
            print(f"::add-mask::{self.token}", flush=True)
            print(f"::add-mask::{base64.b64encode(f'x-access-token:{self.token}'.encode()).decode()}", flush=True)

    def scrub(self, text: str) -> str:
        if not text:
            return ""
        if self.token:
            text = text.replace(self.token, "***")
            text = text.replace(base64.b64encode(f"x-access-token:{self.token}".encode()).decode(), "***")
        return text.strip()[-400:]

    def env(self) -> dict[str, str]:
        e = {k: v for k, v in os.environ.items() if not k.startswith("GIT_CONFIG_")}
        e.update({"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "", "SSH_ASKPASS": "",
                  "GIT_AUTHOR_NAME": "deal-scanner-bot", "GIT_COMMITTER_NAME": "deal-scanner-bot",
                  "GIT_AUTHOR_EMAIL": "deal-scanner-bot@users.noreply.github.com",
                  "GIT_COMMITTER_EMAIL": "deal-scanner-bot@users.noreply.github.com"})
        cfgs: list[tuple[str, str]] = []
        if self.token:   # without a token (local use), the user's own git credentials apply
            cfgs = [("credential.helper", ""), ("core.askPass", ""),
                    (f"http.{self.base_url}/.extraheader", self._auth_value())]
        e["GIT_CONFIG_COUNT"] = str(len(cfgs))
        for i, (k, v) in enumerate(cfgs):
            e[f"GIT_CONFIG_KEY_{i}"], e[f"GIT_CONFIG_VALUE_{i}"] = k, v
        return e

    def git(self, *args: str, cwd: Path | None = None, check: bool = True) -> str:
        p = subprocess.run(["git", *args], cwd=str(cwd or self.dir), env=self.env(),
                           capture_output=True, text=True, timeout=180)
        if check and p.returncode != 0:
            raise BackupError(f"git {args[0]} failed: {self.scrub(p.stderr) or p.returncode}")
        return p.stdout.strip()

    def clone(self) -> Path:
        if (self.dir / ".git").exists():
            return self.dir
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.git("clone", "--quiet", "--depth", "1", "--single-branch", "--branch", self.branch,
                 self.url, str(self.dir), cwd=self.workdir)
        self.head = self.git("rev-parse", "HEAD")
        return self.dir

    def push_tree(self, message: str) -> None:
        """Commit the working tree as ONE parentless commit and force-push it (with lease)."""
        self.git("add", "-A")
        tree = self.git("write-tree")
        commit = self.git("commit-tree", tree, "-m", message)
        lease = f"--force-with-lease=refs/heads/{self.branch}:{self.head}" if self.head else "--force"
        self.git("push", "--quiet", lease, "origin", f"{commit}:refs/heads/{self.branch}")
        self.git("reset", "--quiet", "--soft", commit)
        self.head = commit


# --------------------------------------------------------------------------- snapshot files
def _gzip_to(src: Path, dst: Path) -> None:
    with open(src, "rb") as fi, open(dst, "wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=9) as fo:
            shutil.copyfileobj(fi, fo)


def consistent_copy(src: Path, dst: Path) -> None:
    """Copy through SQLite's backup API so the copy is a complete, consistent database file."""
    dst.unlink(missing_ok=True)
    s = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    d = sqlite3.connect(str(dst))
    try:
        s.backup(d)
    finally:
        d.close()
        s.close()


def list_snapshots(repo_dir: Path) -> list[dict]:
    """Snapshots in the clone, newest first: [{'name': 'latest'|'YYYY-MM-DD', 'path', 'manifest'}]."""
    out = []
    cands = [repo_dir / "latest"] + sorted((repo_dir / "snapshots").glob("*"), reverse=True)
    for d in cands:
        mp = d / MANIFEST
        if not mp.is_file():
            continue
        try:
            man = json.loads(mp.read_text())
        except ValueError:
            man = {"ok": False, "errors": ["manifest unreadable"]}
        out.append({"name": d.name, "path": d, "manifest": man})
    return out


def materialize(snap_dir: Path, dest: Path) -> dict:
    """Decompress + verify a snapshot (sha256 of the stored file and the database, integrity, tables)
    and atomically move it to `dest`. Returns the verified manifest; raises BackupError."""
    try:
        man = json.loads((snap_dir / MANIFEST).read_text())
    except (OSError, ValueError) as exc:
        raise BackupError(f"{snap_dir.name}: manifest unreadable ({exc.__class__.__name__})")
    f = snap_dir / man.get("file", DB_NAME)
    if not f.is_file():
        raise BackupError(f"{snap_dir.name}: {f.name} missing")
    if man.get("file_sha256") and sha256_file(f) != man["file_sha256"]:
        raise BackupError(f"{snap_dir.name}: stored file checksum mismatch")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".restore-tmp")
    if f.suffix == ".gz":
        with gzip.open(f, "rb") as fi, open(tmp, "wb") as fo:
            shutil.copyfileobj(fi, fo)
    else:
        shutil.copyfile(f, tmp)
    if man.get("db_sha256") and sha256_file(tmp) != man["db_sha256"]:
        tmp.unlink(missing_ok=True)
        raise BackupError(f"{snap_dir.name}: database checksum mismatch")
    check = db_manifest(tmp)
    if not check["ok"]:
        tmp.unlink(missing_ok=True)
        raise BackupError(f"{snap_dir.name}: " + "; ".join(check["errors"]))
    for side in ("-journal", "-wal", "-shm"):
        Path(str(dest) + side).unlink(missing_ok=True)
    os.replace(tmp, dest)
    return man


def write_snapshot(db_path: Path, repo_dir: Path, *, now: datetime, day: date, keep: int = 30,
                   gzip_over_kb: int = 512, max_file_mb: float = 95) -> dict:
    """Write latest/ and snapshots/<day>/ into the clone and prune old days. Returns the manifest."""
    work = Path(tempfile.mkdtemp(prefix="sniper-snap-"))
    try:
        copy = work / DB_NAME
        consistent_copy(db_path, copy)
        man = db_manifest(copy, now)
        if not man["ok"]:
            raise BackupError("database copy failed verification: " + "; ".join(man["errors"]))
        if copy.stat().st_size > gzip_over_kb * 1024:
            stored = work / (DB_NAME + ".gz")
            _gzip_to(copy, stored)
        else:
            stored = copy
        if stored.stat().st_size > max_file_mb * 1024 * 1024:
            raise BackupError(f"snapshot is {stored.stat().st_size / 1e6:.0f} MB, over the {max_file_mb} MB limit; "
                              "lower history.retention_days")
        man.update({"file": stored.name, "file_sha256": sha256_file(stored), "file_bytes": stored.stat().st_size,
                    "gzip": stored.suffix == ".gz", "snapshot_day": iso_date(day),
                    "code_schema_version": SCHEMA_VERSION})
        for target in (repo_dir / "latest", repo_dir / "snapshots" / iso_date(day)):
            if target.exists():
                shutil.rmtree(target)
            target.mkdir(parents=True)
            shutil.copyfile(stored, target / stored.name)
            (target / MANIFEST).write_text(json.dumps(man, indent=2, sort_keys=True) + "\n")
        days = sorted(p for p in (repo_dir / "snapshots").iterdir() if p.is_dir())
        for old in days[:-keep] if keep > 0 else []:
            shutil.rmtree(old)
        return man
    finally:
        shutil.rmtree(work, ignore_errors=True)


# --------------------------------------------------------------------------- high level
@dataclass
class BackupResult:
    status: str            # pushed | unchanged | refused | failed | skipped
    reason: str = ""
    manifest: dict | None = None


def backup(db_path: Path, repo: DataRepo, *, now: datetime, tz: str = "America/Detroit", keep: int = 30,
           gzip_over_kb: int = 512, max_file_mb: float = 95, allow_rollback: bool = False) -> BackupResult:
    local = db_manifest(db_path, now)
    if not local["ok"]:
        return BackupResult("refused", "database failed verification: " + "; ".join(local["errors"]), local)
    try:
        d = repo.clone()
        prev = next((s["manifest"] for s in list_snapshots(d) if s["name"] == "latest"), None)
        if prev and not allow_rollback:
            problems = compare_manifests(local, prev)
            if problems:
                return BackupResult("refused", "row counts would drop vs the last snapshot: " + "; ".join(problems), local)
        if prev and prev.get("db_sha256"):
            probe = Path(tempfile.mkdtemp(prefix="sniper-probe-")) / DB_NAME
            try:
                consistent_copy(db_path, probe)          # same bytes write_snapshot would store
                if sha256_file(probe) == prev["db_sha256"]:
                    return BackupResult("unchanged", "", prev)
            finally:
                shutil.rmtree(probe.parent, ignore_errors=True)
        day = now.astimezone(ZoneInfo(tz)).date()
        man = write_snapshot(db_path, d, now=now, day=day, keep=keep, gzip_over_kb=gzip_over_kb,
                             max_file_mb=max_file_mb)
        counts = ", ".join(f"{k}={v}" for k, v in (man.get("counts") or {}).items())
        repo.push_tree(f"History snapshot {iso_utc(now)} ({counts})")
        return BackupResult("pushed", "", man)
    except BackupError as exc:
        return BackupResult("failed", repo.scrub(str(exc)))
    except (OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        return BackupResult("failed", repo.scrub(f"{exc.__class__.__name__}: {exc}"))


@dataclass
class RestoreResult:
    source: str            # cache | remote:<name> | snapshot:<name> | fresh
    notes: list[str] = field(default_factory=list)
    rollback: bool = False


def auto_restore(db_path: Path, repo: DataRepo | None, *, requested: str = "") -> RestoreResult:
    """Run-start restore. `requested` ('latest' or 'YYYY-MM-DD') forces that snapshot."""
    notes: list[str] = []
    cache_m = db_manifest(db_path) if db_path.exists() else None
    if cache_m is not None and not cache_m["ok"]:
        notes.append("cached database failed verification (" + "; ".join(cache_m["errors"]) + "); ignoring it")
        bad = db_path.with_name(db_path.name + ".corrupt")
        os.replace(db_path, bad)
        cache_m = None
    if repo is None:
        if requested:
            notes.append(f"restore_snapshot={requested} ignored: {TOKEN_ENV} is not set")
        return RestoreResult("cache" if cache_m else "fresh", notes)
    try:
        d = repo.clone()
    except BackupError as exc:
        notes.append(f"private backup unreachable ({repo.scrub(str(exc))}); using the cache")
        return RestoreResult("cache" if cache_m else "fresh", notes)
    snaps = list_snapshots(d)
    if requested:
        want = "latest" if requested.strip().lower() == "latest" else requested.strip()
        match = [s for s in snaps if s["name"] == want]
        if not match:
            notes.append(f"restore_snapshot={requested}: no such snapshot (have: "
                         + ", ".join(s["name"] for s in snaps[:8]) + ")")
        else:
            try:
                materialize(match[0]["path"], db_path)
                return RestoreResult(f"snapshot:{want}", notes, rollback=True)
            except BackupError as exc:
                notes.append(f"restore_snapshot={requested} failed verification: {exc}")
        notes.append("falling back to the normal restore")
    latest = next((s for s in snaps if s["name"] == "latest"), None)
    pick = choose_restore(cache_m, latest["manifest"] if latest else None)
    if pick == "cache":
        return RestoreResult("cache", notes)
    # remote is newer / larger (or there is no cache): newest snapshot that verifies wins
    for s in snaps:
        if cache_m and compare_manifests(cache_m, s["manifest"]) == []:
            notes.append(f"snapshot {s['name']} is not newer than the cache; keeping the cache")
            return RestoreResult("cache", notes)
        try:
            materialize(s["path"], db_path)
            return RestoreResult(f"remote:{s['name']}", notes)
        except BackupError as exc:
            notes.append(f"snapshot {s['name']} skipped: {exc}")
    return RestoreResult("cache" if cache_m else "fresh", notes)


def warn_once_per_day(state_path: Path, today: str, send: Callable[[str], bool], text: str) -> bool:
    """Send `text` unless a warning already went out on `today`. Returns True if sent."""
    try:
        st = json.loads(state_path.read_text())
    except (OSError, ValueError):
        st = {}
    if st.get("last_warning_day") == today:
        return False
    ok = False
    try:
        ok = bool(send(text))
    except Exception as exc:  # never let a warning crash anything
        log.warning("backup warning not delivered (%s)", exc.__class__.__name__)
    if ok:
        st["last_warning_day"] = today
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(st))
    return ok


# --------------------------------------------------------------------------- CLIs
STATE_DIR = Path("state")
DB_FILE = STATE_DIR / "sniper.db"
ROLLBACK_FLAG = STATE_DIR / ".rollback_restore"
INTEGRITY_FAILED_FLAG = STATE_DIR / ".integrity_failed"
WARN_STATE = STATE_DIR / "backup_state.json"


def _settings(root: Path) -> tuple[dict, str, str]:
    """(history.backup settings, timezone, alert header)."""
    from .config import Config
    cfg = Config.load(root / "config" / "settings.yaml", root / "config" / "watchlist.yaml")
    return ((cfg.get("history.backup", {}) or {}), str(cfg.get("timezone", "America/Detroit")),
            str(cfg.get("alert_header", "JUICED")))


def repo_from_env(bcfg: dict, *, require_token: bool = True) -> DataRepo | None:
    token = os.environ.get(TOKEN_ENV, "").strip()
    if not token and require_token:
        return None
    r = DataRepo(repo=os.environ.get("DATA_REPO", "") or bcfg.get("repo", DEFAULT_REPO),
                 branch=bcfg.get("branch", DEFAULT_BRANCH), token=token,
                 base_url=os.environ.get("DATA_REPO_BASE_URL", "https://github.com"))
    r.mask()
    return r


def _setup_logging() -> None:
    import sys
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        stream=sys.stdout)


def main_restore(argv: list[str] | None = None, root: Path | None = None) -> int:
    """tools/restore_history.py: auto | list | restore [latest|YYYY-MM-DD] | verify [path]"""
    import argparse
    ap = argparse.ArgumentParser(description="Restore / inspect the private deal-history backup")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("auto", help="workflow: pick the newest good DB (cache vs private backup)")
    sub.add_parser("list", help="list snapshots in the private backup repo")
    r = sub.add_parser("restore", help="restore 'latest' or a date (YYYY-MM-DD) into --db")
    r.add_argument("which", nargs="?", default="latest")
    v = sub.add_parser("verify", help="integrity-check a database file")
    v.add_argument("path", nargs="?", default=None)
    for p_ in (r, v, sub.choices["auto"]):
        p_.add_argument("--db", default=None, help="database path (default state/sniper.db)")
    args = ap.parse_args(argv)
    _setup_logging()
    root = root or Path.cwd()
    bcfg, _tz, _hdr = _settings(root)
    db_path = Path(getattr(args, "db", None) or (root / DB_FILE))

    if args.cmd == "verify":
        m = db_manifest(Path(args.path) if args.path else db_path)
        print(json.dumps({k: m.get(k) for k in ("ok", "errors", "integrity", "schema_version", "counts",
                                                  "pruned_totals", "db_bytes")}, indent=2))
        return 0 if m["ok"] else 1

    if args.cmd == "auto":
        try:
            (root / ROLLBACK_FLAG).unlink(missing_ok=True)
            repo = repo_from_env(bcfg)
            if repo is None:
                gh_warning(f"{TOKEN_ENV} is not set: deal history is kept in the Actions cache only (no private "
                           "backup). Add the repo secret to enable backups.")
            res = auto_restore(db_path, repo, requested=os.environ.get("RESTORE_SNAPSHOT", "").strip())
            for n in res.notes:
                gh_warning(n)
            if res.rollback:
                (root / ROLLBACK_FLAG).write_text(res.source)
            log.info("history restored from: %s", res.source)
        except Exception as exc:   # never block the scan
            gh_warning(f"history restore step failed ({exc.__class__.__name__}); continuing with what is on disk")
        return 0

    repo = repo_from_env(bcfg, require_token=False)
    assert repo is not None
    repo.clone()
    snaps = list_snapshots(repo.dir)
    if args.cmd == "list":
        if not snaps:
            print("no snapshots yet")
        for sn in snaps:
            m = sn["manifest"]
            print(f"{sn['name']:<11} {m.get('created_at', '?'):<26} {m.get('file_bytes', 0) / 1024:>8.0f} KB  "
                  + " ".join(f"{k}={v}" for k, v in (m.get("counts") or {}).items()))
        return 0
    want = args.which.strip().lower() if args.which.strip().lower() == "latest" else args.which.strip()
    match = [sn for sn in snaps if sn["name"] == want]
    if not match:
        print(f"no snapshot named {want}; have: " + ", ".join(sn["name"] for sn in snaps))
        return 1
    if db_path.exists():
        keep = db_path.with_name(db_path.name + f".before-restore-{int(datetime.now().timestamp())}")
        shutil.copyfile(db_path, keep)
        print(f"current database saved as {keep}")
    try:
        man = materialize(match[0]["path"], db_path)
    except BackupError as exc:
        print(f"restore failed: {exc}")
        return 1
    print(f"restored {want} -> {db_path} (verified: integrity ok, sha256 ok; "
          + ", ".join(f"{k}={v}" for k, v in (man.get("counts") or {}).items()) + ")")
    return 0


def main_backup(argv: list[str] | None = None, root: Path | None = None,
                telegram_factory: Callable[[], Any] | None = None, now: datetime | None = None) -> int:
    """tools/backup_history.py: verify the DB, then push it to the private repo. Always exits 0."""
    _setup_logging()
    root = root or Path.cwd()
    now = now or datetime.now(timezone.utc)
    bcfg, tz, header = _settings(root)
    db_path = root / DB_FILE
    (root / INTEGRITY_FAILED_FLAG).unlink(missing_ok=True)

    def tg_send(text: str) -> bool:
        if telegram_factory is not None:
            return bool(telegram_factory().send(text))
        from .alerts import Telegram
        tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN", ""), os.environ.get("TELEGRAM_CHAT_ID", "")
        return bool(tok and chat and Telegram(tok, chat).send(text))

    def problem(msg: str) -> None:
        gh_warning(msg)
        today = iso_date(now.astimezone(ZoneInfo(tz)).date())
        warn_once_per_day(root / WARN_STATE, today, tg_send,
                          f"⚠️ {header} · history backup problem\n{msg[:300]}\n"
                          "Scanning keeps running. (At most one of these per day.)")

    try:
        if not db_path.exists():
            log.info("no database to back up")
            return 0
        local = db_manifest(db_path, now)
        if not local["ok"]:
            (root / INTEGRITY_FAILED_FLAG).write_text("; ".join(local["errors"]))
            problem("database failed its integrity check, so it was NOT saved to the cache or the private "
                    "backup: " + "; ".join(local["errors"]))
            return 0
        outcome = os.environ.get("SCAN_OUTCOME", "success")
        if outcome != "success":
            log.info("scan step outcome is %s; private backup skipped for this run", outcome)
            return 0
        repo = repo_from_env(bcfg)
        if repo is None:
            gh_warning(f"{TOKEN_ENV} is not set: private history backup skipped (Actions cache only).")
            return 0
        rollback = (root / ROLLBACK_FLAG).exists()
        res = backup(db_path, repo, now=now, tz=tz, keep=int(bcfg.get("keep_daily_snapshots", 30)),
                     gzip_over_kb=int(bcfg.get("gzip_over_kb", 512)),
                     max_file_mb=float(bcfg.get("max_file_mb", 95)), allow_rollback=rollback)
        if res.status == "pushed":
            log.info("history backed up to the private repo%s", " (after an explicit restore)" if rollback else "")
        elif res.status == "unchanged":
            log.info("history unchanged since the last private snapshot")
        else:
            problem(f"private backup {res.status}: {res.reason}")
        (root / ROLLBACK_FLAG).unlink(missing_ok=True)
    except Exception as exc:   # a backup must never fail the scan
        problem(f"private backup crashed ({exc.__class__.__name__})")
    return 0
