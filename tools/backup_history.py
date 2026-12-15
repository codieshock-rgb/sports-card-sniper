"""Verify state/sniper.db and back it up to the PRIVATE history repo (run by scan.yml after the scan).

Never fails the workflow: problems are logged as warnings plus at most one Telegram warning per day.
Needs DATA_REPO_TOKEN; without it the history stays in the Actions cache only.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sniper.backup import main_backup  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main_backup(root=ROOT))
