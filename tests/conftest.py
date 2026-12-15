import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sniper.config import Config  # noqa: E402
from sniper.parser import PlayerIndex  # noqa: E402


@pytest.fixture(scope="session")
def cfg():
    return Config.load()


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
