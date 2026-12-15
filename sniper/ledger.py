"""Ledger: Telegram commands (/bought /sold /skip /graded /ledger) and the daily shadow report.

Commands are read once per run with getUpdates (so a reply can take up to ~15 minutes). Only
messages from TELEGRAM_CHAT_ID are accepted; anything else is skipped silently. Every update is
stored in telegram_updates and the offset in meta, so a command is applied once even if a run
dies half-way. Message text and amounts are never written to the (public) workflow log.

    /bought <item id | eBay link> <price> [shipping]    (or reply to an alert with /bought <price>)
    /sold <item id> <price> [buyer shipping]
    /skip <item id>
    /graded <item id> <grade>
    /ledger
"""
from __future__ import annotations

import logging
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from .alerts import Telegram, esc, fmt_money
from .costmodel import CostModel
from .db import DB

log = logging.getLogger(__name__)

HELP = ("Commands: /bought <item> <price> [ship] (or reply to an alert), /sold <item> <price> [ship], "
        "/skip <item>, /graded <item> <grade>, /ledger")
_MONEY = re.compile(r"^\$?(\d+(?:\.\d{1,2})?)$")


def _money(tok: str) -> float | None:
    m = _MONEY.match(tok.strip().replace(",", ""))
    return float(m.group(1)) if m else None


def _item_from_text(text: str) -> str | None:
    m = re.search(r"/itm/(?:[^/?\s]+/)?(\d{6,})", text or "")
    return m.group(1) if m else None


class CommandProcessor:
    def __init__(self, db: DB, tg: Telegram, cost: CostModel, now: datetime, *, header: str = "JUICED",
                 grading_tier: str = "value", grading_company: str = "psa"):
        self.db = db
        self.tg = tg
        self.cost = cost
        self.now = now
        self.ts = now.timestamp()
        self.header = header
        self.grading_tier = grading_tier
        self.grading_company = grading_company

    # ------------------------------------------------------------------ polling
    def poll(self) -> dict:
        """Fetch and apply new commands. Returns counts; never raises for Telegram problems."""
        out = {"processed": 0, "ignored": 0, "error": None}
        if not self.tg.configured or self.tg.dry_run:
            return out
        last = int(self.db.get_meta("tg_last_update_id", "0") or 0)
        updates, err = self.tg.get_updates(offset=last + 1 if last else None)
        if err:
            out["error"] = err
            self._report_error(err)
            return out
        for upd in sorted(updates, key=lambda u: u.get("update_id", 0)):
            uid = int(upd.get("update_id", 0))
            if self.db.update_seen(uid):
                last = max(last, uid)
                continue
            msg = upd.get("message") or {}
            chat = str((msg.get("chat") or {}).get("id", ""))
            text = (msg.get("text") or "").strip()
            if chat != str(self.tg.chat_id) or not text.startswith("/"):
                self.db.mark_update(uid, self.ts, "-", "ignored")   # someone else, or not a command
                out["ignored"] += 1
            else:
                cmd, reply = self.handle(text, msg, uid)
                self.db.mark_update(uid, self.ts, cmd, "ok")
                self.db.set_meta("tg_last_update_id", str(uid))
                self.db.commit()                    # applied + marked before we answer
                if reply:
                    self.tg.send(reply)
                out["processed"] += 1
            last = max(last, uid)
            self.db.set_meta("tg_last_update_id", str(last))
        self.db.commit()
        if out["processed"] or out["ignored"]:
            log.info("telegram commands: %d processed, %d ignored", out["processed"], out["ignored"])
        return out

    def _report_error(self, err: str) -> None:
        if err == "webhook":
            log.warning("Telegram commands are off: the bot has a webhook set, so getUpdates is refused. "
                        "Delete the webhook (deleteWebhook) to use /bought /sold etc.")
            day = self.now.date().isoformat()
            if self.db.get_meta("tg_webhook_warned") != day:
                self.db.set_meta("tg_webhook_warned", day)
                self.tg.send(f"<b>{esc(self.header)} · ⚠️ Commands off</b>\nThis bot has a webhook set, so the scanner "
                             "can't read /bought, /sold, /skip, /graded or /ledger. Remove the webhook to turn them on.")
        else:
            log.warning("Telegram getUpdates failed (%s); commands will be retried next run", err)

    # ------------------------------------------------------------------ commands
    def handle(self, text: str, msg: dict, update_id: int) -> tuple[str, str]:
        parts = text.split()
        cmd = parts[0].split("@", 1)[0].lower()
        args = parts[1:]
        try:
            if cmd == "/bought":
                return cmd, self.bought(args, msg, update_id)
            if cmd == "/sold":
                return cmd, self.sold(args, update_id)
            if cmd == "/skip":
                return cmd, self.skip(args)
            if cmd == "/graded":
                return cmd, self.graded(args, update_id)
            if cmd == "/ledger":
                return cmd, self.summary()
            if cmd in ("/help", "/start"):
                return cmd, HELP
        except Exception as exc:   # a bad command must never break the scan
            log.warning("command %s failed: %s", cmd, exc.__class__.__name__)
            return cmd, f"Couldn't do that ({exc.__class__.__name__}). {HELP}"
        return cmd, f"Unknown command. {HELP}"

    def _resolve(self, token: str | None) -> str | None:
        return self.db.resolve_item_id(token) if token else None

    def _title(self, item_id: str) -> tuple[str, str | None, int | None]:
        a = self.db.last_alert(item_id)
        if a is not None:
            return a["title"] or item_id, a["url"], int(a["id"])
        row = self.db.get_listing(item_id)
        if row is not None:
            return row["title"] or item_id, row["url"], None
        return item_id, None, None

    def bought(self, args: list[str], msg: dict, update_id: int) -> str:
        reply_to = msg.get("reply_to_message") or {}
        item_tok = None
        if reply_to and args and _money(args[0]) is not None:
            item_tok = _item_from_text(reply_to.get("text", ""))
        elif args:
            item_tok, args = args[0], args[1:]
        price = _money(args[0]) if args else None
        if not item_tok or price is None:
            return "Usage: /bought <item id or eBay link> <price> [shipping], or reply to an alert with /bought <price>"
        iid = self._resolve(item_tok)
        if iid is None:
            return "I couldn't read that item id."
        ship = _money(args[1]) if len(args) > 1 else None
        if ship is None:
            row = self.db.get_listing(iid)
            ship = float(row["shipping"]) if row is not None and row["shipping"] is not None else 0.0
        tax = (price + ship) * self.cost.purchase_tax_pct / 100
        all_in = round(price + ship + tax, 2)
        title, url, alert_id = self._title(iid)
        a = self.db.last_alert(iid)
        plan = "grade" if a is not None and a["kind"] == "grade" else "quick"
        _, created = self.db.record_purchase({"item_id": iid, "price": price, "shipping": ship, "tax": round(tax, 2),
                                              "all_in": all_in, "plan": plan, "alert_id": alert_id, "title": title,
                                              "url": url, "update_id": update_id}, self.ts)
        self.db.set_user_action(iid, "bought", self.ts)
        word = "Logged" if created else "Updated"
        return (f"✅ {word} buy: {esc(title[:60])}\n{fmt_money(price)} + {fmt_money(ship)} ship + tax = "
                f"<b>{fmt_money(all_in)}</b> ({plan} flip)")

    def sold(self, args: list[str], update_id: int) -> str:
        if len(args) < 2 or _money(args[1]) is None:
            return "Usage: /sold <item id> <price> [buyer shipping]"
        iid = self._resolve(args[0])
        if iid is None:
            return "I couldn't read that item id."
        price = _money(args[1]) or 0.0
        ship = _money(args[2]) if len(args) > 2 else None
        p = self.db.purchase(iid)
        if p is None:
            return "No /bought on file for that item. Log the buy first: /bought <item> <price>"
        g = self.db.grading(iid)
        graded = g is not None and bool(g["grade"])
        r = self.cost.realized(float(p["all_in"]), price, ship if ship is not None else 0.0, graded)
        created = self.db.record_sale({"item_id": iid, "purchase_id": p["id"], "price": price,
                                       "buyer_shipping": ship or 0.0, "ebay_fees": r["ebay_fees"],
                                       "outbound": r["outbound"], "grading": r["grading"], "net": r["net"],
                                       "graded": graded, "update_id": update_id}, self.ts)
        self.db.set_user_action(iid, "sold", self.ts)
        word = "Logged" if created else "Updated"
        return (f"💵 {word} sale: {esc((p['title'] or iid)[:60])}\nSold {fmt_money(price)}"
                f"{' + ' + fmt_money(ship) + ' ship' if ship else ''} · fees {fmt_money(r['ebay_fees'])} · "
                f"ship out {fmt_money(r['outbound'])}{' · grading ' + fmt_money(r['grading']) if graded else ''}\n"
                f"Net profit <b>{fmt_money(r['net'])}</b> on {fmt_money(p['all_in'])} in")

    def skip(self, args: list[str]) -> str:
        iid = self._resolve(args[0]) if args else None
        if iid is None:
            return "Usage: /skip <item id>"
        self.db.set_user_action(iid, "skip", self.ts)
        return f"👍 Skipped {esc(self._title(iid)[0][:60])}"

    def graded(self, args: list[str], update_id: int) -> str:
        grade = args[1].upper() if len(args) > 1 else ""
        if not args or not re.fullmatch(r"(10|[1-9](\.5)?|AUTH|A)", grade):
            return "Usage: /graded <item id> <grade 1-10>"
        iid = self._resolve(args[0])
        if iid is None:
            return "I couldn't read that item id."
        p = self.db.purchase(iid)
        self.db.record_grade({"item_id": iid, "purchase_id": p["id"] if p is not None else None,
                              "company": self.grading_company, "tier": self.grading_tier,
                              "fee": self.cost.grading_fee, "shipping": self.cost.grading_shipping,
                              "submitted_ts": p["ts"] if p is not None else None, "grade": grade,
                              "update_id": update_id}, self.ts)
        self.db.set_user_action(iid, f"graded {grade}", self.ts)
        note = "" if p is not None else " (no /bought on file yet)"
        return f"🏷 {esc(self._title(iid)[0][:60])}: {self.grading_company.upper()} {grade}{note}"

    def summary(self) -> str:
        t = self.db.ledger_totals()
        return "\n".join([
            f"<b>{esc(self.header)} · 📒 LEDGER</b>",
            f"Bought {t['bought']} for {fmt_money(t['spent'])} · sold {t['sold']} for {fmt_money(t['revenue'])}",
            f"Realized profit <b>{fmt_money(t['realized'])}</b>",
            f"Holding {t['open']} cards ({fmt_money(t['open_cost'])} in) · {t['at_grading']} at grading",
            f"Bankroll setting {fmt_money(self.cost.bankroll)}",
        ])


# ---------------------------------------------------------------------- daily shadow report
def shadow_report(db: DB, tg: Telegram, now: datetime, *, header: str, tz: ZoneInfo, hour: int = 20,
                  bankroll: float = 0.0, grade_min_bankroll: float = 0.0, force: bool = False) -> bool:
    """Once a day (after `hour` local): how the new rules would have differed from the old today."""
    local = now.astimezone(tz)
    day = local.date().isoformat()
    if not force and (local.hour < hour or db.get_meta("last_shadow_report") == day):
        return False
    db.set_meta("last_shadow_report", day)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    rows = [r for r in db.candidates_since(start.timestamp()) if r["plan"] in ("quick", "grade")]
    quick = [r for r in rows if r["plan"] == "quick"]
    grade = [r for r in rows if r["plan"] == "grade"]

    def counts(rs):
        old = sum(r["old_decision"] == "alert" for r in rs)
        new = sum(r["new_decision"] == "alert" for r in rs)
        both = sum(r["old_decision"] == "alert" and r["new_decision"] == "alert" for r in rs)
        return old, new, both

    qo, qn, qb = counts(quick)
    go, gn, gb = counts(grade)
    lines = [f"<b>{esc(header)} · 🧪 SHADOW CHECK ({local:%b %-d})</b>",
             f"Quick flips: {len(quick)} priced · old rules alert {qo} · new rules {qn} · both {qb}",
             f"Grade flips: {len(grade)} checked · old rules {go} · new EV rules {gn} · both {gb}"
             + (" (not sent: shadow until bankroll ≥ " + fmt_money(grade_min_bankroll) + ")"
                if bankroll < grade_min_bankroll else "")]
    dis = [r for r in rows if (r["old_decision"] == "alert") != (r["new_decision"] == "alert")]
    dis.sort(key=lambda r: -abs((r["old_net"] or 0) - (r["new_net"] or 0)))
    if dis:
        lines.append("Biggest disagreements:")
    for r in dis[:3]:
        lines.append(esc(f"- {(r['title'] or r['item_id'])[:50]} ({r['plan']}): old {r['old_decision']} "
                         f"net {fmt_money(r['old_net'])} vs new {r['new_decision']} net {fmt_money(r['new_net'])}"
                         + (f" ({r['new_reason']})" if r["new_reason"] else "")))
    if not rows:
        lines.append("Nothing priced today.")
    tg.send("\n".join(lines))
    return True
