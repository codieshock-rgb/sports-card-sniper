"""SQLite history: listings, price changes, comps, pricing cache, scores, alerts, query stats.

One file (state/sniper.db). The GitHub workflow restores it before each run (Actions cache, or the
PRIVATE backup repo when the cache is missing or behind) and saves it after, so history survives
between runs even though every runner starts empty. See sniper/backup.py. History is never
committed to the public scanner repo.

Duplicates are blocked by keys, not just by code: listings by item_id (PRIMARY KEY), price
history and scores by (item_id, ts), alerts by (item_id, kind, ts) (a listing may be re-alerted
on a real price drop, which is a new row with a new ts), comps by (card_key, provider, url,
sold_date, price).

Ledger (Phase 1): candidates (every priced card with the old and the new decision), purchases,
grading_submissions and sales, plus telegram_updates (processed bot commands). Ledger rows are
NEVER pruned, and the backup guard refuses a snapshot that lost any of them. The tables are added
with CREATE TABLE IF NOT EXISTS, so an older database upgrades in place and older code still runs
on a newer database (it simply ignores the extra tables).
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from pathlib import Path
from datetime import datetime, timezone
from typing import Any, Iterable

from .timeutil import iso_date

log = logging.getLogger(__name__)

SCHEMA_VERSION = 2

# Tables whose rows are history. The backup guard refuses to replace a snapshot if any of these
# lost rows that pruning does not explain.
HISTORY_TABLES = ("listings", "price_history", "alerts", "comps", "scores")
REQUIRED_TABLES = HISTORY_TABLES + ("meta", "comps_cache", "query_stats", "api_usage", "runs")
# Ledger tables: never pruned, guarded by the backup like history. Not in REQUIRED_TABLES, so a
# snapshot taken before Phase 1 (without them) still verifies and restores.
LEDGER_TABLES = ("candidates", "purchases", "grading_submissions", "sales", "telegram_updates")
GUARDED_TABLES = HISTORY_TABLES + LEDGER_TABLES

# Retention in days (overridable in settings.yaml -> history.retention_days). Listings are kept as
# long as their price history and scores, so every historical row still has its title and URL.
DEFAULT_RETENTION = {"listings": 45, "price_history": 45, "scores": 45, "comps": 90,
                     "comps_cache_after_expiry": 30, "alerts": 120, "runs": 30, "api_usage": 40}

# Added in schema v2. Each (name, table, columns, dedupe GROUP BY) - duplicates are removed first
# when an older database is upgraded, keeping the earliest row.
UNIQUE_INDEXES = (
    ("ux_price_history", "price_history", "item_id, ts", "item_id, ts"),
    ("ux_scores", "scores", "item_id, ts", "item_id, ts"),
    ("ux_alerts", "alerts", "item_id, kind, ts", "item_id, kind, ts"),
    ("ux_comps", "comps", "card_key, provider, IFNULL(url,''), IFNULL(sold_date,''), IFNULL(price,-1)",
     "card_key, provider, IFNULL(url,''), IFNULL(sold_date,''), IFNULL(price,-1)"),
)
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS listings (
    item_id TEXT PRIMARY KEY, title TEXT, url TEXT, kind TEXT, best_offer INTEGER DEFAULT 0,
    first_seen REAL, last_seen REAL, price REAL, shipping REAL, ship_known INTEGER,
    first_price REAL, bid_count INTEGER, bidders INTEGER, watch_count INTEGER,
    end_time TEXT, created_time TEXT, seller TEXT, seller_fb_pct REAL, seller_fb_score INTEGER,
    status TEXT DEFAULT 'active', final_price REAL, card_key TEXT, player TEXT, id_conf REAL,
    query_id TEXT
);
CREATE TABLE IF NOT EXISTS price_history (
    item_id TEXT, ts REAL, price REAL, shipping REAL, bid_count INTEGER
);
CREATE INDEX IF NOT EXISTS ph_item ON price_history(item_id);
CREATE TABLE IF NOT EXISTS scores (
    item_id TEXT, ts REAL, score INTEGER, tier TEXT, market_value REAL, comp_type TEXT,
    n_comps INTEGER, confidence REAL, net_profit REAL, roi REAL, max_buy REAL
);
CREATE INDEX IF NOT EXISTS sc_item ON scores(item_id);
CREATE TABLE IF NOT EXISTS comps_cache (
    card_key TEXT, provider TEXT, comp_type TEXT, value REAL, n INTEGER, confidence REAL,
    newest_days REAL, details TEXT, fetched_at REAL, expires_at REAL,
    PRIMARY KEY (card_key, provider)
);
CREATE TABLE IF NOT EXISTS comps (
    card_key TEXT, provider TEXT, comp_type TEXT, price REAL, sold_date TEXT, title TEXT,
    url TEXT, fetched_at REAL
);
CREATE INDEX IF NOT EXISTS comps_key ON comps(card_key);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, item_id TEXT, ts REAL, kind TEXT, tier TEXT,
    score INTEGER, price REAL, shipping REAL, max_buy REAL, market_value REAL, comp_type TEXT,
    end_time TEXT, title TEXT, url TEXT, final_price REAL, final_bids INTEGER,
    final_tries INTEGER DEFAULT 0, last_call_sent INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS al_item ON alerts(item_id);
CREATE TABLE IF NOT EXISTS query_stats (
    query_id TEXT, mode TEXT, last_run REAL, runs INTEGER DEFAULT 0, results INTEGER DEFAULT 0,
    candidates INTEGER DEFAULT 0, alerts INTEGER DEFAULT 0, PRIMARY KEY (query_id, mode)
);
CREATE TABLE IF NOT EXISTS api_usage (day TEXT, provider TEXT, calls INTEGER, PRIMARY KEY (day, provider));
CREATE TABLE IF NOT EXISTS runs (
    ts REAL, calls INTEGER, searches INTEGER, listings INTEGER, candidates INTEGER,
    priced INTEGER, alerts INTEGER, notes TEXT
);
-- ledger (never pruned). One candidates row per (item, plan), updated each time it is re-priced.
CREATE TABLE IF NOT EXISTS candidates (
    item_id TEXT, plan TEXT, first_seen REAL, last_seen REAL, times_seen INTEGER DEFAULT 1,
    title TEXT, url TEXT, kind TEXT, card_key TEXT, price REAL, shipping REAL, market_value REAL,
    comp_type TEXT, old_decision TEXT, old_net REAL, old_max_bid REAL, new_decision TEXT, new_reason TEXT,
    new_net REAL, new_roi REAL, new_max_bid REAL, best_net REAL, worst_net REAL, cash_required REAL,
    pct_bankroll REAL, days_to_cash INTEGER, details TEXT, alert_id INTEGER, user_action TEXT,
    user_action_ts REAL, PRIMARY KEY (item_id, plan)
);
CREATE INDEX IF NOT EXISTS cand_seen ON candidates(last_seen);
CREATE TABLE IF NOT EXISTS purchases (
    id INTEGER PRIMARY KEY AUTOINCREMENT, item_id TEXT UNIQUE, ts REAL, price REAL, shipping REAL,
    tax REAL, all_in REAL, plan TEXT, alert_id INTEGER, title TEXT, url TEXT, update_id INTEGER, notes TEXT
);
CREATE TABLE IF NOT EXISTS grading_submissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, item_id TEXT UNIQUE, purchase_id INTEGER, company TEXT,
    tier TEXT, fee REAL, shipping REAL, submitted_ts REAL, graded_ts REAL, grade TEXT, update_id INTEGER
);
CREATE TABLE IF NOT EXISTS sales (
    id INTEGER PRIMARY KEY AUTOINCREMENT, item_id TEXT UNIQUE, purchase_id INTEGER, ts REAL, price REAL,
    buyer_shipping REAL, ebay_fees REAL, outbound REAL, grading REAL, net REAL, graded INTEGER,
    update_id INTEGER
);
CREATE TABLE IF NOT EXISTS telegram_updates (
    update_id INTEGER PRIMARY KEY, ts REAL, command TEXT, result TEXT
);
"""


class DB:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self._migrate()
        if self.get_meta("schema_version") != str(SCHEMA_VERSION):
            self.set_meta("schema_version", str(SCHEMA_VERSION))
        self.conn.commit()

    def _migrate(self) -> None:
        for name, table, cols, group in UNIQUE_INDEXES:
            exists = self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", (name,)).fetchone()
            if exists:
                continue
            removed = self.conn.execute(
                f"DELETE FROM {table} WHERE rowid NOT IN (SELECT MIN(rowid) FROM {table} GROUP BY {group})").rowcount
            if removed:
                log.info("schema upgrade: removed %d duplicate %s rows", removed, table)
                key = f"pruned_total:{table}"   # counted like pruning so the backup guard accepts it
                self.set_meta(key, str(int(self.get_meta(key, "0") or 0) + removed))
            self.conn.execute(f"CREATE UNIQUE INDEX {name} ON {table}({cols})")

    # ------------------------------------------------------------------ meta
    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                          (key, value))

    # ------------------------------------------------------------------ listings
    def get_listing(self, item_id: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM listings WHERE item_id=?", (item_id,)).fetchone()

    def upsert_listing(self, rec: dict[str, Any], now: float) -> sqlite3.Row | None:
        """Insert or update a listing. Returns the PREVIOUS row (None if new). Logs price changes."""
        prev = self.get_listing(rec["item_id"])
        if prev is None:
            self.conn.execute(
                """INSERT INTO listings(item_id,title,url,kind,best_offer,first_seen,last_seen,price,shipping,
                   ship_known,first_price,bid_count,bidders,watch_count,end_time,created_time,seller,seller_fb_pct,
                   seller_fb_score,status,card_key,player,id_conf,query_id)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (rec["item_id"], rec.get("title"), rec.get("url"), rec.get("kind"), int(bool(rec.get("best_offer"))),
                 now, now, rec.get("price"), rec.get("shipping"), int(bool(rec.get("ship_known"))), rec.get("price"),
                 rec.get("bid_count"), rec.get("bidders"), rec.get("watch_count"), rec.get("end_time"),
                 rec.get("created_time"), rec.get("seller"), rec.get("seller_fb_pct"), rec.get("seller_fb_score"),
                 "active", rec.get("card_key"), rec.get("player"), rec.get("id_conf"), rec.get("query_id")))
            self._log_price(rec, now)
        else:
            changed = (prev["price"] != rec.get("price") or prev["bid_count"] != rec.get("bid_count"))
            self.conn.execute(
                """UPDATE listings SET title=?, last_seen=?, price=?, shipping=?, ship_known=?, bid_count=?,
                   bidders=COALESCE(?, bidders), watch_count=COALESCE(?, watch_count), end_time=?, best_offer=?,
                   card_key=?, player=?, id_conf=? WHERE item_id=?""",
                (rec.get("title"), now, rec.get("price"), rec.get("shipping"), int(bool(rec.get("ship_known"))),
                 rec.get("bid_count"), rec.get("bidders"), rec.get("watch_count"), rec.get("end_time"),
                 int(bool(rec.get("best_offer"))), rec.get("card_key"), rec.get("player"), rec.get("id_conf"),
                 rec["item_id"]))
            if changed:
                self._log_price(rec, now)
        return prev

    def _log_price(self, rec: dict, now: float) -> None:
        self.conn.execute("INSERT OR IGNORE INTO price_history(item_id,ts,price,shipping,bid_count) VALUES(?,?,?,?,?)",
                          (rec["item_id"], now, rec.get("price"), rec.get("shipping"), rec.get("bid_count")))

    def set_listing_status(self, item_id: str, status: str, final_price: float | None = None) -> None:
        self.conn.execute("UPDATE listings SET status=?, final_price=COALESCE(?, final_price) WHERE item_id=?",
                          (status, final_price, item_id))

    def update_bidders(self, item_id: str, bidders: int | None) -> None:
        if bidders is not None:
            self.conn.execute("UPDATE listings SET bidders=? WHERE item_id=?", (bidders, item_id))

    # ------------------------------------------------------------------ pricing cache
    def cache_get(self, card_key: str, provider: str, now: float) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM comps_cache WHERE card_key=? AND provider=? AND expires_at>?",
            (card_key, provider, now)).fetchone()

    def cache_put(self, card_key: str, provider: str, comp_type: str, value: float | None, n: int,
                  confidence: float, newest_days: float | None, details: dict, now: float, ttl_hours: float) -> None:
        self.conn.execute(
            """INSERT INTO comps_cache(card_key,provider,comp_type,value,n,confidence,newest_days,details,fetched_at,expires_at)
               VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(card_key,provider) DO UPDATE SET comp_type=excluded.comp_type,
               value=excluded.value, n=excluded.n, confidence=excluded.confidence, newest_days=excluded.newest_days,
               details=excluded.details, fetched_at=excluded.fetched_at, expires_at=excluded.expires_at""",
            (card_key, provider, comp_type, value, n, confidence, newest_days, json.dumps(details), now,
             now + ttl_hours * 3600))

    def add_comps(self, card_key: str, provider: str, comp_type: str, rows: Iterable[dict], now: float) -> None:
        self.conn.executemany(
            "INSERT OR IGNORE INTO comps(card_key,provider,comp_type,price,sold_date,title,url,fetched_at) VALUES(?,?,?,?,?,?,?,?)",
            [(card_key, provider, comp_type, r.get("price"), r.get("date"), (r.get("title") or "")[:200],
              r.get("url"), now) for r in rows])

    def last_known_value(self, card_key: str) -> sqlite3.Row | None:
        """Most recent expired-or-not cache row with a value (used as a 'cached historical estimate')."""
        return self.conn.execute(
            "SELECT * FROM comps_cache WHERE card_key=? AND value IS NOT NULL ORDER BY "
            "CASE comp_type WHEN 'sold' THEN 0 ELSE 1 END, fetched_at DESC LIMIT 1", (card_key,)).fetchone()

    # ------------------------------------------------------------------ scores
    def add_score(self, item_id: str, now: float, s: dict) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO scores(item_id,ts,score,tier,market_value,comp_type,n_comps,confidence,net_profit,roi,max_buy) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (item_id, now, s.get("score"), s.get("tier"), s.get("market_value"), s.get("comp_type"),
             s.get("n_comps"), s.get("confidence"), s.get("net_profit"), s.get("roi"), s.get("max_buy")))

    # ------------------------------------------------------------------ alerts
    def last_alert(self, item_id: str, kinds: tuple[str, ...] = ("deal", "grade", "lot", "sleeper", "legacy")) -> sqlite3.Row | None:
        q = f"SELECT * FROM alerts WHERE item_id=? AND kind IN ({','.join('?' * len(kinds))}) ORDER BY ts DESC LIMIT 1"
        return self.conn.execute(q, (item_id, *kinds)).fetchone()

    def add_alert(self, rec: dict, now: float) -> int:
        cur = self.conn.execute(
            """INSERT OR IGNORE INTO alerts(item_id,ts,kind,tier,score,price,shipping,max_buy,market_value,comp_type,end_time,title,url)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (rec.get("item_id"), now, rec["kind"], rec.get("tier"), rec.get("score"), rec.get("price"),
             rec.get("shipping"), rec.get("max_buy"), rec.get("market_value"), rec.get("comp_type"),
             rec.get("end_time"), (rec.get("title") or "")[:200], rec.get("url")))
        if cur.rowcount == 0:   # same (item, kind, ts) already stored: return the existing row
            row = self.conn.execute("SELECT id FROM alerts WHERE item_id IS ? AND kind=? AND ts=?",
                                    (rec.get("item_id"), rec["kind"], now)).fetchone()
            return int(row[0])
        return int(cur.lastrowid)

    def alerts_since(self, ts: float, kinds: tuple[str, ...] | None = None) -> list[sqlite3.Row]:
        if kinds:
            q = f"SELECT * FROM alerts WHERE ts>=? AND kind IN ({','.join('?' * len(kinds))}) ORDER BY ts"
            return self.conn.execute(q, (ts, *kinds)).fetchall()
        return self.conn.execute("SELECT * FROM alerts WHERE ts>=? ORDER BY ts", (ts,)).fetchall()

    def count_alerts_since(self, ts: float, kinds: tuple[str, ...]) -> int:
        q = f"SELECT COUNT(*) FROM alerts WHERE ts>=? AND kind IN ({','.join('?' * len(kinds))})"
        return int(self.conn.execute(q, (ts, *kinds)).fetchone()[0])

    def open_auction_alerts(self) -> list[sqlite3.Row]:
        """Alerted auctions that still need a last call or a final price."""
        return self.conn.execute(
            """SELECT * FROM alerts WHERE kind IN ('deal','grade','legacy') AND end_time IS NOT NULL
               AND end_time != '' AND (last_call_sent=0 OR (final_price IS NULL AND final_tries<3))
               ORDER BY end_time""").fetchall()

    def mark_last_call(self, alert_id: int) -> None:
        self.conn.execute("UPDATE alerts SET last_call_sent=1 WHERE id=?", (alert_id,))

    def set_final(self, alert_id: int, price: float | None, bids: int | None) -> None:
        self.conn.execute("UPDATE alerts SET final_tries=final_tries+1, final_price=COALESCE(?, final_price), "
                          "final_bids=COALESCE(?, final_bids) WHERE id=?", (price, bids, alert_id))

    # ------------------------------------------------------------------ query stats
    def query_stats(self) -> dict[tuple[str, str], sqlite3.Row]:
        return {(r["query_id"], r["mode"]): r for r in self.conn.execute("SELECT * FROM query_stats")}

    def record_query(self, query_id: str, mode: str, now: float, results: int, candidates: int) -> None:
        self.conn.execute(
            """INSERT INTO query_stats(query_id,mode,last_run,runs,results,candidates,alerts) VALUES(?,?,?,1,?,?,0)
               ON CONFLICT(query_id,mode) DO UPDATE SET last_run=excluded.last_run, runs=runs+1,
               results=results+excluded.results, candidates=candidates+excluded.candidates""",
            (query_id, mode, now, results, candidates))

    def credit_query_alert(self, query_id: str | None, mode: str | None) -> None:
        if query_id and mode:
            self.conn.execute("UPDATE query_stats SET alerts=alerts+1 WHERE query_id=? AND mode=?", (query_id, mode))

    # ------------------------------------------------------------------ api usage
    def add_usage(self, day: str, provider: str, calls: int) -> None:
        self.conn.execute(
            "INSERT INTO api_usage(day,provider,calls) VALUES(?,?,?) ON CONFLICT(day,provider) DO UPDATE SET calls=calls+excluded.calls",
            (day, provider, calls))

    def usage(self, day_prefix: str, provider: str) -> int:
        row = self.conn.execute("SELECT COALESCE(SUM(calls),0) FROM api_usage WHERE day LIKE ? AND provider=?",
                                (day_prefix + "%", provider)).fetchone()
        return int(row[0])

    def add_run(self, now: float, **kw: Any) -> None:
        self.conn.execute("INSERT INTO runs(ts,calls,searches,listings,candidates,priced,alerts,notes) VALUES(?,?,?,?,?,?,?,?)",
                          (now, kw.get("calls"), kw.get("searches"), kw.get("listings"), kw.get("candidates"),
                           kw.get("priced"), kw.get("alerts"), kw.get("notes")))

    def last_run_ts(self) -> float | None:
        row = self.conn.execute("SELECT MAX(ts) FROM runs").fetchone()
        return row[0] if row and row[0] else None

    # ------------------------------------------------------------------ ledger (never pruned)
    def upsert_candidate(self, rec: dict[str, Any], now: float) -> None:
        """One row per (item, plan). Re-pricing the same listing updates it and bumps times_seen;
        a /skip the user already sent (user_action) is kept."""
        cols = ("title", "url", "kind", "card_key", "price", "shipping", "market_value", "comp_type",
                "old_decision", "old_net", "old_max_bid", "new_decision", "new_reason", "new_net", "new_roi",
                "new_max_bid", "best_net", "worst_net", "cash_required", "pct_bankroll", "days_to_cash", "details")
        vals = [rec.get(c) if c != "details" else json.dumps(rec.get("details") or {}) for c in cols]
        if rec.get("title"):
            vals[0] = str(rec["title"])[:200]
        self.conn.execute(
            f"""INSERT INTO candidates(item_id,plan,first_seen,last_seen,times_seen,{','.join(cols)})
                VALUES(?,?,?,?,1,{','.join('?' * len(cols))})
                ON CONFLICT(item_id,plan) DO UPDATE SET last_seen=excluded.last_seen, times_seen=times_seen+1,
                {', '.join(f'{c}=excluded.{c}' for c in cols)}""",
            (rec["item_id"], rec["plan"], now, now, *vals))

    def candidates_since(self, ts: float) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM candidates WHERE last_seen>=? ORDER BY last_seen", (ts,)).fetchall()

    def resolve_item_id(self, token: str) -> str | None:
        """Accept a full Browse id (v1|123|0), a legacy/plain eBay number or an /itm/ URL."""
        token = token.strip()
        m = re.search(r"/itm/(?:[^/?\s]+/)?(\d{6,})", token)
        if m:
            token = m.group(1)
        for table in ("purchases", "alerts", "candidates", "listings"):
            row = self.conn.execute(
                f"SELECT item_id FROM {table} WHERE item_id=? OR item_id LIKE ? ORDER BY rowid DESC LIMIT 1",
                (token, f"v1|{token}|%")).fetchone()
            if row is not None:
                return str(row[0])
        if re.fullmatch(r"v1\|\d+\|\d+", token):
            return token
        return f"v1|{token}|0" if token.isdigit() else None

    def purchase(self, item_id: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM purchases WHERE item_id=?", (item_id,)).fetchone()

    def record_purchase(self, rec: dict[str, Any], now: float) -> tuple[int, bool]:
        """(purchase id, created). Logging the same item again corrects the existing row."""
        prev = self.purchase(rec["item_id"])
        if prev is not None:
            self.conn.execute("UPDATE purchases SET price=?, shipping=?, tax=?, all_in=?, update_id=? WHERE id=?",
                              (rec["price"], rec["shipping"], rec["tax"], rec["all_in"], rec.get("update_id"), prev["id"]))
            return int(prev["id"]), False
        cur = self.conn.execute(
            "INSERT INTO purchases(item_id,ts,price,shipping,tax,all_in,plan,alert_id,title,url,update_id,notes) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (rec["item_id"], now, rec["price"], rec["shipping"], rec["tax"], rec["all_in"], rec.get("plan"),
             rec.get("alert_id"), (rec.get("title") or "")[:200], rec.get("url"), rec.get("update_id"), rec.get("notes")))
        return int(cur.lastrowid), True

    def grading(self, item_id: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM grading_submissions WHERE item_id=?", (item_id,)).fetchone()

    def record_grade(self, rec: dict[str, Any], now: float) -> bool:
        """Set the grade a card came back with (creates the submission row if needed). True if new."""
        prev = self.grading(rec["item_id"])
        if prev is not None:
            self.conn.execute("UPDATE grading_submissions SET grade=?, graded_ts=?, update_id=? WHERE id=?",
                              (rec["grade"], now, rec.get("update_id"), prev["id"]))
            return False
        self.conn.execute(
            "INSERT INTO grading_submissions(item_id,purchase_id,company,tier,fee,shipping,submitted_ts,graded_ts,grade,update_id) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (rec["item_id"], rec.get("purchase_id"), rec.get("company"), rec.get("tier"), rec.get("fee"),
             rec.get("shipping"), rec.get("submitted_ts"), now, rec["grade"], rec.get("update_id")))
        return True

    def record_sale(self, rec: dict[str, Any], now: float) -> bool:
        """Insert or correct the sale of an item. True if new."""
        prev = self.conn.execute("SELECT id FROM sales WHERE item_id=?", (rec["item_id"],)).fetchone()
        vals = (rec.get("purchase_id"), rec["price"], rec.get("buyer_shipping"), rec.get("ebay_fees"),
                rec.get("outbound"), rec.get("grading"), rec.get("net"), int(bool(rec.get("graded"))), rec.get("update_id"))
        if prev is not None:
            self.conn.execute("UPDATE sales SET purchase_id=?, price=?, buyer_shipping=?, ebay_fees=?, outbound=?, "
                              "grading=?, net=?, graded=?, update_id=? WHERE id=?", (*vals, prev["id"]))
            return False
        self.conn.execute("INSERT INTO sales(purchase_id,price,buyer_shipping,ebay_fees,outbound,grading,net,graded,"
                          "update_id,item_id,ts) VALUES(?,?,?,?,?,?,?,?,?,?,?)", (*vals, rec["item_id"], now))
        return True

    def set_user_action(self, item_id: str, action: str, now: float) -> int:
        n = self.conn.execute("UPDATE candidates SET user_action=?, user_action_ts=? WHERE item_id=?",
                              (action, now, item_id)).rowcount
        if n == 0:
            self.conn.execute("INSERT INTO candidates(item_id,plan,first_seen,last_seen,user_action,user_action_ts) "
                              "VALUES(?,?,?,?,?,?)", (item_id, "manual", now, now, action, now))
        return n

    def update_seen(self, update_id: int) -> bool:
        return self.conn.execute("SELECT 1 FROM telegram_updates WHERE update_id=?", (update_id,)).fetchone() is not None

    def mark_update(self, update_id: int, now: float, command: str, result: str) -> None:
        self.conn.execute("INSERT OR IGNORE INTO telegram_updates(update_id,ts,command,result) VALUES(?,?,?,?)",
                          (update_id, now, command[:20], result[:40]))

    def ledger_totals(self) -> dict[str, float]:
        q = lambda sql: self.conn.execute(sql).fetchone()  # noqa: E731
        bought = q("SELECT COUNT(*), COALESCE(SUM(all_in),0) FROM purchases")
        sold = q("SELECT COUNT(*), COALESCE(SUM(net),0), COALESCE(SUM(price),0) FROM sales")
        open_ = q("SELECT COUNT(*), COALESCE(SUM(all_in),0) FROM purchases p WHERE NOT EXISTS "
                  "(SELECT 1 FROM sales s WHERE s.item_id=p.item_id)")
        grading = q("SELECT COUNT(*) FROM grading_submissions WHERE grade IS NULL OR grade=''")
        return {"bought": bought[0], "spent": bought[1], "sold": sold[0], "realized": sold[1], "revenue": sold[2],
                "open": open_[0], "open_cost": open_[1], "at_grading": grading[0]}

    # ------------------------------------------------------------------ housekeeping
    def prune(self, now: float, retention: dict | None = None) -> dict[str, int]:
        """Delete rows older than the retention window. Every deletion from a history table is added
        to meta `pruned_total:<table>`, so the backup guard can tell pruning apart from data loss."""
        r = {**DEFAULT_RETENTION, **{k: float(v) for k, v in (retention or {}).items() if v is not None}}
        day = 86400
        stmts = (
            ("listings", "DELETE FROM listings WHERE last_seen < ?", now - r["listings"] * day),
            ("price_history", "DELETE FROM price_history WHERE ts < ?", now - r["price_history"] * day),
            ("scores", "DELETE FROM scores WHERE ts < ?", now - r["scores"] * day),
            ("comps", "DELETE FROM comps WHERE fetched_at < ?", now - r["comps"] * day),
            ("comps_cache", "DELETE FROM comps_cache WHERE expires_at < ?", now - r["comps_cache_after_expiry"] * day),
            ("alerts", "DELETE FROM alerts WHERE ts < ?", now - r["alerts"] * day),
            ("runs", "DELETE FROM runs WHERE ts < ?", now - r["runs"] * day),
            ("api_usage", "DELETE FROM api_usage WHERE day < ?",
             iso_date(datetime.fromtimestamp(now - r["api_usage"] * day, timezone.utc).date())),
        )
        removed: dict[str, int] = {}
        for table, sql, arg in stmts:
            n = self.conn.execute(sql, (arg,)).rowcount
            removed[table] = n
            if n and table in HISTORY_TABLES:
                key = f"pruned_total:{table}"
                self.set_meta(key, str(int(self.get_meta(key, "0") or 0) + n))
        return removed

    def commit(self) -> None:
        self.conn.commit()

    def close(self) -> None:
        self.conn.commit()
        self.conn.close()


def migrate_legacy(db: DB, root: Path, now: float) -> int:
    """One-time import of the old seen.json / watch.json so nothing is re-alerted and pending
    LAST CALL pings still fire after the upgrade. Returns rows imported."""
    if db.get_meta("legacy_migrated") == "1":
        return 0
    n = 0
    watch_p, seen_p = root / "watch.json", root / "seen.json"
    try:
        watch = json.loads(watch_p.read_text())
    except (OSError, ValueError):
        watch = {}
    alerted_ids = set()
    for iid, a in (watch.get("alerts") or {}).items():
        db.conn.execute(
            """INSERT OR IGNORE INTO alerts(item_id,ts,kind,tier,score,price,max_buy,market_value,comp_type,end_time,title,url,
               final_price,final_bids,final_tries,last_call_sent) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (iid, a.get("alerted_at", now), "deal" if a.get("type") != "grade" else "grade", "legacy", None,
             a.get("alert_bid"), a.get("max_bid"), a.get("comp"), "active_ask", a.get("end"), a.get("title"),
             a.get("url"), a.get("final"), a.get("final_bids"), a.get("final_tries", 0), int(bool(a.get("last_call")))))
        alerted_ids.add(iid)
        n += 1
    if watch.get("last_report"):
        db.set_meta("last_weekly_report", str(watch["last_report"]))
    try:
        seen = json.loads(seen_p.read_text())
    except (OSError, ValueError):
        seen = []
    for iid in seen:
        if iid in alerted_ids:
            continue
        db.conn.execute("INSERT OR IGNORE INTO alerts(item_id,ts,kind,tier,title) VALUES(?,?,?,?,?)",
                        (iid, now, "legacy", "legacy", "(alerted before upgrade)"))
        n += 1
    db.set_meta("legacy_migrated", "1")
    db.commit()
    if n:
        log.info("migrated %d legacy alert records from seen.json/watch.json", n)
    return n
