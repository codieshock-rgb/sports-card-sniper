import copy
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sniper.config import Config  # noqa: E402
from sniper.parser import PlayerIndex  # noqa: E402


@pytest.fixture(scope="session")
def cfg():
    return Config.load()


# Codie's live settings scan auctions only and hold grade-flip alerts back (Phase 1, Dec 2026).
# The pipeline still supports Buy It Now and grade-flip alerts; tests that exercise those paths
# turn them back on with these overrides instead of depending on the live settings.
ALL_FEATURES = {"discovery": {"modes": ["auction_ending", "bin_new"], "firehose": True},
                "bankroll": 1000}


def merged(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        out[k] = merged(out.get(k) or {}, v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def all_features_cfg(**extra) -> Config:
    base = Config.load()
    return Config(merged(merged(base.data, ALL_FEATURES), extra), base.watchlist)


def write_settings(path: Path, cfg: Config) -> str:
    path.write_text(yaml.safe_dump(cfg.data, sort_keys=False))
    return str(path)


@pytest.fixture(scope="session")
def cfg_all():
    return all_features_cfg()


@pytest.fixture(scope="session")
def players(cfg):
    return PlayerIndex.from_watchlist(cfg.watchlist)


class FakeResp:
    def __init__(self, status=200, payload=None, headers=None, text=""):
        self.status_code = status
        self._payload = payload
        self.headers = headers or {}
        self.text = text or (str(payload) if payload is not None else "")

    @property
    def ok(self):
        return 200 <= self.status_code < 300

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeSession:
    """Records requests and replays queued responses (or a responder function)."""

    def __init__(self, responses=None, responder=None):
        self.responses = list(responses or [])
        self.responder = responder
        self.calls = []

    def request(self, method, url, **kw):
        self.calls.append({"method": method, "url": url, **kw})
        if self.responder:
            return self.responder(method, url, kw)
        return self.responses.pop(0)


@pytest.fixture
def fake_session():
    return FakeSession
