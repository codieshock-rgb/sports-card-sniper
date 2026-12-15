"""SoldComps.io sold-listings API (optional, free plan).

Documented at https://www.soldcomps.io/docs (read Dec 2026):
  GET https://www.soldcomps.io/v1/sold?q=...&limit=N&days=90  with  Authorization: Bearer <key>
  cost: 20 credits per search + 1 per sale returned; free plan 2,000 credits/month; failed calls free.
  items[]: title, sold_price{value}, shipping{value|null}, sold_at (YYYY-MM-DD), best_offer_price_known, flags[]
  Attribution is required wherever the prices appear ("Sold data by SoldComps.io").

STATUS: implemented from the public docs and unit-tested against a recorded-shape fixture only.
It has NOT been called live (no key available). It does nothing unless SOLDCOMPS_API_KEY is set.
Note this is a third-party service that collects eBay sold listings; review its terms yourself.
"""
from __future__ import annotations

import logging
import statistics
from datetime import datetime, timezone
from typing import Callable

import requests

from ..http import RateLimited, request_with_retry
from ..parser import CardIdentity, PlayerIndex, parse_title, same_card
from .base import SOLD, PriceEstimate, days_ago, sold_confidence, spread_ratio, trim_outliers

log = logging.getLogger(__name__)

URL = "https://www.soldcomps.io/v1/sold"
ATTRIBUTION = "Sold data by SoldComps.io"


class SoldCompsIoProvider:
    name = "SoldComps.io"
    comp_type = SOLD

    def __init__(self, api_key: str, players: PlayerIndex, *, results_limit: int = 20, min_comps: int = 3,
                 monthly_budget: int = 1900, credits_used_this_month: Callable[[], int] = lambda: 0,
                 record_credits: Callable[[int], None] = lambda c: None, excluded_brands: tuple[str, ...] = (),
                 session: requests.Session | None = None, timeout: float = 30):
        self.api_key = api_key
        self.players = players
        self.limit = results_limit
        self.min_comps = min_comps
        self.monthly_budget = monthly_budget
        self.credits_used = credits_used_this_month
        self.record_credits = record_credits
        self.excluded_brands = excluded_brands
        self.session = session or requests.Session()
        self.timeout = timeout
        self.disabled_reason: str | None = None

    def cost_estimate(self) -> int:
        return 20 + self.limit

    def available(self) -> bool:
        if not self.api_key or self.disabled_reason:
            return False
        return self.credits_used() + self.cost_estimate() <= self.monthly_budget

    def estimate(self, card: CardIdentity, exclude_item_id: str | None = None) -> PriceEstimate | None:
        if not self.available():
            return None
        q = card.comp_query()
        try:
            r = request_with_retry("GET", URL, session=self.session, timeout=self.timeout, max_retries=2,
                                   headers={"Authorization": f"Bearer {self.api_key}"},
                                   params={"q": q, "limit": self.limit, "days": 90})
        except (RateLimited, requests.RequestException) as exc:
            log.warning("SoldComps.io unavailable: %s", exc.__class__.__name__)
            return None
        if r.status_code in (401, 402, 403):
            self.disabled_reason = f"HTTP {r.status_code}"
            log.warning("SoldComps.io disabled for this run (%s)", self.disabled_reason)
            return None
        if r.status_code == 503:
            self.disabled_reason = "free daily capacity reached"
            return None
        if r.status_code != 200:
            return None
        data = r.json()
        charged = int(((data.get("credits") or {}).get("charged")) or self.cost_estimate())
        self.record_credits(charged)
        return self.parse(card, data)

    def parse(self, card: CardIdentity, data: dict) -> PriceEstimate:
        prices, rows, dates, rejected = [], [], [], 0
        today = datetime.now(timezone.utc).date()
        for it in data.get("items", []) or []:
            if it.get("flags") or it.get("best_offer_price_known") is False:
                continue
            other = parse_title(it.get("title", ""), self.players, self.excluded_brands)
            ok, _ = same_card(card, other)
            if not ok:
                rejected += 1
                continue
            try:
                price = float((it.get("sold_price") or {}).get("value"))
            except (TypeError, ValueError):
                continue
            ship = (it.get("shipping") or {}).get("value")
            total = price + (float(ship) if isinstance(ship, (int, float)) else 0.0)
            prices.append(total)
            d = it.get("sold_at")
            if d:
                dates.append(days_ago(d, today))
            rows.append({"price": round(total, 2), "date": d, "title": it.get("title"), "url": it.get("url")})
        prices = trim_outliers(prices)
        n = len(prices)
        newest = min((x for x in dates if x is not None), default=None)
        warns = [f"{rejected} non-matching sales ignored"] if rejected else []
        if n < self.min_comps:
            return PriceEstimate(None, n, SOLD, 0.0, self.name, newest_days=newest, comps=rows,
                                 warnings=warns + ["too few exact-match sales"], attribution=ATTRIBUTION)
        spread = spread_ratio(prices)
        return PriceEstimate(round(statistics.median(prices), 2), n, SOLD, sold_confidence(n, newest, spread),
                             self.name, newest_days=newest, spread=spread, comps=rows, warnings=warns,
                             attribution=ATTRIBUTION)
