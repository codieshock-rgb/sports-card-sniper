"""Settings and watchlist loading.

Values are read from config/settings.yaml and config/watchlist.yaml. Every lookup carries a
default, so a missing or mistyped key never crashes a run; it just falls back.
Secrets are only ever read from environment variables (GitHub Secrets), never from these files.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

import yaml

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SETTINGS = ROOT / "config" / "settings.yaml"
DEFAULT_WATCHLIST = ROOT / "config" / "watchlist.yaml"


def _load_yaml(path: Path) -> Any:
    try:
        with open(path, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except FileNotFoundError:
        log.warning("config file missing: %s (using defaults)", path)
        return {}
    except yaml.YAMLError as exc:
        # A typo in the YAML should not silently disable the scanner; fail loudly.
        raise SystemExit(f"Could not read {path}: {exc}")


class Config:
    """Dotted-path access with defaults: cfg.get('fees.ebay_fvf_pct', 13.25)."""

    def __init__(self, data: dict | None = None, watchlist: dict | None = None, root: Path = ROOT):
        self.data = data or {}
        self.watchlist = watchlist or {}
        self.root = root

    @classmethod
    def load(cls, settings_path: Path | str | None = None,
             watchlist_path: Path | str | None = None) -> "Config":
        s = Path(settings_path) if settings_path else DEFAULT_SETTINGS
        w = Path(watchlist_path) if watchlist_path else DEFAULT_WATCHLIST
        return cls(_load_yaml(s), _load_yaml(w))

    def get(self, path: str, default: Any = None) -> Any:
        cur: Any = self.data
        for part in path.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return default if cur is None else cur

    def wl(self, path: str, default: Any = None) -> Any:
        cur: Any = self.watchlist
        for part in path.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return default if cur is None else cur

    def path(self, rel: str) -> Path:
        p = Path(rel)
        return p if p.is_absolute() else self.root / p


def secret(name: str) -> str:
    """Read a secret from the environment, stripped. Never logged."""
    return (os.environ.get(name) or "").strip()
