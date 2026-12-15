"""0-100 deal score.

raw score = weighted mix of (points):
    profit dollars          25   ($40+ profit = full marks; log-ish curve so $5 cards can still score)
    ROI                     20   (150%+ = full)
    discount to market      15   (60%+ under = full)
    comp quality            15   (pricing confidence: count, recency, spread, sold vs ask)
    identification          10   (how sure we are what the card is)
    demand / liquidity       7   (watchlist tier demand 1-5, watchers)
    rarity                   5   (numbered, low serial, auto, SSP/case hit)
    listing / seller         3   (seller feedback, clear title)
  minus penalties: condition words, unknown shipping, few auction bidders info missing etc.

final score = min(raw score, 50 + 50 * pricing_confidence)
    -> active-ask estimates (confidence <= 0.58) can never exceed 79 ("worth investigating");
       only real sold comps can produce "strong" (80+) or "exceptional" (90+) alerts.
A deal that misses the profit/ROI thresholds is capped at 69 (watchlist, no alert).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from .parser import CardIdentity
from .pricing.base import PriceEstimate
from .profit import ProfitResult

TIER_ORDER = ["exceptional", "strong", "investigate", "watchlist", "skip"]


@dataclass
class ScoreResult:
    score: int
    tier: str
    raw: float
    cap: float
    parts: dict[str, float] = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)


def tier_for(score: float, tiers: dict) -> str:
    if score >= tiers.get("exceptional", 90):
        return "exceptional"
    if score >= tiers.get("strong", 80):
        return "strong"
    if score >= tiers.get("investigate", 70):
        return "investigate"
    if score >= tiers.get("watchlist", 50):
        return "watchlist"
    return "skip"


def _rarity(card: CardIdentity) -> float:
    pts = 0.0
    if card.print_run:
        pr = card.print_run
        pts += 5 if pr <= 10 else 4 if pr <= 25 else 3 if pr <= 99 else 2 if pr <= 250 else 1
    if card.auto:
        pts += 2
    if card.memorabilia:
        pts += 1
    if card.short_print or card.insert:
        pts += 1.5
    if card.rookie or card.first_bowman:
        pts += 1
    return min(5.0, pts)


def score_deal(card: CardIdentity, est: PriceEstimate, pr: ProfitResult, *, tiers: dict,
               seller_fb_pct: float | None = None, watch_count: int | None = None,
               ship_known: bool = True, is_auction: bool = False, bid_count: int | None = None) -> ScoreResult:
    parts: dict[str, float] = {}
    reasons: list[str] = []
    profit = max(0.0, pr.net_profit)
    parts["profit"] = 25 * min(1.0, math.log1p(profit) / math.log1p(40))
    parts["roi"] = 20 * min(1.0, max(0.0, pr.roi_pct) / 150)
    discount = 1 - ((pr.price + pr.shipping) / est.value) if est.value else 0
    parts["discount"] = 15 * min(1.0, max(0.0, discount) / 0.6)
    parts["comps"] = 15 * est.confidence
    parts["ident"] = 10 * card.id_confidence
    demand = card.player_demand / 5
    if watch_count:
        demand = min(1.0, demand + min(0.2, watch_count / 50))
    parts["demand"] = 7 * demand
    parts["rarity"] = _rarity(card)
    listing = 1.5 if card.id_confidence >= 0.7 else 0.5
    if seller_fb_pct is not None:
        listing += 1.5 if seller_fb_pct >= 99 else 0.8 if seller_fb_pct >= 97 else 0
    parts["listing"] = listing
    raw = sum(parts.values())

    if card.condition_flags:
        raw -= 15
        reasons.append("condition words in title: " + ", ".join(card.condition_flags[:3]))
    if not ship_known:
        raw -= 3
        reasons.append("shipping not shown (calculated) - estimated")
    if seller_fb_pct is not None and seller_fb_pct < 97:
        raw -= 5
        reasons.append(f"seller feedback {seller_fb_pct:.1f}%")
    if card.multi_player:
        raw -= 4
        reasons.append("more than one player in title")
    if is_auction and bid_count is not None and bid_count == 0:
        reasons.append("no bids yet (price will likely rise)")

    cap = 50 + 50 * est.confidence
    if est.value is None:
        cap = 0
    if not pr.meets_thresholds:
        cap = min(cap, tiers.get("investigate", 70) - 1)
        reasons.append(f"below thresholds (need ${pr.min_profit:.0f} profit and ROI floor)")
    final = max(0.0, min(raw, cap, 100.0))
    if raw > cap and est.value is not None and pr.meets_thresholds:
        reasons.append(f"score capped at {cap:.0f} by pricing confidence ({est.comp_type})")
    return ScoreResult(score=int(round(final)), tier=tier_for(final, tiers), raw=round(raw, 1), cap=round(cap, 1),
                       parts={k: round(v, 1) for k, v in parts.items()}, reasons=reasons)
