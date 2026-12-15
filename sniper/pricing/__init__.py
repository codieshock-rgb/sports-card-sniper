"""Pluggable pricing engine.

Order of preference for a card:
  1. manual sold comps (config/manual_comps.yaml)           comp_type=sold
  2. fresh cached sold comps (any sold provider)             comp_type=sold, cached
  3. sold-comps API lookup (only when asked to verify)       comp_type=sold
  4. fresh cached active-ask estimate                        comp_type=active_ask, cached
  5. live active-ask lookup (1 eBay call)                    comp_type=active_ask
  6. expired cache value                                     comp_type=cached (low confidence)
To add a provider (e.g. a paid API later): implement PricingProvider (name, comp_type,
available(), estimate(card, exclude_item_id)) and pass it in `sold_providers`.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import replace

from ..db import DB
from ..parser import CardIdentity
from .base import ACTIVE_ASK, CACHED_ESTIMATE, NONE, SOLD, PriceEstimate, PricingProvider

log = logging.getLogger(__name__)


class PricingEngine:
    def __init__(self, db: DB, *, manual: PricingProvider | None = None,
                 sold_providers: list[PricingProvider] | None = None,
                 ask_provider: PricingProvider | None = None, ttl_hours: dict | None = None,
                 clock=time.time):
        self.db = db
        self.manual = manual
        self.sold_providers = sold_providers or []
        self.ask_provider = ask_provider
        self.ttl = {"sold": 72, "active_ask": 24, "none": 8, **(ttl_hours or {})}
        self.clock = clock
        self.stats = {"cache_hits": 0, "ask_lookups": 0, "sold_lookups": 0, "manual_hits": 0}

    # ------------------------------------------------------------------ cache helpers
    def _from_cache(self, card: CardIdentity, provider: str) -> PriceEstimate | None:
        row = self.db.cache_get(card.key(), provider, self.clock())
        if row is None:
            return None
        details = json.loads(row["details"] or "{}")
        return PriceEstimate(row["value"], row["n"], row["comp_type"], row["confidence"], provider,
                             newest_days=row["newest_days"], spread=details.get("spread"),
                             warnings=details.get("warnings", []), attribution=details.get("attribution"),
                             cached=True)

    def _store(self, card: CardIdentity, est: PriceEstimate) -> None:
        now = self.clock()
        ttl = self.ttl["none"] if est.value is None else self.ttl.get(est.comp_type, 24)
        self.db.cache_put(card.key(), est.provider, est.comp_type, est.value, est.n_comps, est.confidence,
                          est.newest_days, {"spread": est.spread, "warnings": est.warnings,
                                            "attribution": est.attribution}, now, ttl)
        if est.comps:
            self.db.add_comps(card.key(), est.provider, est.comp_type, est.comps[:25], now)

    # ------------------------------------------------------------------ public
    def cached_or_manual(self, card: CardIdentity) -> PriceEstimate | None:
        """Price without spending any API call (manual comps or a fresh cached value)."""
        if self.manual is not None and self.manual.available():
            est = self.manual.estimate(card)
            if est and est.value:
                self.stats["manual_hits"] += 1
                return est
        providers = [p.name for p in self.sold_providers]
        if self.ask_provider is not None:
            providers.append(self.ask_provider.name)
        for name in providers:  # sold first, then asks
            c = self._from_cache(card, name)
            if c is not None and c.value is not None:
                self.stats["cache_hits"] += 1
                return c
        return None

    def _negative_cached(self, card: CardIdentity, provider: str) -> bool:
        c = self._from_cache(card, provider)
        return c is not None and c.value is None

    def has_fresh_cache(self, card: CardIdentity) -> bool:
        if self.cached_or_manual(card) is not None:
            return True
        return self.ask_provider is not None and self._negative_cached(card, self.ask_provider.name)

    def price(self, card: CardIdentity, exclude_item_id: str | None = None, allow_calls: bool = True) -> PriceEstimate:
        est = self.cached_or_manual(card)
        if est is not None:
            return est
        if self.ask_provider is None:
            return self._fallback(card, None)
        if self._negative_cached(card, self.ask_provider.name):
            # a recent "no comps found" result: don't spend another call before it expires
            return self._fallback(card, None)
        if allow_calls and self.ask_provider.available():
            self.stats["ask_lookups"] += 1
            live = self.ask_provider.estimate(card, exclude_item_id)
            if live is not None:
                self._store(card, live)
                if live.value is not None:
                    return live
                return self._fallback(card, live)
        return self._fallback(card, None)

    def verify_sold(self, card: CardIdentity) -> PriceEstimate | None:
        """Spend a scarce sold-comps lookup on a card that already looks like a deal."""
        for p in self.sold_providers:
            cached = self._from_cache(card, p.name)
            if cached is not None:
                return cached if cached.value is not None else None
            if not p.available():
                continue
            self.stats["sold_lookups"] += 1
            est = p.estimate(card)
            if est is None:
                continue
            self._store(card, est)
            if est.value is not None:
                return est
        return None

    def _fallback(self, card: CardIdentity, est: PriceEstimate | None) -> PriceEstimate:
        row = self.db.last_known_value(card.key())
        if row is not None and row["value"] is not None:
            age_h = (self.clock() - row["fetched_at"]) / 3600
            conf = float(row["confidence"] or 0) * (0.6 if age_h < 24 * 14 else 0.4)
            return PriceEstimate(row["value"], row["n"], CACHED_ESTIMATE, round(conf, 3),
                                 f"{row['provider']} ({age_h / 24:.0f}d old)",
                                 warnings=[f"old {row['comp_type']} estimate from {age_h / 24:.0f} days ago"])
        if est is not None:
            return replace(est, comp_type=est.comp_type if est.value else NONE)
        return PriceEstimate(None, 0, NONE, 0.0, "")


__all__ = ["PricingEngine", "PriceEstimate", "SOLD", "ACTIVE_ASK", "CACHED_ESTIMATE", "NONE"]
