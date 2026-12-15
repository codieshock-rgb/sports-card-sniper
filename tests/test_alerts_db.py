import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from conftest import FakeResp, FakeSession
from sniper.alerts import Deal, Telegram, format_deal, should_realert
from sniper.db import DB, migrate_legacy
from sniper.parser import parse_title
from sniper.pricing.base import ACTIVE_ASK, SOLD, PriceEstimate
from sniper.profit import Fees, compute
from sniper.scoring import score_deal

TZ = ZoneInfo("America/Detroit")
TIERS = {"exceptional": 90, "strong": 80, "investigate": 70, "watchlist": 50}


def _deal(players, comp_type=SOLD, kind="auction", best_offer=False):
    now = datetime(2026, 12, 15, 20, 0, tzinfo=timezone.utc)
    card = parse_title("2025 Topps Chrome Cam Ward Orange Refractor 11/25 RC #12", players)
    est = PriceEstimate(120.0, 6, comp_type, 0.85 if comp_type == SOLD else 0.5, "SoldComps.io", newest_days=3,
                        attribution="Sold data by SoldComps.io" if comp_type == SOLD else None)
    pr = compute(40.0, 4.0, 120.0, Fees())
    sc = score_deal(card, est, pr, tiers=TIERS)
    item = {"itemId": "v1|5|0", "title": card.title, "itemWebUrl": "https://www.ebay.com/itm/5", "bidCount": 2}
    return Deal(item, card, est, pr, sc, kind, best_offer=best_offer, end=now + timedelta(minutes=50),
                bidders=2), now


def test_alert_has_every_required_field(players):
    d, now = _deal(players)
    msg = format_deal(d, header="JUICED", tz=TZ, now=now)
    for needle in ["Cam Ward", "2025", "Topps Chrome", "#12", "Orange Refractor", "11/25", "Raw",
                   "Current bid $40.00", "$4.00 ship", "Market ~<b>$120.00</b>", "6 matches", "Net profit",
                   "ROI", "Max bid", "/100", "confidence 85%", "Auction ends", "https://www.ebay.com/itm/5",
                   "SOLD comps", "based on actual sold comps", "Sold data by SoldComps.io", "2 bidders"]:
        assert needle in msg, needle


def test_active_ask_label_is_explicit(players):
    d, now = _deal(players, comp_type=ACTIVE_ASK, kind="bin", best_offer=True)
    msg = format_deal(d, header="JUICED", tz=TZ, now=now)
    assert "ACTIVE-ASK estimate (not sold comps)" in msg and "NOT sold comps" in msg
    assert "Max offer" in msg and "Best Offer ON" in msg


def test_realert_rules():
    prev = {"price": 40.0, "shipping": 4.0, "score": 72}
    assert should_realert(None, price_total=44, score=72, drop_pct=10, score_jump=10) == (True, None)
    assert should_realert(prev, price_total=43, score=75, drop_pct=10, score_jump=10)[0] is False
    ok, why = should_realert(prev, price_total=39, score=72, drop_pct=10, score_jump=10)
    assert ok and "price down" in why
    assert should_realert(prev, price_total=44, score=83, drop_pct=10, score_jump=10)[0]
    assert should_realert({"price": None, "shipping": None, "score": None}, price_total=1, score=99,
                          drop_pct=10, score_jump=10)[0] is False


def test_telegram_html_and_plain_fallback():
    sess = FakeSession([FakeResp(400, text="Bad Request: can't parse entities"), FakeResp(200, {"ok": True})])
    tg = Telegram("bot123:abc", "42", session=sess)
    assert tg.send("<b>hi</b>")
    assert sess.calls[0]["data"]["parse_mode"] == "HTML"
    assert "parse_mode" not in sess.calls[1]["data"]
    assert "bot123:abc" in sess.calls[0]["url"] and "botbot" not in sess.calls[0]["url"]


def test_telegram_missing_secrets_does_not_crash(capsys):
    tg = Telegram("", "")
    assert tg.send("x") is False


def test_db_listing_history(tmp_path):
    db = DB(tmp_path / "h.db")
    rec = {"item_id": "v1|1|0", "title": "t", "price": 50.0, "shipping": 4.0, "bid_count": 0}
    assert db.upsert_listing(rec, 1.0) is None
    prev = db.upsert_listing({**rec, "price": 40.0}, 2.0)
    assert prev["price"] == 50.0
    db.upsert_listing({**rec, "price": 40.0}, 3.0)  # unchanged -> no new history row
    rows = db.conn.execute("SELECT price FROM price_history WHERE item_id='v1|1|0' ORDER BY ts").fetchall()
    assert [r[0] for r in rows] == [50.0, 40.0]
    assert db.get_listing("v1|1|0")["first_price"] == 50.0


def test_cache_expiry(tmp_path):
    db = DB(tmp_path / "c.db")
    db.cache_put("k", "p", "sold", 10.0, 3, 0.7, 1, {}, 100.0, 1)
    assert db.cache_get("k", "p", 100.0 + 1800) is not None
    assert db.cache_get("k", "p", 100.0 + 3601) is None
    assert db.last_known_value("k")["value"] == 10.0


def test_legacy_migration(tmp_path):
    (tmp_path / "watch.json").write_text(json.dumps({"alerts": {"v1|7|0": {
        "type": "deal", "title": "old", "url": "u", "end": "2026-12-15T20:00:00+00:00", "max_bid": 30,
        "comp": 50, "alert_bid": 20, "alerted_at": 1000, "last_call": True}}, "last_report": "2026-50"}))
    (tmp_path / "seen.json").write_text(json.dumps(["v1|7|0", "v1|8|0"]))
    db = DB(tmp_path / "m.db")
    assert migrate_legacy(db, tmp_path, 2000.0) == 2
    assert db.last_alert("v1|8|0") is not None and db.last_alert("v1|7|0")["max_buy"] == 30
    assert db.get_meta("last_weekly_report") == "2026-50"
    assert migrate_legacy(db, tmp_path, 3000.0) == 0  # idempotent
