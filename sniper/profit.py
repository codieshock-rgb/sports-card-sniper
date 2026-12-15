"""Profit math: what a card really nets after every cost.

Model (all assumptions configurable in settings.yaml -> fees / thresholds):
  buy cost      = (price + shipping) * (1 + purchase tax)
  resale        = market value (what a buyer pays in total for the card, shipping included)
  eBay fee      = FVF% * resale * (1 + buyer sales tax)  [eBay charges its % on tax too]
                  + promoted% * resale + per-order fee ($0.30 if <= $10, else $0.40)
  outbound      = plain envelope under the PWE threshold, bubble mailer w/ tracking above it
  net profit    = resale - eBay fee - outbound - supplies - buy cost
  ROI           = net profit / buy cost
  max buy       = highest price + shipping that still clears BOTH min profit and min ROI
  max bid       = max buy - shipping   (auction)
  max offer     = max buy - shipping, rounded down (Best Offer)
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from .config import Config


@dataclass
class Fees:
    fvf_pct: float = 13.25
    per_order_small: float = 0.30
    per_order: float = 0.40
    resale_tax_pct: float = 6.0
    promoted_pct: float = 0.0
    purchase_tax_pct: float = 6.0
    pwe_cost: float = 1.00
    bmwt_cost: float = 4.75
    pwe_threshold: float = 20.0
    supplies: float = 0.50
    grading_cost: float = 25.0
    min_profit_bands: tuple[tuple[float, float], ...] = ((20, 5), (50, 10), (1e9, 15))
    min_roi_pct: float = 25.0

    @classmethod
    def from_config(cls, cfg: Config) -> "Fees":
        bands = cfg.get("thresholds.min_profit", None)
        parsed = tuple((float(b["max_cost"]), float(b["profit"])) for b in bands) if bands else cls.min_profit_bands
        return cls(fvf_pct=float(cfg.get("fees.ebay_fvf_pct", 13.25)),
                   per_order_small=float(cfg.get("fees.ebay_per_order_fee_small", 0.30)),
                   per_order=float(cfg.get("fees.ebay_per_order_fee", 0.40)),
                   resale_tax_pct=float(cfg.get("fees.resale_tax_pct", 6.0)),
                   promoted_pct=float(cfg.get("fees.promoted_pct", 0)),
                   purchase_tax_pct=float(cfg.get("fees.purchase_tax_pct", 6.0)),
                   pwe_cost=float(cfg.get("fees.outbound_pwe_cost", 1.0)),
                   bmwt_cost=float(cfg.get("fees.outbound_bmwt_cost", 4.75)),
                   pwe_threshold=float(cfg.get("fees.pwe_threshold", 20)),
                   supplies=float(cfg.get("fees.supplies_per_card", 0.5)),
                   grading_cost=float(cfg.get("fees.grading_cost", 25)),
                   min_profit_bands=tuple(sorted(parsed)),
                   min_roi_pct=float(cfg.get("thresholds.min_roi_pct", 25)))

    def min_profit_for(self, cost: float) -> float:
        for max_cost, profit in self.min_profit_bands:
            if cost <= max_cost:
                return profit
        return self.min_profit_bands[-1][1]


@dataclass
class ProfitResult:
    price: float
    shipping: float
    purchase_tax: float
    buy_cost: float
    resale: float
    ebay_fees: float
    outbound: float
    supplies: float
    net_resale: float
    net_profit: float
    roi_pct: float
    min_profit: float
    max_buy: float          # max price + shipping (pre-tax)
    max_bid: float          # for auctions
    max_offer: float        # for Best Offer
    meets_thresholds: bool


def net_resale(resale: float, fees: Fees, extra_cost: float = 0.0) -> tuple[float, float, float]:
    """(net after selling costs, ebay fees, outbound shipping) for a sale at `resale` total."""
    fvf = resale * (1 + fees.resale_tax_pct / 100) * fees.fvf_pct / 100
    promo = resale * fees.promoted_pct / 100
    per_order = fees.per_order_small if resale <= 10 else fees.per_order
    ebay = fvf + promo + per_order
    outbound = fees.pwe_cost if resale < fees.pwe_threshold else fees.bmwt_cost
    return resale - ebay - outbound - fees.supplies - extra_cost, ebay, outbound


def compute(price: float, shipping: float, market_value: float, fees: Fees, extra_cost: float = 0.0) -> ProfitResult:
    tax_rate = fees.purchase_tax_pct / 100
    cost_pre = price + shipping
    tax = cost_pre * tax_rate
    buy = cost_pre + tax
    net, ebay, outbound = net_resale(market_value, fees, extra_cost)
    profit = net - buy
    roi = (profit / buy * 100) if buy > 0 else 0.0
    min_p = fees.min_profit_for(cost_pre)
    max_buy = max_buy_for(net, fees)
    return ProfitResult(price=round(price, 2), shipping=round(shipping, 2), purchase_tax=round(tax, 2),
                        buy_cost=round(buy, 2), resale=round(market_value, 2), ebay_fees=round(ebay, 2),
                        outbound=round(outbound, 2), supplies=round(fees.supplies, 2), net_resale=round(net, 2),
                        net_profit=round(profit, 2), roi_pct=round(roi, 1), min_profit=min_p,
                        max_buy=round(max_buy, 2), max_bid=round(max(0.0, max_buy - shipping), 2),
                        max_offer=float(max(0, math.floor(max_buy - shipping))),
                        meets_thresholds=profit >= min_p and roi >= fees.min_roi_pct)


def max_buy_for(net: float, fees: Fees) -> float:
    """Largest pre-tax (price + shipping) that clears both the profit band and the ROI floor.

    The profit band depends on the cost itself, so walk the bands from cheapest up."""
    t = 1 + fees.purchase_tax_pct / 100
    r = 1 + fees.min_roi_pct / 100
    best = 0.0
    lower = 0.0
    for max_cost, min_p in fees.min_profit_bands:
        cap = min((net - min_p) / t, net / (r * t), max_cost)
        if cap >= lower:
            best = max(best, cap)
        lower = max_cost
    return max(0.0, best)


def grade_if_10(price: float, shipping: float, psa10_value: float, fees: Fees,
                min_profit_if_10: float) -> tuple[float, float]:
    """OLD grade-flip rule (kept for the shadow comparison): (net profit if it gets a PSA 10,
    max price + shipping that still leaves `min_profit_if_10`). Ignores lower grades and grader shipping."""
    net, _, _ = net_resale(psa10_value, fees)
    t = 1 + fees.purchase_tax_pct / 100
    profit_10 = net - (price + shipping) * t - fees.grading_cost
    max_total = (net - fees.grading_cost - min_profit_if_10) / t
    return profit_10, max_total
