"""Restore or inspect the PRIVATE deal-history backup (codieshock-rgb/sports-card-sniper-data).

    python tools/restore_history.py list                 # snapshots: latest + one per day (30 kept)
    python tools/restore_history.py restore latest       # into state/sniper.db (old file kept aside)
    python tools/restore_history.py restore 2026-12-14   # a given day
    python tools/restore_history.py verify [path]        # integrity + tables + row counts
    python tools/restore_history.py auto                 # what the workflow runs at the start of a scan

Auth: DATA_REPO_TOKEN in the environment, or (locally) your own git credentials for GitHub.
To roll the live scanner back, use the workflow's `restore_snapshot` input instead (see README, RECOVERY).
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sniper.backup import main_restore  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main_restore(root=ROOT))
