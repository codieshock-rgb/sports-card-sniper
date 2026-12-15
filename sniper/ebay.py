"""eBay Browse API client with a strict call budget.

Verified facts this module relies on (eBay docs, checked Dec 2026):
  * item_summary/search: limit max 200 per call (same 1-call cost as 50), q max 100 chars,
    q supports OR via "(a, b, c)", filters buyingOptions / price+priceCurrency / itemEndDate /
    itemStartDate / bidCount, sort endingSoonest / newlyListed / price.
  * item/{id} (getItem) returns uniqueBidderCount, bidCount, currentBidPrice, seller feedback.
  * item?item_ids= (getItems, batch of 20) is LIMITED RELEASE - not available to normal apps,
    so tracking uses getItem one call per listing.
  * developer/analytics/v1_beta/rate_limit works with the same application token and reports
    the Browse API calls remaining today. It is not a Browse call.
  * Browse returns ACTIVE listings only. It has no sold prices (Marketplace Insights is a
    restricted Limited Release API).
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

import requests

from .http import RateLimited, request_with_retry
from .timeutil import iso_utc

log = logging.getLogger(__name__)

TOKEN_URL = "https://api.ebay.com/identity/v1/oauth2/token"
SEARCH_URL = "https://api.ebay.com/buy/browse/v1/item_summary/search"
ITEM_URL = "https://api.ebay.com/buy/browse/v1/item/"
RATE_URL = "https://api.ebay.com/developer/analytics/v1_beta/rate_limit/"
SCOPE = "https://api.ebay.com/oauth/api_scope"

BUCKETS = ("tracking", "discovery", "pricing", "grade")


class BudgetExhausted(Exception):
    pass


@dataclass
class CallBudget:
    """Per-run Browse call allowance, split into buckets.

    When a phase finishes, release(bucket) moves its unused calls into a shared spare pool that
    later phases can draw from. A 429 from eBay sets `halted`, which stops every further call.
    """
    total: int
    split_pct: dict[str, float] = field(default_factory=lambda: {"tracking": 8, "discovery": 52,
                                                                 "pricing": 32, "grade": 8})
    used: dict[str, int] = field(default_factory=lambda: {b: 0 for b in BUCKETS})
    spare: int = 0
    halted: bool = False

    def __post_init__(self) -> None:
        tot_pct = sum(self.split_pct.get(b, 0) for b in BUCKETS) or 100
        self.caps = {b: int(self.total * self.split_pct.get(b, 0) / tot_pct) for b in BUCKETS}
        # rounding leftovers go to discovery
        self.caps["discovery"] += self.total - sum(self.caps.values())
        # LAST CALL pings are time critical: always keep at least 2 tracking calls when possible
        if self.caps["tracking"] < 2 and self.caps["discovery"] > 2:
            move = min(2 - self.caps["tracking"], self.caps["discovery"] - 2)
            self.caps["tracking"] += move
            self.caps["discovery"] -= move
        self.released: set[str] = set()

    def remaining(self, bucket: str) -> int:
        if self.halted:
            return 0
        own = 0 if bucket in self.released else self.caps[bucket] - self.used[bucket]
        return max(0, own) + self.spare

    def take(self, bucket: str) -> None:
        if self.halted:
            raise BudgetExhausted("halted after rate limit")
        if bucket not in self.released and self.used[bucket] < self.caps[bucket]:
            self.used[bucket] += 1
            return
        if self.spare > 0:
            self.spare -= 1
            self.used[bucket] += 1
            return
        raise BudgetExhausted(f"{bucket} budget used")

    def release(self, bucket: str) -> None:
        if bucket in self.released:
            return
        self.spare += max(0, self.caps[bucket] - self.used[bucket])
        self.released.add(bucket)

    @property
    def total_used(self) -> int:
        return sum(self.used.values())


def plan_run_budget(daily_limit: int, target_pct: float, runs_per_day: int, max_per_run: int,
                    used_today: int | None, now: datetime, remaining_today: int | None = None) -> int:
    """How many Browse calls this run may spend.

    Base allowance = daily target / runs per day. If we know how much is left today (from eBay's
    rate-limit API or our own counter) we spread what remains over the runs left before midnight
    UTC, so a heavy morning can never exhaust the afternoon.
    """
    target = int(daily_limit * target_pct / 100)
    base = max(1, target // max(1, runs_per_day))
    if max_per_run and max_per_run > 0:
        base = max_per_run  # explicit override from settings.yaml
    left_runs = max(1, int(((24 * 60) - (now.hour * 60 + now.minute)) / (1440 / max(1, runs_per_day))))
    if remaining_today is not None:
        # keep the (100 - target_pct)% safety margin out of the spendable remainder
        margin = daily_limit - target
        spendable = max(0, remaining_today - margin)
        return max(0, min(base * 2, spendable // left_runs if left_runs else spendable, spendable))
    if used_today is not None:
        spendable = max(0, target - used_today)
        return max(0, min(base * 2, spendable // left_runs, spendable))
    return base


class EbayClient:
    def __init__(self, client_id: str, client_secret: str, budget: CallBudget, *,
                 marketplace: str = "EBAY_US", timeout: float = 25, max_retries: int = 3,
                 session: requests.Session | None = None, us_only: bool = True):
        self.client_id = client_id
        self.client_secret = client_secret
        self.budget = budget
        self.marketplace = marketplace
        self.timeout = timeout
        self.max_retries = max_retries
        self.session = session or requests.Session()
        self.us_only = us_only
        self._token: str | None = None
        self.calls_made = 0
        self.errors = 0

    # ------------------------------------------------------------------ auth
    def token(self) -> str:
        if self._token:
            return self._token
        r = request_with_retry("POST", TOKEN_URL, session=self.session, timeout=self.timeout,
                               max_retries=self.max_retries,
                               auth=(self.client_id, self.client_secret),
                               data={"grant_type": "client_credentials", "scope": SCOPE})
        if r.status_code != 200:
            raise RuntimeError(f"eBay token request failed: HTTP {r.status_code}")
        self._token = r.json()["access_token"]
        return self._token

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token()}", "X-EBAY-C-MARKETPLACE-ID": self.marketplace}

    def _get(self, bucket: str, url: str, params: dict | None = None) -> dict | None:
        self.budget.take(bucket)
        self.calls_made += 1
        try:
            r = request_with_retry("GET", url, session=self.session, timeout=self.timeout,
                                   max_retries=self.max_retries, headers=self._headers(), params=params)
        except RateLimited:
            log.error("eBay rate limit hit; halting all further eBay calls this run")
            self.budget.halted = True
            self.errors += 1
            return None
        except requests.RequestException as exc:
            log.warning("eBay request failed: %s", exc.__class__.__name__)
            self.errors += 1
            return None
        if r.status_code == 404:
            return {}
        if r.status_code != 200:
            log.warning("eBay HTTP %s on %s", r.status_code, url.split("?")[0])
            self.errors += 1
            return None
        try:
            return r.json()
        except ValueError:
            self.errors += 1
            return None

    # ------------------------------------------------------------------ calls
    def rate_limit_remaining(self) -> int | None:
        """Browse calls remaining today per eBay's Developer Analytics API (not a Browse call)."""
        try:
            r = request_with_retry("GET", RATE_URL, session=self.session, timeout=self.timeout,
                                   max_retries=1, headers=self._headers(),
                                   params={"api_context": "buy", "api_name": "Browse"})
            if r.status_code != 200:
                log.info("rate_limit API HTTP %s; using local call counter", r.status_code)
                return None
            return parse_rate_limit(r.json())
        except Exception as exc:  # never let the budget probe break a run
            log.info("rate_limit API unavailable (%s); using local call counter", exc.__class__.__name__)
            return None

    def search(self, bucket: str, q: str, *, category_ids: str, buying: str,
               sort: str | None = None, price_min: float | None = None, price_max: float | None = None,
               end_before: datetime | None = None, start_after: datetime | None = None,
               limit: int = 200, offset: int = 0) -> list[dict]:
        filters = [f"buyingOptions:{{{buying}}}", "priceCurrency:USD"]
        if self.us_only:
            filters.append("itemLocationCountry:US")
        if price_min is not None or price_max is not None:
            lo = "" if price_min is None else f"{price_min:g}"
            hi = "" if price_max is None else f"{price_max:g}"
            filters.append(f"price:[{lo}..{hi}]")
        if end_before is not None:
            now = datetime.now(timezone.utc)
            filters.append(f"itemEndDate:[{_iso(now)}..{_iso(end_before)}]")
        if start_after is not None:
            filters.append(f"itemStartDate:[{_iso(start_after)}]")
        params: dict[str, Any] = {"limit": max(1, min(200, limit)), "offset": offset,
                                  "filter": ",".join(filters), "category_ids": category_ids}
        if q:
            params["q"] = q[:100]
        if sort:
            params["sort"] = sort
        data = self._get(bucket, SEARCH_URL, params)
        if not data:
            return []
        return data.get("itemSummaries", []) or []

    def get_item(self, bucket: str, item_id: str) -> dict | None:
        data = self._get(bucket, ITEM_URL + quote(item_id, safe=""))
        return data if data else None


def parse_rate_limit(payload: dict) -> int | None:
    for api in payload.get("rateLimits", []) or []:
        if str(api.get("apiName", "")).lower() != "browse":
            continue
        best = None
        for res in api.get("resources", []) or []:
            for rate in res.get("rates", []) or []:
                rem = rate.get("remaining")
                if isinstance(rem, int):
                    best = rem if best is None else min(best, rem)
        return best
    return None


def _iso(dt: datetime) -> str:
    return iso_utc(dt, ebay=True)


# ---------------------------------------------------------------------- item helpers
def money(obj: Any) -> float | None:
    try:
        return float(obj["value"])
    except (KeyError, TypeError, ValueError):
        return None


def listing_price(item: dict) -> float | None:
    """Current price to win/buy: current bid for auctions, else the fixed price."""
    bid = money(item.get("currentBidPrice"))
    if bid is not None:
        return bid
    return money(item.get("price"))


def listing_shipping(item: dict) -> tuple[float | None, bool]:
    """(shipping cost, known?). CALCULATED shipping with no cost shown -> (None, False)."""
    opts = item.get("shippingOptions") or []
    costs = []
    for o in opts:
        c = money(o.get("shippingCost"))
        if c is not None:
            costs.append(c)
    if costs:
        return min(costs), True
    return None, False


def parse_time(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def is_auction(item: dict) -> bool:
    return "AUCTION" in (item.get("buyingOptions") or [])


def has_best_offer(item: dict) -> bool:
    return "BEST_OFFER" in (item.get("buyingOptions") or [])
