"""Telegram alerts: formatting, tiers, sending (with retries), dedupe rules."""
from __future__ import annotations

import html
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable
from zoneinfo import ZoneInfo

import requests

from .http import RateLimited, request_with_retry
from .parser import CardIdentity
from .pricing.base import ACTIVE_ASK, CACHED_ESTIMATE, SOLD, PriceEstimate
from .profit import ProfitResult
from .scoring import ScoreResult

log = logging.getLogger(__name__)

TIER_HEAD = {
    "exceptional": "🔥 EXCEPTIONAL DEAL",
    "strong": "✅ STRONG DEAL",
    "investigate": "🔎 WORTH INVESTIGATING",
    "watchlist": "👀 WATCHLIST",
}
BASIS_NOTE = {
    SOLD: "based on actual sold comps",
    CACHED_ESTIMATE: "cached historical estimate - re-check comps",
    ACTIVE_ASK: "active-ask estimate, NOT sold comps - check 130point / eBay sold before buying",
}


def esc(s: object) -> str:
    return html.escape(str(s), quote=False)


def fmt_money(x: float | None) -> str:
    return "?" if x is None else f"${x:,.2f}"


def time_left(end: datetime, now: datetime) -> str:
    mins = int((end - now).total_seconds() // 60)
    if mins < 0:
        return "ended"
    h, m = divmod(mins, 60)
    return f"{h}h {m}m" if h else f"{m}m"


@dataclass
class Deal:
    item: dict
    card: CardIdentity
    est: PriceEstimate
    profit: ProfitResult
    score: ScoreResult
    kind: str                       # 'auction' | 'bin'
    best_offer: bool = False
    ship_known: bool = True
    end: datetime | None = None
    bidders: int | None = None
    price_drop_from: float | None = None
    query_id: str | None = None
    mode: str | None = None
    hold: bool = False
    realert_reason: str | None = None
    notes: list[str] = field(default_factory=list)


def format_deal(d: Deal, *, header: str, tz: ZoneInfo, now: datetime) -> str:
    c, e, p, s = d.card, d.est, d.profit, d.score
    head = TIER_HEAD.get(s.tier, s.tier.upper())
    if d.hold:
        lines = [f"<b>{esc(header)} · 📌 HOLD TARGET (at/under market) · deal score {s.score}</b>"]
    else:
        lines = [f"<b>{esc(header)} · {head} · {s.score}/100</b>"]
    if d.realert_reason:
        lines.append(f"<i>Update: {esc(d.realert_reason)}</i>")
    who = c.player or (c.player_guess.title() + " (not on watchlist)" if c.player_guess else "Player not identified")
    lines.append(f"<b>{esc(who)}</b> — {esc(c.describe())}{(' #' + esc(c.card_number)) if c.card_number else ''}")
    tags = []
    if c.insert:
        tags.append(c.insert.title())
    if c.parallel:
        tags.append(c.parallel.title())
    if c.print_run:
        tags.append(f"{c.serial_no}/{c.print_run}" if c.serial_no else f"/{c.print_run}")
    if c.rookie:
        tags.append("Rookie")
    if c.auto:
        tags.append("Auto")
    if c.memorabilia:
        tags.append("Patch/Relic")
    tags.append(c.grade_label)
    lines.append(" · ".join(esc(t) for t in tags))
    lines.append(f"<i>{esc(d.item.get('title', '')[:120])}</i>")
    if d.kind == "auction" and d.end is not None:
        bids = d.item.get("bidCount")
        bidtxt = f" · {bids} bid{'s' if bids != 1 else ''}" if bids is not None else ""
        if d.bidders is not None:
            bidtxt += f" / {d.bidders} bidder{'s' if d.bidders != 1 else ''}"
        lines.append(f"⏱ Auction ends {d.end.astimezone(tz):%-I:%M %p %Z} (in {time_left(d.end, now)}){bidtxt}")
        price_word = "Current bid"
    else:
        bo = " · Best Offer ON" if d.best_offer else ""
        lines.append(f"🛒 Buy It Now{bo}")
        price_word = "Price"
    ship = fmt_money(p.shipping) + ("" if d.ship_known else " (est.)")
    lines.append(f"{price_word} {fmt_money(p.price)} + {ship} ship = <b>{fmt_money(p.price + p.shipping)}</b>")
    if d.price_drop_from:
        lines.append(f"📉 Price dropped from {fmt_money(d.price_drop_from)}")
    lines.append(f"Market ~<b>{fmt_money(e.value)}</b> · {esc(e.label)} · confidence {e.confidence * 100:.0f}%")
    lines.append(f"<i>{esc(BASIS_NOTE.get(e.comp_type, ''))}</i>")
    lines.append(f"Net profit ~<b>{fmt_money(p.net_profit)}</b> · ROI {p.roi_pct:.0f}% "
                 f"(fees {fmt_money(p.ebay_fees)}, tax {fmt_money(p.purchase_tax)}, ship out {fmt_money(p.outbound)})")
    if d.kind == "auction":
        lines.append(f"🎯 Max bid <b>{fmt_money(p.max_bid)}</b> (max {fmt_money(p.max_buy)} incl. shipping)")
    elif d.best_offer:
        lines.append(f"🎯 Max offer <b>${p.max_offer:,.0f}</b> · max buy {fmt_money(p.max_buy)} incl. shipping")
    else:
        lines.append(f"🎯 Max buy {fmt_money(p.max_buy)} incl. shipping")
    notes = list(dict.fromkeys(s.reasons + d.notes + e.warnings))[:4]
    for n in notes:
        lines.append(f"⚠️ {esc(n)}")
    lines.append(esc(d.item.get("itemWebUrl", "")))
    if e.attribution:
        lines.append(f"<i>{esc(e.attribution)}</i>")
    return "\n".join(lines)


def format_simple(header: str, title: str, body: list[str], url: str = "") -> str:
    lines = [f"<b>{esc(header)} · {esc(title)}</b>"] + [esc(b) for b in body]
    if url:
        lines.append(esc(url))
    return "\n".join(lines)


class Telegram:
    def __init__(self, token: str, chat_id: str, *, dry_run: bool = False,
                 sink: Callable[[str], None] | None = None, session: requests.Session | None = None):
        token = token.strip()
        if token.lower().startswith("bot"):
            token = token[3:]
        self.token = token
        self.chat_id = chat_id.strip()
        self.dry_run = dry_run
        self.sink = sink
        self.session = session or requests.Session()
        self.sent = 0
        self.failed = 0

    @property
    def configured(self) -> bool:
        return bool(self.token and self.chat_id)

    def send(self, text: str) -> bool:
        if self.sink is not None:
            self.sink(text)
        if self.dry_run:
            self.sent += 1
            return True
        if not self.configured:
            # Never print the alert itself: workflow logs of a public repo are public, and alerts
            # are deal history.
            log.warning("Telegram secrets missing; alert not delivered (content not logged)")
            return False
        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        payload = {"chat_id": self.chat_id, "text": text[:4000], "parse_mode": "HTML",
                   "disable_web_page_preview": "true"}
        for attempt in range(3):
            try:
                r = request_with_retry("POST", url, session=self.session, max_retries=2, timeout=30, data=dict(payload))
            except (RateLimited, requests.RequestException) as exc:
                log.warning("Telegram send failed: %s", exc.__class__.__name__)
                time.sleep(2)
                continue
            if r.ok:
                self.sent += 1
                return True
            if r.status_code == 400 and "parse" in r.text.lower():
                payload.pop("parse_mode", None)  # formatting problem: resend as plain text
                continue
            log.warning("Telegram HTTP %s", r.status_code)
            break
        self.failed += 1
        return False

    def get_updates(self, offset: int | None = None, limit: int = 50) -> tuple[list[dict], str | None]:
        """New bot messages via getUpdates (no long polling). Returns (updates, error).

        error is 'webhook' when a webhook is set on the bot (Telegram then refuses getUpdates with
        HTTP 409), or a short reason for any other failure. Message text is never logged."""
        if self.dry_run or not self.configured:
            return [], None
        url = f"https://api.telegram.org/bot{self.token}/getUpdates"
        params = {"timeout": 0, "limit": limit, "allowed_updates": '["message"]'}
        if offset is not None:
            params["offset"] = offset
        try:
            r = request_with_retry("GET", url, session=self.session, max_retries=1, timeout=20, params=params)
        except (RateLimited, requests.RequestException) as exc:
            return [], exc.__class__.__name__
        if r.status_code == 409:
            return [], "webhook"
        if not r.ok:
            return [], f"HTTP {r.status_code}"
        try:
            data = r.json()
        except ValueError:
            return [], "bad JSON"
        if not data.get("ok"):
            return [], "not ok"
        return list(data.get("result") or []), None


def should_realert(prev: dict | None, *, price_total: float, score: int, drop_pct: float, score_jump: int) -> tuple[bool, str | None]:
    """Dedupe rule: alert once per listing; re-alert only on a material change."""
    if prev is None:
        return True, None
    old_total = (prev.get("price") or 0) + (prev.get("shipping") or 0)
    if not old_total:
        return False, None  # legacy record without a price: never re-alert
    if price_total <= old_total * (1 - drop_pct / 100):
        return True, f"price down {fmt_money(old_total)} → {fmt_money(price_total)}"
    if prev.get("score") is not None and score >= int(prev["score"]) + score_jump:
        return True, f"score up {prev['score']} → {score}"
    return False, None
