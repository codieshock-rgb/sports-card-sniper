"""Active Buy It Now asks for the same card (eBay Browse API).

This is NOT sold data. It is the lowest current asking prices for an exact-match card, minus a
haircut, and it is always labelled "ACTIVE-ASK estimate" with capped confidence, so it can never
push a deal above the "worth investigating" tier on its own.
"""
from __future__ import annotations

import statistics
from ..ebay import BudgetExhausted, EbayClient, listing_price, listing_shipping
from ..parser import CardIdentity, PlayerIndex, parse_title, same_card
from .base import ACTIVE_ASK, PriceEstimate, ask_confidence, spread_ratio, trim_outliers


class ActiveAskProvider:
    name = "eBay active asks"
    comp_type = ACTIVE_ASK

    def __init__(self, ebay: EbayClient, players: PlayerIndex, *, category: str, bucket: str = "pricing",
                 lowest_n: int = 3, haircut_pct: float = 5, min_comps: int = 3, max_confidence: float = 0.58,
                 unknown_ship: float = 5.0, excluded_brands: tuple[str, ...] = ()):
        self.ebay = ebay
        self.players = players
        self.category = category
        self.bucket = bucket
        self.lowest_n = lowest_n
        self.haircut = haircut_pct / 100
        self.min_comps = min_comps
        self.max_conf = max_confidence
        self.unknown_ship = unknown_ship
        self.excluded_brands = excluded_brands

    def available(self) -> bool:
        return self.ebay.budget.remaining(self.bucket) > 0

    def estimate(self, card: CardIdentity, exclude_item_id: str | None = None) -> PriceEstimate | None:
        q = card.comp_query()
        if len(q.split()) < 2:
            return None
        try:
            results = self.ebay.search(self.bucket, q, category_ids=self.category, buying="FIXED_PRICE",
                                       sort="price", limit=100)
        except BudgetExhausted:
            return None
        prices, rows, rejected = [], [], 0
        for it in results:
            if it.get("itemId") == exclude_item_id:
                continue
            other = parse_title(it.get("title", ""), self.players, self.excluded_brands)
            ok, _why = same_card(card, other)
            if not ok:
                rejected += 1
                continue
            p = listing_price(it)
            s, known = listing_shipping(it)
            if p is None:
                continue
            total = p + (s if known else self.unknown_ship)
            prices.append(total)
            rows.append({"price": round(total, 2), "title": it.get("title"), "url": it.get("itemWebUrl"), "date": None})
        prices = trim_outliers(prices)
        n = len(prices)
        warnings = [f"{rejected} non-matching listings ignored"] if rejected else []
        if n < self.min_comps:
            return PriceEstimate(None, n, ACTIVE_ASK, 0.0, self.name, warnings=warnings + ["too few exact-match asks"],
                                 comps=rows)
        low = prices[: self.lowest_n]
        value = statistics.mean(low) * (1 - self.haircut)
        spread = spread_ratio(prices)
        return PriceEstimate(round(value, 2), n, ACTIVE_ASK, ask_confidence(n, spread, self.max_conf), self.name,
                             spread=spread, comps=rows,
                             warnings=warnings + ["based on asking prices, not sales - verify sold comps"])

