"""One scan run: commands -> track -> discover -> identify -> price -> profit -> score -> alert -> save.

Phase 1 (shadow mode): every priced card is also run through the new cost model
(sniper/costmodel.py) and the old vs new decision is stored in the candidates ledger table.
Deal alerts still follow the old rules; grade-flip alerts are held back until the bankroll
reaches grade_flip.alert_min_bankroll. Telegram commands update the ledger (sniper/ledger.py).

Run live (GitHub Actions):     python scanner.py
Dry run against fixtures:      python scanner.py --dry-run [--fixture tests/fixtures/dry_run.json]
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from .alerts import Deal, Telegram, format_deal, format_simple, should_realert
from .config import Config, secret
from .costmodel import CostModel, Evaluation
from .db import DB, migrate_legacy
from .ebay import (BudgetExhausted, CallBudget, EbayClient, has_best_offer, listing_price, listing_shipping,
                   money, parse_time, plan_run_budget)
from .ledger import CommandProcessor, shadow_report
from .monitor import auction_followups, weekly_recap
from .parser import CardIdentity, PlayerIndex, parse_title
from .pricing import PricingEngine
from .pricing.active_asks import ActiveAskProvider
from .pricing.base import NONE, SOLD, PriceEstimate
from .pricing.manual import ManualCompsProvider
from .pricing.soldcomps_io import SoldCompsIoProvider
from .profit import Fees, compute, grade_if_10
from .queries import PlannedSearch, build_queries, plan
from .scoring import score_deal
from .timeutil import iso_date, iso_utc

log = logging.getLogger("sniper")

ALERT_TIERS = ("exceptional", "strong", "investigate")


@dataclass
class Candidate:
    item: dict
    card: CardIdentity
    kind: str
    price: float
    ship: float
    ship_known: bool
    end: datetime | None
    created: datetime | None
    query_id: str
    mode: str
    hold_max: float | None = None
    prev: Any = None
    is_lot_search: bool = False

    @property
    def total(self) -> float:
        return self.price + self.ship


@dataclass
class RunSummary:
    calls: int = 0
    budget: int = 0
    searches: int = 0
    listings_seen: int = 0
    candidates: int = 0
    priced: int = 0
    with_value: int = 0
    alerts: int = 0
    grade_flips: int = 0
    lot_alerts: int = 0
    sleeper_alerts: int = 0
    last_calls: int = 0
    finals: int = 0
    shadow_quick: int = 0          # cards run through the new cost model (quick flip)
    shadow_grade: int = 0          # cards run through the new grade-flip EV
    shadow_disagree: int = 0       # old and new decision differ
    grade_flips_held: int = 0      # grade flips the old rules would have sent (shadow only)
    commands: int = 0
    skipped_reason: str | None = None
    pricing_stats: dict = field(default_factory=dict)
    zero_result_queries: list[str] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)


def _item_record(it: dict, card: CardIdentity, kind: str, price: float, ship: float, known: bool, query_id: str) -> dict:
    seller = it.get("seller") or {}
    try:
        fb = float(seller.get("feedbackPercentage")) if seller.get("feedbackPercentage") is not None else None
    except (TypeError, ValueError):
        fb = None
    return {"item_id": it["itemId"], "title": it.get("title"), "url": it.get("itemWebUrl"), "kind": kind,
            "best_offer": has_best_offer(it), "price": price, "shipping": ship, "ship_known": known,
            "bid_count": it.get("bidCount"), "bidders": it.get("uniqueBidderCount"),
            "watch_count": it.get("watchCount"), "end_time": it.get("itemEndDate"),
            "created_time": it.get("itemOriginDate") or it.get("itemCreationDate"),
            "seller": seller.get("username"), "seller_fb_pct": fb, "seller_fb_score": seller.get("feedbackScore"),
            "card_key": card.key(), "player": card.player or card.player_guess, "id_conf": card.id_confidence,
            "query_id": query_id}


def _seller_fb(it: dict) -> float | None:
    try:
        return float((it.get("seller") or {}).get("feedbackPercentage"))
    except (TypeError, ValueError):
        return None


def projected_price(c: Candidate, market: float, now: datetime, cfg: Config) -> float:
    """Auctions climb toward market value. Score them on a projected close, not a $1 opening bid."""
    if c.kind != "auction" or c.end is None or not market:
        return c.price
    mins = (c.end - now).total_seconds() / 60
    if mins <= float(cfg.get("scoring.auction_final_minutes", 15)):
        floor = 0.0
    elif mins <= 60:
        floor = float(cfg.get("scoring.auction_floor_60m", 0.5))
    else:
        floor = float(cfg.get("scoring.auction_floor_later", 0.65))
    return max(c.price, market * floor - c.ship)


def prescore(c: Candidate, engine: PricingEngine) -> tuple:
    """Order candidates for (scarce) comp lookups: free cached prices first, then cards that can
    actually make money (autos, numbered, graded, inserts, watchlist players), fresh BIN and
    soonest-ending auctions first."""
    card = c.card
    cached = engine.has_fresh_cache(card)
    value_signal = (2 if card.premium() else 0) + (1 if card.player else 0) + (1 if c.hold_max else 0)
    speed = 0.0
    if c.kind == "bin" and c.created is not None:
        speed = -((datetime.now(timezone.utc) - c.created).total_seconds() / 60)
    elif c.end is not None:
        speed = -((c.end - datetime.now(timezone.utc)).total_seconds() / 60)
    return (not cached, -value_signal, c.total < 8, -card.player_demand, -speed)


class Scanner:
    def __init__(self, cfg: Config, *, db: DB, ebay: Any, telegram: Telegram, now: datetime | None = None,
                 sold_providers: list | None = None):
        self.cfg = cfg
        self.db = db
        self.ebay = ebay
        self.tg = telegram
        self.now = now or datetime.now(timezone.utc)
        self.ts = self.now.timestamp()
        self.tz = ZoneInfo(cfg.get("timezone", "America/Detroit"))
        self.header = cfg.get("alert_header", "JUICED")
        self.players = PlayerIndex.from_watchlist(cfg.watchlist)
        self.excluded_brands = tuple(cfg.get("discovery.excluded_brands", []))
        self.fees = Fees.from_config(cfg)
        self.cost = CostModel.from_config(cfg)
        self.grade_alert_min_bankroll = float(cfg.get("grade_flip.alert_min_bankroll", 1000))
        self.tiers = cfg.get("scoring.tiers", {"exceptional": 90, "strong": 80, "investigate": 70, "watchlist": 50})
        self.summary = RunSummary()
        cat = str(cfg.get("ebay.category_singles", "261328"))
        unknown_ship = float(cfg.get("fees.unknown_shipping_estimate", 5.0))
        ask_kw = dict(category=cat, lowest_n=int(cfg.get("pricing.active_ask.lowest_n", 3)),
                      haircut_pct=float(cfg.get("pricing.active_ask.haircut_pct", 5)),
                      min_comps=int(cfg.get("pricing.min_comps", 3)),
                      max_confidence=float(cfg.get("pricing.active_ask.max_confidence", 0.58)),
                      unknown_ship=unknown_ship, excluded_brands=self.excluded_brands)
        manual = ManualCompsProvider(cfg.path(cfg.get("pricing.manual_comps_file", "config/manual_comps.yaml")),
                                     int(cfg.get("pricing.min_comps", 3)))
        ttl = cfg.get("pricing.cache_ttl_hours", {})
        asks = ActiveAskProvider(ebay, self.players, bucket="pricing", **ask_kw) if cfg.get("pricing.active_ask.enabled", True) else None
        self.sold_providers = sold_providers if sold_providers is not None else self._default_sold_providers()
        self.engine = PricingEngine(db, manual=manual, sold_providers=self.sold_providers, ask_provider=asks, ttl_hours=ttl)
        grade_asks = ActiveAskProvider(ebay, self.players, bucket="grade", **ask_kw)
        self.grade_engine = PricingEngine(db, manual=manual, sold_providers=[], ask_provider=grade_asks, ttl_hours=ttl)

    def _default_sold_providers(self) -> list:
        key = secret("SOLDCOMPS_API_KEY")
        if not key or not self.cfg.get("pricing.soldcomps_io.enabled", True):
            return []
        month = iso_date(self.now.date())[:7]
        return [SoldCompsIoProvider(
            key, self.players, results_limit=int(self.cfg.get("pricing.soldcomps_io.results_limit", 20)),
            min_comps=int(self.cfg.get("pricing.min_comps", 3)),
            monthly_budget=int(self.cfg.get("pricing.soldcomps_io.monthly_credit_budget", 1900)),
            credits_used_this_month=lambda: self.db.usage(month, "soldcomps_io"),
            record_credits=lambda c: self.db.add_usage(iso_date(self.now.date()), "soldcomps_io", c),
            excluded_brands=self.excluded_brands)]

    # ------------------------------------------------------------------ discovery
    def run_search(self, ps: PlannedSearch) -> list[dict]:
        q, mode = ps.query, ps.mode
        cfg = self.cfg
        cat = str(cfg.get("ebay.category_lots" if q.category == "lots" else "ebay.category_singles"))
        pmax = float(cfg.get("discovery.lot_price_max" if q.category == "lots" else "discovery.price_max", 100))
        if q.hold_max_price:
            pmax = max(pmax, float(q.hold_max_price))
        pmin = float(cfg.get("discovery.price_min", 3))
        limit = int(cfg.get("ebay.search_limit", 200))
        if mode == "auction_ending":
            end_before = self.now + timedelta(minutes=int(cfg.get("discovery.auction_window_min", 180)))
            return self.ebay.search("discovery", q.q, category_ids=cat, buying="AUCTION", sort="endingSoonest",
                                    price_max=pmax, end_before=end_before, limit=limit)
        lookback = int(cfg.get("discovery.bin_lookback_min", 25))
        since_min = ps.minutes_since if ps.minutes_since is not None else lookback
        since_min = min(max(since_min + 5, lookback), 24 * 60)   # incremental: since this search last ran
        start_after = self.now - timedelta(minutes=since_min)
        return self.ebay.search("discovery", q.q, category_ids=cat, buying="FIXED_PRICE", sort="newlyListed",
                                price_min=pmin, price_max=pmax, start_after=start_after, limit=limit)

    def to_candidate(self, it: dict, ps: PlannedSearch) -> Candidate | None:
        cfg = self.cfg
        if not it.get("itemId"):
            return None
        title = it.get("title", "")
        card = parse_title(title, self.players, self.excluded_brands)
        if card.excluded_brand or card.fake_flags:
            return None
        lowered = f" {title.lower()} "
        for term in cfg.get("discovery.excluded_terms", []):
            if card.is_lot and term in ("lot", "lots"):
                continue
            if re.search(rf"(?<![a-z]){re.escape(term)}(?![a-z])", lowered):
                return None
        opts = it.get("buyingOptions") or []
        if ps.mode == "auction_ending" or ("AUCTION" in opts and "FIXED_PRICE" not in opts):
            kind = "auction"
            price = listing_price(it)
        else:
            kind = "bin"   # Buy It Now (an auction that also offers BIN is judged on its BIN price here)
            price = money(it.get("price"))
        if price is None:
            return None
        ship, known = listing_shipping(it)
        if not known:
            ship = float(cfg.get("fees.unknown_shipping_estimate", 5.0))
        end = parse_time(it.get("itemEndDate"))
        created = parse_time(it.get("itemOriginDate") or it.get("itemCreationDate"))
        total = price + ship
        is_lot_search = ps.query.category == "lots"
        cap = float(cfg.get("discovery.lot_price_max" if is_lot_search else "discovery.price_max", 100))
        if ps.query.hold_max_price:
            cap = max(cap, float(ps.query.hold_max_price))
        if total >= cap or total < float(cfg.get("discovery.price_min", 3)):
            return None
        if kind == "auction":
            if end is None:
                return None
            mins = (end - self.now).total_seconds() / 60
            if not 0 < mins <= int(cfg.get("discovery.auction_window_min", 180)):
                return None
        hold_max = ps.query.hold_max_price
        for h in cfg.get("holds", []) or []:
            words = str(h.get("query", "")).lower().split()
            if words and all(re.search(rf"(?<![a-z]){re.escape(w)}(?![a-z])", lowered) for w in words):
                hold_max = max(hold_max or 0, float(h.get("max_price", cap)))
        return Candidate(it, card, kind, price, ship, known, end, created, ps.query.id, ps.mode,
                         hold_max=hold_max, is_lot_search=is_lot_search)

    def discover(self, budget_calls: int) -> dict[str, Candidate]:
        queries = build_queries(self.cfg, self.players)
        searches = plan(queries, self.db.query_stats(), self.ts, budget_calls, seed=str(int(self.ts // 900)))
        cands: dict[str, Candidate] = {}
        for ps in searches:
            try:
                items = self.run_search(ps)
            except BudgetExhausted:
                break
            self.summary.searches += 1
            self.summary.listings_seen += len(items)
            n_c = 0
            for it in items:
                iid = it.get("itemId")
                if not iid or iid in cands:
                    continue
                c = self.to_candidate(it, ps)
                if c is None:
                    continue
                cands[iid] = c
                n_c += 1
            self.db.record_query(ps.query.id, ps.mode, self.ts, len(items), n_c)
            st = self.db.query_stats().get((ps.query.id, ps.mode))
            if st is not None and st["runs"] >= 5 and st["results"] == 0:
                self.summary.zero_result_queries.append(ps.query.id)
        for iid, c in cands.items():
            rec = _item_record(c.item, c.card, c.kind, c.price, c.ship, c.ship_known, c.query_id)
            c.prev = self.db.upsert_listing(rec, self.ts)
        self.summary.candidates = len(cands)
        return cands

    # ------------------------------------------------------------------ evaluation
    def evaluate(self, c: Candidate, allow_calls: bool) -> Deal | None:
        est = self.engine.price(c.card, exclude_item_id=c.item["itemId"], allow_calls=allow_calls)
        self.summary.priced += 1
        if est.value is None:
            return None
        self.summary.with_value += 1
        return self._build_deal(c, est)

    def verify_with_sold(self, pairs: list[tuple[Candidate, Deal]]) -> list[tuple[Candidate, Deal]]:
        """Second pass: spend scarce sold-comp lookups on the best-looking ask-priced deals only."""
        if not self.sold_providers:
            return pairs
        min_pre = float(self.cfg.get("pricing.soldcomps_io.min_prescore", 70))
        max_n = int(self.cfg.get("pricing.soldcomps_io.max_per_run", 2))
        todo = [i for i, (c, d) in enumerate(pairs)
                if d.est.comp_type != SOLD and d.profit.meets_thresholds and d.score.raw >= min_pre
                and self.db.last_alert(c.item["itemId"]) is None]
        todo.sort(key=lambda i: -pairs[i][1].score.raw)
        out = list(pairs)
        for i in todo[:max_n]:
            c, d = out[i]
            sold = self.engine.verify_sold(c.card)
            if sold is not None and sold.value is not None:
                out[i] = (c, self._build_deal(c, sold))
        return out

    def save_score(self, d: Deal) -> None:
        self.db.add_score(d.item["itemId"], self.ts, {
            "score": d.score.score, "tier": d.score.tier, "market_value": d.est.value,
            "comp_type": d.est.comp_type, "n_comps": d.est.n_comps, "confidence": d.est.confidence,
            "net_profit": d.profit.net_profit, "roi": d.profit.roi_pct, "max_buy": d.profit.max_buy})

    # ------------------------------------------------------------------ shadow (Phase 1)
    def _shadow_record(self, c: Candidate, plan: str, market: float | None, comp_type: str | None,
                       old_decision: str, old_net: float | None, old_max_bid: float | None,
                       ev: Evaluation) -> None:
        self.db.upsert_candidate({
            "item_id": c.item["itemId"], "plan": plan, "title": c.item.get("title"), "url": c.item.get("itemWebUrl"),
            "kind": c.kind, "card_key": c.card.key(), "price": c.price, "shipping": c.ship, "market_value": market,
            "comp_type": comp_type, "old_decision": old_decision,
            "old_net": round(old_net, 2) if old_net is not None else None,
            "old_max_bid": round(old_max_bid, 2) if old_max_bid is not None else None,
            "new_decision": ev.decision, "new_reason": "; ".join(ev.reasons)[:200] or None, "new_net": ev.net,
            "new_roi": ev.roi_pct, "new_max_bid": ev.max_bid, "best_net": ev.best_net, "worst_net": ev.worst_net,
            "cash_required": ev.cash_required, "pct_bankroll": ev.pct_of_bankroll, "days_to_cash": ev.days_to_cash,
            "details": {"outcomes": ev.outcomes, "grading": ev.grading} if ev.outcomes else None}, self.ts)
        if old_decision != ev.decision:
            self.summary.shadow_disagree += 1

    def shadow_quick(self, c: Candidate, d: Deal) -> Evaluation | None:
        """New quick-flip numbers beside the old ones. Logged only; alerts are unchanged."""
        if d.est.value is None:
            return None
        ev = self.cost.quick_flip(c.price, c.ship, d.est.value)   # numbers at the current price
        old = "alert" if (d.score.tier in ALERT_TIERS or d.hold) else "pass"
        # Judge like the old rules do: auctions at their projected close, same score/confidence gate
        # (minus the old money cap), and never when the current bid is already over the max bid.
        proj = projected_price(c, d.est.value, self.now, self.cfg)
        gate = self.cost.quick_flip(proj, c.ship, d.est.value) if proj != c.price else ev
        reasons = list(gate.reasons)
        if proj != c.price and reasons:
            reasons = [f"at projected close ${proj + c.ship:,.2f}: " + "; ".join(reasons)]
        score_wo_money_cap = min(d.score.raw, 50 + 50 * d.est.confidence)
        if score_wo_money_cap < float(self.tiers.get("investigate", 70)):
            reasons.append(f"score {score_wo_money_cap:.0f} below alert tier")
        if c.kind == "auction" and ev.max_bid <= c.price:
            reasons.append("current bid already above max bid")
        if d.hold:
            reasons = ["hold target (old rule kept)"]
            ev.decision = "alert"
        else:
            ev.decision = "pass" if reasons else "alert"
        ev.reasons = reasons
        self._shadow_record(c, "quick", d.est.value, d.est.comp_type, old, d.profit.net_profit, d.profit.max_bid, ev)
        self.summary.shadow_quick += 1
        return ev

    def _build_deal(self, c: Candidate, est: PriceEstimate) -> Deal:
        assert est.value is not None
        proj = projected_price(c, est.value, self.now, self.cfg)
        pr_now = compute(c.price, c.ship, est.value, self.fees)
        pr_proj = compute(proj, c.ship, est.value, self.fees) if proj != c.price else pr_now
        sc = score_deal(c.card, est, pr_proj, tiers=self.tiers, seller_fb_pct=_seller_fb(c.item),
                        watch_count=c.item.get("watchCount"), ship_known=c.ship_known,
                        is_auction=c.kind == "auction", bid_count=c.item.get("bidCount"))
        notes = []
        if proj != c.price:
            notes.append(f"scored at a projected close of ${proj + c.ship:,.2f} (auction still has time)")
        if c.kind == "auction" and c.item.get("bidCount") == 0 and (c.item.get("watchCount") or 0) >= 5:
            notes.append(f"low activity: 0 bids, {c.item['watchCount']} watchers")
        mp = c.item.get("marketingPrice") or {}
        drop_from = None
        orig = (mp.get("originalPrice") or {}).get("value") if isinstance(mp, dict) else None
        if orig:
            try:
                drop_from = float(orig) + c.ship
            except ValueError:
                drop_from = None
        if c.prev is not None and c.prev["price"] and c.kind == "bin" and c.prev["price"] > c.price:
            drop_from = max(drop_from or 0, c.prev["price"] + (c.prev["shipping"] or 0))
        if c.kind == "auction" and pr_now.max_bid <= c.price:
            sc = dataclasses.replace(sc, score=min(sc.score, int(self.tiers.get("investigate", 70)) - 1),
                                     tier="watchlist", reasons=sc.reasons + ["current bid already above max bid"])
        return Deal(item=c.item, card=c.card, est=est, profit=pr_now, score=sc, kind=c.kind,
                    best_offer=has_best_offer(c.item), ship_known=c.ship_known, end=c.end,
                    bidders=c.item.get("uniqueBidderCount"), price_drop_from=drop_from,
                    query_id=c.query_id, mode=c.mode, hold=False, notes=notes)

    def hold_check(self, c: Candidate, deal: Deal | None) -> Deal | None:
        """Long-term holds (settings.yaml -> holds): alert at or under market, not only well under."""
        if not c.hold_max or deal is None or deal.est.value is None:
            return None
        if c.total <= deal.est.value and c.total <= c.hold_max and deal.score.tier not in ALERT_TIERS:
            return dataclasses.replace(deal, hold=True,
                                       score=dataclasses.replace(deal.score, tier="investigate"))
        return None

    def _cached_grade_value(self, card: CardIdentity, grade: str) -> float | None:
        """PSA 9 / 8 value if the pricing engine already has it (no API call)."""
        est = self.grade_engine.cached_or_manual(dataclasses.replace(card, grader="psa", grade=grade))
        return est.value if est is not None and est.value else None

    def grade_flip(self, c: Candidate, raw_value: float | None) -> tuple[str, float, Evaluation] | None:
        cfg = self.cfg
        card = c.card
        if card.graded or card.is_lot or not cfg.get("grade_flip.enabled", True):
            return None
        if not (card.auto or card.print_run or c.total >= float(cfg.get("grade_flip.min_cost", 10))):
            return None
        g = dataclasses.replace(card, grader="psa", grade="10")
        est = self.grade_engine.price(g, exclude_item_id=c.item["itemId"],
                                      allow_calls=self.ebay.budget.remaining("grade") > 0)
        if est.value is None:
            return None
        cost = c.total
        min_if_10 = float(cfg.get("grade_flip.min_profit_if_10", 40))
        profit_10, max_total = grade_if_10(c.price, c.ship, est.value, self.fees, min_if_10)
        max_bid = max_total - c.ship
        old_ok = not (est.value < float(cfg.get("grade_flip.min_multiple", 3)) * cost or profit_10 < min_if_10
                      or max_bid <= c.price)
        # Phase 1: expected value over PSA 10/9/8/7-or-lower, logged beside the old "if it's a 10" rule.
        ev = self.cost.grade_flip(c.price, c.ship, est.value, raw_value=raw_value,
                                  psa9=self._cached_grade_value(card, "9"), psa8=self._cached_grade_value(card, "8"))
        self._shadow_record(c, "grade", est.value, est.comp_type, "alert" if old_ok else "pass", profit_10,
                            max(0.0, max_bid), ev)
        self.summary.shadow_grade += 1
        if not old_ok:
            return None
        raw_txt = f"raw ~${raw_value:,.0f} · " if raw_value else ""
        when = (f"Auction ends {c.end.astimezone(self.tz):%-I:%M %p %Z} · {c.item.get('bidCount', 0)} bids"
                if c.kind == "auction" and c.end else "Buy It Now" + (" · Best Offer ON" if has_best_offer(c.item) else ""))
        body = [
            c.item.get("title", "")[:120],
            when,
            f"Price ${c.price:,.2f} + ${c.ship:,.2f} ship",
            f"{raw_txt}PSA 10 ~${est.value:,.0f} ({est.label})",
            f"If it gets a 10: net ~${profit_10:,.0f} after fees, tax and ${self.fees.grading_cost:.0f} grading",
            f"Max {'bid' if c.kind == 'auction' else 'buy'} ${max_bid:,.0f} - needs a 10: check centering/corners in photos",
            f"Expected (all grades): net ~${ev.net:,.0f}, best ${ev.best_net:,.0f}, worst ${ev.worst_net:,.0f}; "
            f"needs ${ev.cash_required:,.0f} ({ev.pct_of_bankroll:.0f}% of bankroll) for ~{ev.days_to_cash} days; "
            f"EV max bid ${ev.max_bid:,.0f}",
            "PSA 10 value is an active-ask estimate, NOT sold comps. Verify on 130point / PSA APR.",
        ]
        return format_simple(self.header, "💎 GRADE FLIP (investigate)", body, c.item.get("itemWebUrl", "")), max_total, ev

    # ------------------------------------------------------------------ alerting
    def _alerts_today(self, kinds: tuple[str, ...]) -> int:
        start_local = self.now.astimezone(self.tz).replace(hour=0, minute=0, second=0, microsecond=0)
        return self.db.count_alerts_since(start_local.timestamp(), kinds)

    def send_deals(self, deals: list[Deal]) -> None:
        cfg = self.cfg
        per_run = int(cfg.get("alerts.max_per_run", 4))
        per_day = int(cfg.get("alerts.max_per_day", 25))
        order = ["exceptional", "strong", "investigate"]
        min_tier = str(cfg.get("alerts.min_tier", "investigate"))
        allowed = set(order[:order.index(min_tier) + 1]) if min_tier in order else set(order)
        deals = [d for d in deals if d.score.tier in allowed or (d.hold and "investigate" in allowed)]
        sent_today = self._alerts_today(("deal",))
        tier_rank = {"exceptional": 0, "strong": 1, "investigate": 2}
        deals.sort(key=lambda d: (tier_rank.get(d.score.tier, 9), -d.score.score))
        for d in deals:
            if self.summary.alerts >= per_run or sent_today >= per_day:
                log.info("alert cap reached; %d deals held back", len(deals) - self.summary.alerts)
                break
            prev = self.db.last_alert(d.item["itemId"])
            ok, reason = should_realert(dict(prev) if prev is not None else None,
                                        price_total=d.profit.price + d.profit.shipping, score=d.score.score,
                                        drop_pct=float(cfg.get("alerts.realert_price_drop_pct", 10)),
                                        score_jump=int(cfg.get("alerts.realert_score_jump", 10)))
            if not ok:
                continue
            d.realert_reason = reason
            msg = format_deal(d, header=self.header, tz=self.tz, now=self.now)
            if self.tg.send(msg):
                self.summary.alerts += 1
                sent_today += 1
                self.summary.messages.append(msg)
                self.db.add_alert({"item_id": d.item["itemId"], "kind": "deal", "tier": "hold" if d.hold else d.score.tier,
                                   "score": d.score.score, "price": d.profit.price, "shipping": d.profit.shipping,
                                   "max_buy": d.profit.max_buy, "market_value": d.est.value,
                                   "comp_type": d.est.comp_type,
                                   "end_time": iso_utc(d.end) if (d.kind == "auction" and d.end) else None,
                                   "title": d.item.get("title"), "url": d.item.get("itemWebUrl")}, self.ts)
                self.db.credit_query_alert(d.query_id, d.mode)

    def speculative_alerts(self, cands: list[Candidate], deal_ids: set[str]) -> None:
        """Lots and 'sleepers' (unidentified premium cards priced like base). Hard daily caps."""
        cfg = self.cfg
        lot_cfg = cfg.get("alerts.lot_alerts", {}) or {}
        sl_cfg = cfg.get("alerts.sleeper_alerts", {}) or {}
        lots_today = self._alerts_today(("lot",))
        sleepers_today = self._alerts_today(("sleeper",))
        for c in sorted(cands, key=lambda c: c.total):
            iid = c.item["itemId"]
            if iid in deal_ids or self.db.last_alert(iid) is not None:
                continue
            card = c.card
            if c.is_lot_search or card.is_lot:
                if not lot_cfg.get("enabled", True) or lots_today >= int(lot_cfg.get("max_per_day", 3)):
                    continue
                if not (card.player and (card.auto or card.print_run or card.graded)):
                    continue
                body = [c.item.get("title", "")[:120],
                        f"{'Auction' if c.kind == 'auction' else 'Buy It Now'} · ${c.price:,.2f} + ${c.ship:,.2f} ship",
                        f"Mentions {card.player} plus {'auto' if card.auto else 'numbered' if card.print_run else 'graded'} card(s).",
                        "No market estimate for lots: open the photos and price the key cards yourself."]
                kind, title = "lot", "📦 LOT WORTH A LOOK (investigate)"
                lots_today += 1
            else:
                if not sl_cfg.get("enabled", True) or sleepers_today >= int(sl_cfg.get("max_per_day", 3)):
                    continue
                if card.player or c.total > float(sl_cfg.get("max_price", 15)):
                    continue
                low_serial = card.print_run is not None and card.print_run <= int(sl_cfg.get("max_print_run", 25))
                if not (low_serial or (card.auto and card.rookie)):
                    continue
                body = [c.item.get("title", "")[:120],
                        f"{'Auction' if c.kind == 'auction' else 'Buy It Now'} · ${c.price:,.2f} + ${c.ship:,.2f} ship",
                        f"Unidentified player but {'serial /' + str(card.print_run) if low_serial else 'rookie auto'} at a base-card price.",
                        "Sloppy title: check the photos for who it is before pricing."]
                kind, title = "sleeper", "🕵️ POSSIBLE SLEEPER (investigate)"
                sleepers_today += 1
            msg = format_simple(self.header, title, body, c.item.get("itemWebUrl", ""))
            if self.tg.send(msg):
                self.summary.messages.append(msg)
                self.db.add_alert({"item_id": iid, "kind": kind, "tier": "investigate", "price": c.price,
                                   "shipping": c.ship, "title": c.item.get("title"), "url": c.item.get("itemWebUrl")}, self.ts)
                if kind == "lot":
                    self.summary.lot_alerts += 1
                else:
                    self.summary.sleeper_alerts += 1

    # ------------------------------------------------------------------ main
    def run(self) -> RunSummary:
        cfg = self.cfg
        budget: CallBudget = self.ebay.budget
        self.summary.budget = budget.total

        # 0. Telegram commands (/bought /sold /skip /graded /ledger) -> ledger. No eBay calls.
        if cfg.get("shadow.commands", True):
            cp = CommandProcessor(self.db, self.tg, self.cost, self.now, header=self.header,
                                  grading_tier=str(cfg.get("grading.selected_tier", "value")),
                                  grading_company=str(cfg.get("grading.company", "psa")))
            self.summary.commands = cp.poll()["processed"]

        # 1. tracking: last calls + final prices for alerted auctions
        fu = auction_followups(self.db, self.ebay, self.tg, self.now, header=self.header, tz=self.tz,
                               last_call_min=int(cfg.get("alerts.last_call_min", 20)))
        self.summary.last_calls, self.summary.finals = fu["last_calls"], fu["finals"]
        budget.release("tracking")

        # 2. discovery
        cands = self.discover(budget.remaining("discovery"))
        budget.release("discovery")

        # 3. identify + price + score (singles only)
        min_id = float(cfg.get("thresholds.min_id_confidence", 0.5))
        singles = [c for c in cands.values() if not (c.is_lot_search or c.card.is_lot)]
        priceable = [c for c in singles if c.card.id_confidence >= min_id and not c.card.condition_flags]
        priceable.sort(key=lambda c: prescore(c, self.engine))
        deals: list[Deal] = []
        flips: list[tuple[Candidate, str, float, Evaluation]] = []
        raw_values: dict[str, float] = {}
        pairs: list[tuple[Candidate, Deal]] = []
        for c in priceable:
            d = self.evaluate(c, allow_calls=budget.remaining("pricing") > 0)
            if d is not None:
                pairs.append((c, d))
        pairs = self.verify_with_sold(pairs)
        for c, d in pairs:
            self.save_score(d)
            self.shadow_quick(c, d)
            raw_values[c.item["itemId"]] = d.est.value or 0
            if d.score.tier in ALERT_TIERS:
                deals.append(d)
            else:
                h = self.hold_check(c, d)
                if h is not None:
                    deals.append(h)
        budget.release("pricing")

        # 4. grade flips (raw cards whose PSA 10 sells for 3x+)
        deal_ids = {d.item["itemId"] for d in deals}
        for c in priceable:
            if budget.remaining("grade") <= 0 and not self.grade_engine.has_fresh_cache(
                    dataclasses.replace(c.card, grader="psa", grade="10")):
                continue
            iid = c.item["itemId"]
            if iid in deal_ids or self.db.last_alert(iid) is not None:
                continue
            res = self.grade_flip(c, raw_values.get(iid))
            if res:
                flips.append((c, res[0], res[1], res[2]))
        budget.release("grade")

        # 5. alerts
        self.send_deals(deals)
        # Grade flips are shadow only until the bankroll can carry them; above it the EV rules decide.
        if self.cost.bankroll < self.grade_alert_min_bankroll:
            self.summary.grade_flips_held = len(flips)
            flips = []
        else:
            flips = [f for f in flips if f[3].decision == "alert"]
        flips_left = max(0, int(cfg.get("grade_flip.max_per_day", 5)) - self._alerts_today(("grade",)))
        for c, msg, gmax, _ev in flips[:min(2, flips_left)]:
            if self.tg.send(msg):
                self.summary.grade_flips += 1
                self.summary.messages.append(msg)
                self.db.add_alert({"item_id": c.item["itemId"], "kind": "grade", "tier": "investigate",
                                   "price": c.price, "shipping": c.ship, "max_buy": gmax,
                                   "end_time": iso_utc(c.end) if (c.kind == "auction" and c.end) else None,
                                   "title": c.item.get("title"), "url": c.item.get("itemWebUrl")}, self.ts)
        self.speculative_alerts(list(cands.values()), deal_ids | {f[0].item["itemId"] for f in flips})

        # 6. weekly recap
        rc = cfg.get("alerts.weekly_recap", {}) or {}
        weekly_recap(self.db, self.tg, self.now, header=self.header, tz=self.tz,
                     weekday=int(rc.get("weekday", 6)), hour=int(rc.get("hour", 20)))

        # 7. daily old-vs-new shadow comparison
        dr = cfg.get("shadow.daily_report", {}) or {}
        if dr.get("enabled", True):
            shadow_report(self.db, self.tg, self.now, header=self.header, tz=self.tz, hour=int(dr.get("hour", 20)),
                          bankroll=self.cost.bankroll, grade_min_bankroll=self.grade_alert_min_bankroll)

        self.summary.calls = self.ebay.calls_made
        self.summary.pricing_stats = dict(self.engine.stats)
        return self.summary


# ---------------------------------------------------------------------- entry point
def setup_logging(verbose: bool = False) -> None:
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stdout)


def main(argv: list[str] | None = None, *, sink: Callable[[str], None] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Juiced Sports Cards deal scanner")
    ap.add_argument("--dry-run", action="store_true", help="use recorded fixture data; no eBay/Telegram calls")
    ap.add_argument("--fixture", default=None, help="fixture JSON for --dry-run")
    ap.add_argument("--db", default=None, help="SQLite path (default state/sniper.db)")
    ap.add_argument("--settings", default=None)
    ap.add_argument("--watchlist", default=None)
    ap.add_argument("--force", action="store_true", help="ignore the minimum interval between runs")
    ap.add_argument("--budget", type=int, default=None, help="override eBay calls for this run")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args(argv)
    setup_logging(args.verbose)
    cfg = Config.load(args.settings, args.watchlist)
    now = datetime.now(timezone.utc)
    root = cfg.root
    if args.dry_run:
        db_path = args.db or str(root / "dry_run_output" / "dry_run.db")
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        if Path(db_path).exists() and not args.db:
            Path(db_path).unlink()
    else:
        db_path = args.db or str(root / "state" / "sniper.db")
    db = DB(db_path)
    if not args.dry_run:
        migrate_legacy(db, root, now.timestamp())

    force = args.force or os.environ.get("FORCE_RUN", "").lower() == "true"
    last = db.last_run_ts()
    min_gap = float(cfg.get("ebay.min_run_interval_min", 10))
    if not args.dry_run and not force and last and (now.timestamp() - last) < min_gap * 60:
        log.info("Last run was %.1f min ago (< %s); skipping to protect the API budget.",
                 (now.timestamp() - last) / 60, min_gap)
        db.close()
        return 0

    split = cfg.get("ebay.budget_split_pct", {}) or {}
    daily = int(cfg.get("ebay.daily_call_limit", 5000))
    tgt = float(cfg.get("ebay.daily_target_pct", 90))
    runs = int(cfg.get("ebay.runs_per_day", 96))
    max_run = int(cfg.get("ebay.max_calls_per_run", 0))
    today = iso_date(now.date())

    sold_override = None
    if args.dry_run:
        fixture_path = args.fixture or str(root / "tests" / "fixtures" / "dry_run.json")
        from .fixtures import FixtureEbayClient, FixtureSoldCompsProvider, _resolve_time
        fixture = json.loads(Path(fixture_path).read_text())
        total = args.budget or plan_run_budget(daily, tgt, runs, max_run, None, now)
        budget = CallBudget(total, split)
        ebay: Any = FixtureEbayClient(fixture, budget, now=now)
        tg = Telegram("", "", dry_run=True, sink=sink or (lambda m: print("\n" + m + "\n" + "-" * 60)))
        for a in fixture.get("seed_alerts", []):
            a = dict(a)
            if a.get("end_time"):
                a["end_time"] = _resolve_time(a["end_time"], now)
            db.add_alert(a, now.timestamp() - 3600)
        if fixture.get("soldcomps"):
            sold_override = [FixtureSoldCompsProvider(fixture["soldcomps"], PlayerIndex.from_watchlist(cfg.watchlist),
                                                      now, tuple(cfg.get("discovery.excluded_brands", [])))]
    else:
        cid, csec = secret("EBAY_CLIENT_ID"), secret("EBAY_CLIENT_SECRET")
        if not cid or not csec:
            log.error("EBAY_CLIENT_ID / EBAY_CLIENT_SECRET secrets are missing.")
            db.close()
            return 2
        budget = CallBudget(1, split)  # placeholder until we know the allowance
        ebay = EbayClient(cid, csec, budget, marketplace=cfg.get("ebay.marketplace", "EBAY_US"),
                          timeout=float(cfg.get("ebay.timeout_sec", 25)),
                          max_retries=int(cfg.get("ebay.max_retries", 3)),
                          us_only=bool(cfg.get("ebay.us_only", True)))
        remaining = ebay.rate_limit_remaining() if cfg.get("ebay.use_rate_limit_api", True) else None
        used_today = db.usage(today, "ebay")
        total = args.budget or plan_run_budget(daily, tgt, runs, max_run, used_today, now, remaining)
        ebay.budget = budget = CallBudget(total, split)
        log.info("eBay budget this run: %d calls (eBay says %s left today; local count %d used today)",
                 total, "?" if remaining is None else remaining, used_today)
        tg = Telegram(secret("TELEGRAM_BOT_TOKEN"), secret("TELEGRAM_CHAT_ID"), sink=sink)

    scanner = Scanner(cfg, db=db, ebay=ebay, telegram=tg, now=now, sold_providers=sold_override)
    try:
        s = scanner.run()
    finally:
        calls = getattr(ebay, "calls_made", 0)
        db.add_usage(today, "ebay", calls)
        db.add_run(now.timestamp(), calls=calls, searches=scanner.summary.searches,
                   listings=scanner.summary.listings_seen, candidates=scanner.summary.candidates,
                   priced=scanner.summary.priced, alerts=scanner.summary.alerts,
                   notes="dry-run" if args.dry_run else None)
        db.prune(now.timestamp(), cfg.get("history.retention_days", {}) or {})
        db.close()
    log.info("RUN SUMMARY: %s", json.dumps({k: v for k, v in dataclasses.asdict(s).items() if k != "messages"}))
    print(f"\nChecked {s.listings_seen} listings from {s.searches} searches, {s.candidates} candidates, "
          f"{s.priced} priced ({s.with_value} with a market estimate), {s.alerts} deal alerts, "
          f"{s.grade_flips} grade flips, {s.lot_alerts} lot / {s.sleeper_alerts} sleeper alerts, "
          f"{s.last_calls} last calls. eBay calls {s.calls}/{s.budget}.")
    print(f"Shadow (new cost model): {s.shadow_quick} quick flips and {s.shadow_grade} grade flips logged, "
          f"{s.shadow_disagree} old/new disagreements, {s.grade_flips_held} grade-flip alerts held back "
          f"(bankroll rule), {s.commands} Telegram commands.")
    if s.zero_result_queries:
        print("Searches that keep returning nothing (consider editing watchlist.yaml): "
              + ", ".join(sorted(set(s.zero_result_queries))[:10]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
