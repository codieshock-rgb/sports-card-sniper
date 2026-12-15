"""Offline eBay stand-in for dry runs and tests.

Replays recorded listings from a JSON fixture and applies the same filters the real Browse API
would (keywords incl. "(a, b) suffix" OR groups, buying option, category, price, end/start
window, sort, limit). Times in fixtures may be relative ("+95m", "-3h") so a dry run works on
any day. No network access, no secrets.
"""
from __future__ import annotations

import copy
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .ebay import BudgetExhausted, CallBudget, listing_price, parse_time
from .parser import normalize
from .timeutil import iso_date, iso_utc

CATEGORY_IDS = {"singles": "261328", "lots": "261329"}


def _resolve_time(v: str, now: datetime) -> str:
    m = re.fullmatch(r"([+-])(\d+)([mhd])", str(v).strip())
    if not m:
        return v
    n = int(m.group(2)) * {"m": 1, "h": 60, "d": 1440}[m.group(3)]
    dt = now + timedelta(minutes=n if m.group(1) == "+" else -n)
    return iso_utc(dt, ebay=True)


def _terms_in(words: str, text: str) -> bool:
    return all(w in text for w in normalize(words).split())


def matches_q(title: str, q: str) -> bool:
    if not q:
        return True
    t = normalize(title)
    m = re.match(r"^(.*?)\(([^)]*)\)(.*)$", q)
    if m:
        pre, alts, post = m.group(1), m.group(2), m.group(3)
        if not _terms_in(pre + " " + post, t):
            return False
        return any(_terms_in(a, t) for a in alts.split(",") if a.strip())
    return _terms_in(q, t)


class FixtureEbayClient:
    def __init__(self, fixture: dict | str | Path, budget: CallBudget, now: datetime | None = None):
        if not isinstance(fixture, dict):
            fixture = json.loads(Path(fixture).read_text())
        self.now = now or datetime.now(timezone.utc)
        self.budget = budget
        self.calls_made = 0
        self.errors = 0
        self.log: list[dict] = []
        self.listings = [self._resolve(x) for x in fixture.get("listings", [])]
        self.items = {k: self._resolve(v) for k, v in (fixture.get("items") or {}).items()}

    def _resolve(self, obj: dict) -> dict:
        o = copy.deepcopy(obj)
        for k in ("itemEndDate", "itemCreationDate", "itemOriginDate"):
            if k in o:
                o[k] = _resolve_time(o[k], self.now)
        return o

    def rate_limit_remaining(self) -> int | None:
        return None

    def search(self, bucket: str, q: str, *, category_ids: str, buying: str, sort: str | None = None,
               price_min: float | None = None, price_max: float | None = None,
               end_before: datetime | None = None, start_after: datetime | None = None,
               limit: int = 200, offset: int = 0) -> list[dict]:
        self.budget.take(bucket)
        self.calls_made += 1
        self.log.append({"bucket": bucket, "q": q, "buying": buying, "category": category_ids})
        out = []
        for it in self.listings:
            cat = CATEGORY_IDS.get(it.get("_category", "singles"), "261328")
            if cat != category_ids:
                continue
            opts = it.get("buyingOptions") or []
            if not any(b in opts for b in buying.split("|")):
                continue
            if not matches_q(it.get("title", ""), q):
                continue
            p = listing_price(it)
            if p is None or (price_min is not None and p < price_min) or (price_max is not None and p > price_max):
                continue
            end = parse_time(it.get("itemEndDate"))
            if end_before is not None and (end is None or not (self.now <= end <= end_before)):
                continue
            start = parse_time(it.get("itemOriginDate") or it.get("itemCreationDate"))
            if start_after is not None and (start is None or start < start_after):
                continue
            out.append(it)
        if sort == "endingSoonest":
            out.sort(key=lambda i: i.get("itemEndDate", ""))
        elif sort == "newlyListed":
            out.sort(key=lambda i: i.get("itemOriginDate") or i.get("itemCreationDate", ""), reverse=True)
        elif sort == "price":
            out.sort(key=lambda i: listing_price(i) or 0)
        return [{k: v for k, v in i.items() if not k.startswith("_")} for i in out[offset:offset + limit]]

    def get_item(self, bucket: str, item_id: str) -> dict | None:
        self.budget.take(bucket)
        self.calls_made += 1
        if item_id in self.items:
            return copy.deepcopy(self.items[item_id])
        for it in self.listings:
            if it.get("itemId") == item_id:
                return {k: v for k, v in it.items() if not k.startswith("_")}
        return None


__all__ = ["FixtureEbayClient", "matches_q", "BudgetExhausted"]


class FixtureSoldCompsProvider:
    """Replays SoldComps.io-shaped responses from the fixture (keyed by comp query)."""
    comp_type = "sold"

    def __init__(self, responses: dict, players, now: datetime, excluded_brands: tuple[str, ...] = ()):
        from .pricing.soldcomps_io import SoldCompsIoProvider
        self._inner = SoldCompsIoProvider("fixture", players, excluded_brands=excluded_brands)
        self._inner.name = self.name = "SoldComps.io (fixture)"
        self.responses = responses
        self.now = now
        self.lookups: list[str] = []

    def available(self) -> bool:
        return True

    def estimate(self, card, exclude_item_id=None):
        q = card.comp_query()
        self.lookups.append(q)
        data = copy.deepcopy(self.responses.get(q))
        if not data:
            return None
        for it in data.get("items", []):
            v = str(it.get("sold_at", ""))
            if re.fullmatch(r"-\d+d", v):
                it["sold_at"] = iso_date((self.now - timedelta(days=int(v[1:-1]))).date())
        est = self._inner.parse(card, data)
        est.provider = self.name
        return est
