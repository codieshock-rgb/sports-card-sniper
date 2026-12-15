"""Pricing types shared by every provider."""
from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Protocol

from ..parser import CardIdentity

# comp_type values - shown to Codie in every alert
SOLD = "sold"                    # real completed sales of the same card
CACHED_ESTIMATE = "cached"       # an older estimate kept in the database (expired cache)
ACTIVE_ASK = "active_ask"        # current Buy It Now asks - NOT sales
NONE = "none"

LABELS = {
    SOLD: "SOLD comps",
    CACHED_ESTIMATE: "cached historical estimate",
    ACTIVE_ASK: "ACTIVE-ASK estimate (not sold comps)",
    NONE: "no market data",
}


@dataclass
class PriceEstimate:
    value: float | None
    n_comps: int
    comp_type: str
    confidence: float
    provider: str
    newest_days: float | None = None
    spread: float | None = None
    warnings: list[str] = field(default_factory=list)
    comps: list[dict] = field(default_factory=list)
    attribution: str | None = None
    cached: bool = False

    @property
    def label(self) -> str:
        base = LABELS.get(self.comp_type, self.comp_type)
        bits = [f"{base}: {self.n_comps} match{'es' if self.n_comps != 1 else ''}"]
        if self.provider:
            bits.append(self.provider)
        if self.cached and self.comp_type != CACHED_ESTIMATE:
            bits.append("cached")
        if self.newest_days is not None and self.comp_type == SOLD:
            bits.append(f"newest {self.newest_days:.0f}d ago")
        return ", ".join(bits)


class PricingProvider(Protocol):
    name: str
    comp_type: str

    def available(self) -> bool: ...

    def estimate(self, card: CardIdentity, exclude_item_id: str | None = None) -> PriceEstimate | None: ...


# ---------------------------------------------------------------------- helpers
def days_ago(d: str | None, today: date | None = None) -> float | None:
    if not d:
        return None
    today = today or datetime.now(timezone.utc).date()
    try:
        dd = date.fromisoformat(str(d)[:10])
    except ValueError:
        return None
    return float((today - dd).days)


def spread_ratio(prices: list[float]) -> float | None:
    if len(prices) < 4:
        return None
    qs = statistics.quantiles(prices, n=4)
    med = statistics.median(prices)
    return (qs[2] - qs[0]) / med if med else None


def trim_outliers(prices: list[float]) -> list[float]:
    """Drop obvious junk: anything under 30% or over 300% of the median."""
    if len(prices) < 4:
        return sorted(prices)
    med = statistics.median(prices)
    return sorted(p for p in prices if 0.3 * med <= p <= 3.0 * med)


def sold_confidence(n: int, newest_days: float | None, spread: float | None) -> float:
    if n >= 8:
        c = 0.95
    elif n >= 5:
        c = 0.85
    elif n >= 3:
        c = 0.72
    else:
        c = 0.45
    if newest_days is not None:
        if newest_days > 60:
            c *= 0.7
        elif newest_days > 30:
            c *= 0.85
    if spread is not None and spread > 0.6:
        c *= 0.85
    return round(c, 3)


def ask_confidence(n: int, spread: float | None, cap: float) -> float:
    if n >= 8:
        c = 0.58
    elif n >= 5:
        c = 0.52
    else:
        c = 0.45
    if spread is not None and spread > 0.6:
        c *= 0.85
    return round(min(c, cap), 3)
