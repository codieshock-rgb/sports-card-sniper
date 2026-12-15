# sports-card-sniper

eBay sports card deal scanner for **Juiced Sports Cards**. Every 15 minutes it searches eBay
for underpriced cards (auctions ending soon and fresh Buy It Now listings), identifies each card
from its title, estimates what it really resells for, works out the profit after every cost, scores
the deal 0-100 and sends only the best ones to Telegram.

## How it runs

* `cron-job.org` POSTs `workflow_dispatch` to `.github/workflows/scan.yml` every 15 minutes
  (GitHub's own `schedule:` trigger never fired for this repo; it is kept as a harmless backup).
* The workflow restores the SQLite history (`state/sniper.db`), runs `python scanner.py`, verifies
  the database and saves it back. Runs never overlap (`concurrency: scan`).
* **Deal history is private.** It is never committed to this public repo (or any branch of it), never
  uploaded as an artifact and never printed in a log. It is kept in the Actions cache and backed up
  after every successful run to the **private** repo `codieshock-rgb/sports-card-sniper-data`
  (`latest/` plus one dated snapshot per day, 30 kept). See RECOVERY below.
* `tests.yml` runs the unit tests and an offline dry run on every push.

## What you can change without touching code

| File | What it controls |
| --- | --- |
| `config/settings.yaml` | price cap, auction window, eBay call budget, fees/tax/shipping, grading tier, bankroll, profit + ROI thresholds (old and new), score tiers, alert caps, which tier gets alerts, grade-flip rules and odds, holds |
| `config/watchlist.yaml` | players by sport and tier (stars, emerging, rookies, prospects, legends), misspellings, card-type searches, serial-number searches, sloppy-listing searches, lot searches |
| `config/manual_comps.yaml` | real sold comps you looked up yourself (treated as highest-confidence sold data) |

When eBay approves the higher API limit, change `ebay.daily_call_limit` from 5000 to 25000; the
per-run budget scales automatically (about 46 calls per run now, about 234 then).

## Alerts

* 🔥 **Exceptional** (90-100) and ✅ **Strong** (80-89): only possible with real sold comps.
* 🔎 **Worth investigating** (70-79): the most an active-ask estimate can ever reach.
* 📌 Hold target, 💎 Grade flip, 📦 Lot worth a look, 🕵️ Possible sleeper, ⏰ Last call, 📊 Sunday recap.

Every alert says where its market price came from: **SOLD comps**, a **cached historical
estimate**, or an **ACTIVE-ASK estimate (not sold comps)**.

## Phase 1: honest numbers + ledger (shadow mode, Dec 2026)

* **Auctions only.** `discovery.modes: [auction_ending]`, `firehose: false`. Buy It Now is off, not
  shadow-logged (its searches cost separate eBay calls). Add `bin_new` back to turn it on.
* **One cost model** (`sniper/costmodel.py`, all inputs in `settings.yaml` → `fees`, `grading`,
  `bankroll`, `decision`, `grade_flip`): eBay fee on sale + buyer shipping + sales tax, per-order fee,
  outbound shipping + supplies, purchase tax, PSA tier fee + grader shipping, a 3% return allowance,
  and a bankroll cap (never more than 35% of the bankroll in one card).
* **Grade flips use expected value** across PSA 10 / 9 / 8 / 7-or-lower (odds and haircut in
  `grade_flip`), with best case, worst case, cash needed, % of bankroll and days to cash. Grade-flip
  alerts are **held back** (logged only) until `bankroll` ≥ `grade_flip.alert_min_bankroll` (1000).
* **Shadow mode.** Every priced card gets the old and the new decision in the `candidates` table;
  deal alerts still follow the old rules. A 🧪 SHADOW CHECK line at 8 pm compares the two.
* **Ledger + Telegram commands** (read each run, so replies take up to ~15 min; only from
  `TELEGRAM_CHAT_ID`): `/bought <item id or eBay link> <price> [ship]` (or reply to an alert with
  `/bought <price>`), `/sold <item id> <price> [buyer ship]`, `/skip <item id>`,
  `/graded <item id> <grade>`, `/ledger`. Commands need the bot to have **no webhook** (getUpdates).
* Ledger tables (`candidates`, `purchases`, `grading_submissions`, `sales`, `telegram_updates`) live
  in the private database only, are never pruned, and the backup refuses a snapshot that lost rows.

## Secrets (GitHub → Settings → Secrets and variables → Actions)

Required: `EBAY_CLIENT_ID`, `EBAY_CLIENT_SECRET`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`.
Backup: `DATA_REPO_TOKEN`, a fine-grained personal access token limited to the one repo
`codieshock-rgb/sports-card-sniper-data` with **Contents: Read and write** (nothing else). Without it
the scanner still runs, keeping history in the Actions cache only, and logs a warning each run.
Optional: `SOLDCOMPS_API_KEY` (free SoldComps.io plan, 2,000 credits/month) to verify the best
candidates against real eBay sold listings. Without it, prices come from active asks only.

## History backup and RECOVERY

How it works, every run:

1. **Restore.** The newest Actions cache entry is used if it passes `PRAGMA integrity_check` and is
   not older or smaller than the private repo's latest snapshot. Otherwise the newest snapshot that
   verifies (checksums, integrity, tables) is restored. This survives cache expiry (7 days unused),
   cache purges and redeploys.
2. **Scan.**
3. **Verify + back up.** The database must pass `PRAGMA integrity_check`, have every expected table,
   and no history table (listings, price_history, alerts, comps, scores) may have lost rows compared
   with the last snapshot's `manifest.json` (rows removed by the normal retention in
   `history.retention_days` are counted and allowed). If any check fails, nothing is pushed, a
   warning is logged and at most one Telegram warning a day is sent. A database that fails its
   integrity check is not saved to the cache either. A backup problem never fails the scan.

Private repo layout: `latest/deals.db` (or `deals.db.gz` once it is over 512 KB) + `latest/manifest.json`
(row counts, sha256, schema version, timestamp) and `snapshots/YYYY-MM-DD/` (the last good backup of
each Detroit day, newest 30 kept). It is stored as a single force-pushed commit so the repo stays small;
the dated snapshots are the rollback history.

**Roll back a bad day (live scanner):** Actions → "Scan eBay Sports Cards" → Run workflow →
`restore_snapshot` = `2026-12-14` (or `latest`). That run restores the snapshot, verifies it, scans on
top of it and makes it the new latest. It is the only way the backup accepts smaller data. If that run
fails, run it again with the same input.

**Inspect or restore locally** (needs `DATA_REPO_TOKEN` in the environment, or your own GitHub git login):

```bash
python tools/restore_history.py list                # snapshots with dates and row counts
python tools/restore_history.py restore latest      # -> state/sniper.db (current file kept aside)
python tools/restore_history.py restore 2026-12-14
python tools/restore_history.py verify              # integrity + tables + counts
```

**If the token expires:** create a new fine-grained PAT (same single repo, Contents read/write) and
update the `DATA_REPO_TOKEN` secret. Until then runs continue on the cache with a daily warning.

## Local use

```bash
pip install -r requirements-dev.txt
python -m pytest -q                       # unit tests (HTTP mocked)
python scanner.py --dry-run --budget 800  # full pipeline on recorded sample data, prints alerts
```

## Code map

`scanner.py` (entry point) → `sniper/pipeline.py` (one run) using `queries.py` (search planner),
`ebay.py` (Browse API + call budget), `parser.py` (title → card identity), `pricing/` (comp
providers + cache), `profit.py` (old rules), `costmodel.py` (Phase 1 cost model), `ledger.py`
(Telegram commands, shadow report), `scoring.py`, `alerts.py` (Telegram), `monitor.py` (last call,
weekly recap), `db.py` (SQLite history) and `backup.py` (private backup/restore,
`tools/restore_history.py`, `tools/backup_history.py`).
