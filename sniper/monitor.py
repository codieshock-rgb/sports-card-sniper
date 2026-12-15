"""Auction follow-ups (LAST CALL, final prices) and the Sunday weekly recap.

Both features existed in the old scanner.py and are preserved here, now driven by the SQLite
alert history instead of watch.json.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .alerts import Telegram, esc, fmt_money, time_left
from .db import DB
from .ebay import BudgetExhausted, EbayClient, listing_price, listing_shipping, parse_time

log = logging.getLogger(__name__)


def auction_followups(db: DB, ebay: EbayClient | None, tg: Telegram, now: datetime, *, header: str,
                      tz: ZoneInfo, last_call_min: int) -> dict:
    out = {"last_calls": 0, "finals": 0}
    if ebay is None:
        return out
    for a in db.open_auction_alerts():
        end = parse_time(a["end_time"])
        if end is None:
            continue
        mins = (end - now).total_seconds() / 60
        try:
            if 0 < mins <= last_call_min and not a["last_call_sent"]:
                db.mark_last_call(a["id"])
                item = ebay.get_item("tracking", a["item_id"])
                if not item:
                    continue
                bid = listing_price(item)
                ship, known = listing_shipping(item)
                ship = ship or 0.0
                if bid is None:
                    continue
                bidders = item.get("uniqueBidderCount")
                db.update_bidders(a["item_id"], bidders)
                # new alerts store max_buy (price + shipping); rows migrated from watch.json stored the max bid
                limit = a["max_buy"]
                if limit is not None and a["tier"] != "legacy":
                    limit = limit - ship
                if limit is None:
                    verdict = "No max bid on file."
                elif bid < limit:
                    verdict = f"Still under your max bid {fmt_money(limit)}. Go time."
                else:
                    verdict = f"Over your max bid {fmt_money(limit)}. Skip it."
                bidtxt = f"{item.get('bidCount', 0)} bids" + (f" / {bidders} bidders" if bidders is not None else "")
                msg = "\n".join([
                    f"<b>{esc(header)} · ⏰ LAST CALL · ends {end.astimezone(tz):%-I:%M %p %Z} (in {time_left(end, now)})</b>",
                    esc((a["title"] or "")[:120]),
                    f"Bid {fmt_money(bid)} ({esc(bidtxt)}) + {fmt_money(ship)} ship",
                    esc(verdict),
                    esc(a["url"] or ""),
                ])
                tg.send(msg)
                out["last_calls"] += 1
            elif mins <= 0 and a["final_price"] is None and a["final_tries"] < 3:
                item = ebay.get_item("tracking", a["item_id"])
                if item:
                    bid = listing_price(item)
                    db.set_final(a["id"], bid, item.get("bidCount"))
                    db.set_listing_status(a["item_id"], "ended", bid)
                    out["finals"] += 1
                else:
                    db.set_final(a["id"], None, None)
        except BudgetExhausted:
            break
    return out


def weekly_recap(db: DB, tg: Telegram, now: datetime, *, header: str, tz: ZoneInfo,
                 weekday: int = 6, hour: int = 20, force: bool = False) -> bool:
    local = now.astimezone(tz)
    week = f"{local.isocalendar()[0]}-{local.isocalendar()[1]}"
    if not force and (local.weekday() != weekday or local.hour < hour or db.get_meta("last_weekly_report") == week):
        return False
    db.set_meta("last_weekly_report", week)
    since = (now - timedelta(days=7)).timestamp()
    recent = db.alerts_since(since)
    deals = [a for a in recent if a["kind"] == "deal"]
    flips = [a for a in recent if a["kind"] == "grade"]
    tiers: dict[str, int] = {}
    for a in deals:
        tiers[a["tier"] or "?"] = tiers.get(a["tier"] or "?", 0) + 1
    basis: dict[str, int] = {}
    for a in deals:
        basis[a["comp_type"] or "?"] = basis.get(a["comp_type"] or "?", 0) + 1
    closed = [a for a in recent if isinstance(a["final_price"], (int, float))]

    def limit(a) -> float | None:
        if a["max_buy"] is None:
            return None
        return a["max_buy"] - (a["shipping"] or 0) if a["tier"] != "legacy" else a["max_buy"]

    under = [a for a in closed if limit(a) is not None and a["final_price"] < limit(a)]
    best = sorted([a for a in under if a["market_value"]], key=lambda a: a["market_value"] - a["final_price"],
                  reverse=True)[:3]
    calls = db.conn.execute("SELECT COALESCE(SUM(calls),0) FROM runs WHERE ts>=?", (since,)).fetchone()[0]
    top_q = db.conn.execute("SELECT query_id, alerts FROM query_stats WHERE alerts>0 ORDER BY alerts DESC LIMIT 3").fetchall()
    lines = [f"<b>{esc(header)} · 📊 WEEKLY RECAP ({local:%b %-d})</b>",
             f"{len(deals)} deal alerts ({', '.join(f'{k}: {v}' for k, v in sorted(tiers.items())) or 'none'}), "
             f"{len(flips)} grade flips",
             f"Pricing basis: {', '.join(f'{k}: {v}' for k, v in sorted(basis.items())) or 'n/a'}",
             f"{len(under)} of {len(closed)} tracked auctions closed under max bid",
             f"eBay calls used this week: {int(calls):,}"]
    for a in best:
        lines.append(esc(f"- {(a['title'] or '')[:60]}: closed {fmt_money(a['final_price'])} vs market {fmt_money(a['market_value'])}"))
    if top_q:
        lines.append("Most productive searches: " + esc(", ".join(f"{r['query_id']} ({r['alerts']})" for r in top_q)))
    if not recent:
        lines.append("Quiet week, no alerts.")
    tg.send("\n".join(lines))
    return True
