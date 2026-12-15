"""Phase 1 cost model: honest numbers for a quick flip or a grade flip (shadow mode).

Every input is in config/settings.yaml (fees, grading, bankroll, decision, grade_flip):

  purchase (all-in)  = (price + shipping) * (1 + purchase tax)
  sales tax collected = buyer sales tax % * (sale + buyer-paid shipping)
  eBay fees          = fee % * (sale + buyer shipping + sales tax collected)
                       + promoted % * (sale + buyer shipping) + per-order fee ($0.30 if <= $10, else $0.40)
  net proceeds       = sale + buyer shipping - eBay fees - outbound shipping - supplies - return allowance
  net                = net proceeds - purchase (all-in) - grading fee - grader shipping (graded only)
  cash required      = purchase (all-in) + grading fee + grader shipping
  ROI                = net / cash required

Grade flip = expected value over PSA 10 / 9 / 8 / 7-or-lower. The PSA 10 chance is cut by a raw-copy
haircut and the difference counted as 7-or-lower (conservative). PSA 9 / 8 values come from cached
comps when we have them, else a fraction of the PSA 10 value; 7-or-lower is worth the raw value.

Max buy/bid is the highest pre-tax (price + shipping) that still clears the minimum net, the minimum
ROI and the bankroll cap. For a grade flip it is computed from the EXPECTED value, not "if it's a 10".
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from .config import Config

GRADES = ("psa10", "psa9", "psa8", "psa7_or_lower")


@dataclass
class SaleCosts:
    sale: float
    buyer_shipping: float
    sales_tax: float
    ebay_fees: float
    outbound: float
    supplies: float
    returns: float
    net_proceeds: float


@dataclass
class Evaluation:
    plan: str                    # 'quick' | 'grade'
    all_in: float                # purchase incl. shipping + tax
    grading: float               # grading fee + grader shipping (0 for quick flips)
    cash_required: float
    expected_proceeds: float     # expected net proceeds from the sale(s)
    net: float                   # expected net profit
    roi_pct: float
    best_net: float
    worst_net: float
    pct_of_bankroll: float
    days_to_cash: int
    max_buy: float               # max price + shipping (pre-tax)
    max_bid: float               # max price (auction bid / BIN price)
    decision: str                # 'alert' | 'pass'
    reasons: list[str] = field(default_factory=list)
    outcomes: dict = field(default_factory=dict)   # grade -> {p, value, net}

    def summary(self) -> dict:
        return {k: getattr(self, k) for k in ("plan", "all_in", "grading", "cash_required", "net", "roi_pct",
                                               "best_net", "worst_net", "pct_of_bankroll", "days_to_cash",
                                               "max_buy", "max_bid", "decision")}


def _r(x: float) -> float:
    return round(x + 0.0, 2)


def _down(x: float) -> float:
    """Round a maximum DOWN to the cent, so paying it never breaks a threshold."""
    return math.floor(x * 100 + 1e-6) / 100


@dataclass
class CostModel:
    fee_rate_pct: float = 13.25
    promoted_pct: float = 0.0
    per_order_small: float = 0.30
    per_order: float = 0.40
    small_order_max: float = 10.0
    sales_tax_pct: float = 6.0
    purchase_tax_pct: float = 6.0
    buyer_shipping: float = 0.0
    pwe_cost: float = 1.00
    bmwt_cost: float = 4.75
    pwe_threshold: float = 20.0
    supplies: float = 0.50
    return_allowance_pct: float = 3.0
    grading_fee: float = 39.99
    grading_shipping: float = 5.00
    turnaround_days: int = 120
    bankroll: float = 300.0
    max_cash_pct: float = 35.0
    quick_min_net: float = 8.0
    quick_min_roi_pct: float = 25.0
    quick_days_to_cash: int = 14
    grade_min_net: float = 25.0
    grade_min_roi_pct: float = 40.0
    grade_sell_days: int = 14
    probabilities: dict = field(default_factory=lambda: {"psa10": 0.25, "psa9": 0.40, "psa8": 0.20,
                                                         "psa7_or_lower": 0.15})
    raw_haircut: float = 0.80
    value_fraction: dict = field(default_factory=lambda: {"psa9": 0.45, "psa8": 0.30})
    low_fraction_if_no_raw: float = 0.12

    @classmethod
    def from_config(cls, cfg: Config) -> "CostModel":
        d = cls()
        g = lambda path, default: float(cfg.get(path, default))  # noqa: E731
        tiers = cfg.get("grading.tiers", {}) or {}
        tier = str(cfg.get("grading.selected_tier", "value"))
        fee = float(tiers[tier]) if tier in tiers else g("fees.grading_cost", d.grading_fee)
        probs = {**d.probabilities, **{k: float(v) for k, v in (cfg.get("grade_flip.probabilities", {}) or {}).items()}}
        fracs = {**d.value_fraction, **{k: float(v) for k, v in (cfg.get("grade_flip.value_fraction", {}) or {}).items()}}
        return cls(fee_rate_pct=g("fees.ebay_fvf_pct", d.fee_rate_pct),
                   promoted_pct=g("fees.promoted_pct", d.promoted_pct),
                   per_order_small=g("fees.ebay_per_order_fee_small", d.per_order_small),
                   per_order=g("fees.ebay_per_order_fee", d.per_order),
                   sales_tax_pct=g("fees.resale_tax_pct", d.sales_tax_pct),
                   purchase_tax_pct=g("fees.purchase_tax_pct", d.purchase_tax_pct),
                   buyer_shipping=g("fees.buyer_paid_shipping", d.buyer_shipping),
                   pwe_cost=g("fees.outbound_pwe_cost", d.pwe_cost),
                   bmwt_cost=g("fees.outbound_bmwt_cost", d.bmwt_cost),
                   pwe_threshold=g("fees.pwe_threshold", d.pwe_threshold),
                   supplies=g("fees.supplies_per_card", d.supplies),
                   return_allowance_pct=g("fees.return_allowance_pct", d.return_allowance_pct),
                   grading_fee=fee,
                   grading_shipping=g("fees.grading_shipping_per_card", d.grading_shipping),
                   turnaround_days=int(cfg.get("grading.turnaround_days", d.turnaround_days)),
                   bankroll=g("bankroll", d.bankroll),
                   max_cash_pct=g("decision.max_cash_pct_of_bankroll", d.max_cash_pct),
                   quick_min_net=g("decision.quick_flip.min_net", d.quick_min_net),
                   quick_min_roi_pct=g("decision.quick_flip.min_roi_pct", d.quick_min_roi_pct),
                   quick_days_to_cash=int(cfg.get("decision.quick_flip.days_to_cash", d.quick_days_to_cash)),
                   grade_min_net=g("decision.grade_flip.min_expected_net", d.grade_min_net),
                   grade_min_roi_pct=g("decision.grade_flip.min_roi_pct", d.grade_min_roi_pct),
                   grade_sell_days=int(cfg.get("decision.grade_flip.days_to_sell_after_grading", d.grade_sell_days)),
                   probabilities=probs, raw_haircut=g("grade_flip.raw_haircut", d.raw_haircut),
                   value_fraction=fracs,
                   low_fraction_if_no_raw=g("grade_flip.low_grade_fraction_if_no_raw", d.low_fraction_if_no_raw))

    # ------------------------------------------------------------------ building blocks
    @property
    def tax_mult(self) -> float:
        return 1 + self.purchase_tax_pct / 100

    @property
    def grading_total(self) -> float:
        return self.grading_fee + self.grading_shipping

    def all_in(self, price: float, shipping: float) -> float:
        return (price + shipping) * self.tax_mult

    def sell(self, sale: float, buyer_shipping: float | None = None, *, allowance: bool = True) -> SaleCosts:
        ship_in = self.buyer_shipping if buyer_shipping is None else buyer_shipping
        gross = sale + ship_in
        tax = gross * self.sales_tax_pct / 100
        per_order = self.per_order_small if gross <= self.small_order_max else self.per_order
        ebay = (gross + tax) * self.fee_rate_pct / 100 + gross * self.promoted_pct / 100 + per_order
        outbound = self.pwe_cost if sale < self.pwe_threshold else self.bmwt_cost
        returns = sale * self.return_allowance_pct / 100 if allowance else 0.0
        net = gross - ebay - outbound - self.supplies - returns
        return SaleCosts(_r(sale), _r(ship_in), _r(tax), _r(ebay), _r(outbound), _r(self.supplies), _r(returns), net)

    def cash_cap(self) -> float:
        return self.bankroll * self.max_cash_pct / 100

    def max_buy(self, expected_proceeds: float, extra_cash: float, min_net: float, min_roi_pct: float) -> float:
        """Highest pre-tax (price + shipping) clearing min net, min ROI and the bankroll cap."""
        cap_all_in = min(expected_proceeds - extra_cash - min_net,
                         expected_proceeds / (1 + min_roi_pct / 100) - extra_cash,
                         self.cash_cap() - extra_cash)
        return max(0.0, cap_all_in / self.tax_mult)

    def _decide(self, net: float, roi: float, cash: float, min_net: float, min_roi: float) -> tuple[str, list[str]]:
        reasons = []
        if net < min_net:
            reasons.append(f"net ${net:,.2f} < ${min_net:,.0f}")
        if roi < min_roi:
            reasons.append(f"ROI {roi:.0f}% < {min_roi:.0f}%")
        if cash > self.cash_cap() + 1e-9:
            reasons.append(f"needs ${cash:,.2f} = {cash / self.bankroll * 100:.0f}% of bankroll > {self.max_cash_pct:.0f}%")
        return ("pass" if reasons else "alert"), reasons

    # ------------------------------------------------------------------ plans
    def quick_flip(self, price: float, shipping: float, market_value: float) -> Evaluation:
        buy = self.all_in(price, shipping)
        proceeds = self.sell(market_value).net_proceeds
        net = proceeds - buy
        roi = net / buy * 100 if buy > 0 else 0.0
        decision, reasons = self._decide(net, roi, buy, self.quick_min_net, self.quick_min_roi_pct)
        mb = self.max_buy(proceeds, 0.0, self.quick_min_net, self.quick_min_roi_pct)
        return Evaluation("quick", _r(buy), 0.0, _r(buy), _r(proceeds), _r(net), round(roi, 1), _r(net), _r(net),
                          round(buy / self.bankroll * 100, 1) if self.bankroll else 0.0, self.quick_days_to_cash,
                          _down(mb), _down(max(0.0, mb - shipping)), decision, reasons)

    def grade_probabilities(self, pop: dict | None = None) -> dict[str, float]:
        """Chance of each grade for a raw copy. `pop` is a hook for PSA population data
        ({grade: count}); not available in Phase 1, so the configured defaults are used."""
        p = {k: max(0.0, float(self.probabilities.get(k, 0.0))) for k in GRADES}
        cut = p["psa10"] * (1 - self.raw_haircut)
        p["psa10"] -= cut
        p["psa7_or_lower"] += cut
        total = sum(p.values()) or 1.0
        return {k: v / total for k, v in p.items()}

    def grade_values(self, psa10: float, raw_value: float | None = None, psa9: float | None = None,
                     psa8: float | None = None) -> dict[str, float]:
        return {"psa10": psa10,
                "psa9": psa9 if psa9 else psa10 * float(self.value_fraction.get("psa9", 0.45)),
                "psa8": psa8 if psa8 else psa10 * float(self.value_fraction.get("psa8", 0.30)),
                "psa7_or_lower": raw_value if raw_value else psa10 * self.low_fraction_if_no_raw}

    def grade_flip(self, price: float, shipping: float, psa10: float, *, raw_value: float | None = None,
                   psa9: float | None = None, psa8: float | None = None, pop: dict | None = None) -> Evaluation:
        buy = self.all_in(price, shipping)
        grading = self.grading_total
        cash = buy + grading
        probs = self.grade_probabilities(pop)
        values = self.grade_values(psa10, raw_value, psa9, psa8)
        outcomes, proceeds = {}, 0.0
        for g in GRADES:
            net_g = self.sell(values[g]).net_proceeds
            proceeds += probs[g] * net_g
            outcomes[g] = {"p": round(probs[g], 3), "value": _r(values[g]), "net": _r(net_g - cash)}
        net = proceeds - cash
        roi = net / cash * 100 if cash > 0 else 0.0
        decision, reasons = self._decide(net, roi, cash, self.grade_min_net, self.grade_min_roi_pct)
        mb = self.max_buy(proceeds, grading, self.grade_min_net, self.grade_min_roi_pct)
        return Evaluation("grade", _r(buy), _r(grading), _r(cash), _r(proceeds), _r(net), round(roi, 1),
                          outcomes["psa10"]["net"], outcomes["psa7_or_lower"]["net"],
                          round(cash / self.bankroll * 100, 1) if self.bankroll else 0.0,
                          self.turnaround_days + self.grade_sell_days, _down(mb), _down(max(0.0, mb - shipping)),
                          decision, reasons, outcomes)

    def realized(self, purchase_all_in: float, sale: float, buyer_shipping: float | None, graded: bool) -> dict:
        """Actual profit on a logged sale (ledger). No return allowance: this is what really happened."""
        s = self.sell(sale, buyer_shipping, allowance=False)
        grading = self.grading_total if graded else 0.0
        net = s.net_proceeds - purchase_all_in - grading
        return {"ebay_fees": s.ebay_fees, "outbound": _r(s.outbound + s.supplies),
                "grading": _r(grading), "net": _r(net)}
