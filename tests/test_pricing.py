import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from conftest import FakeResp, FakeSession
from sniper.db import DB
from sniper.ebay import CallBudget
from sniper.fixtures import FixtureEbayClient
from sniper.parser import parse_title
from sniper.pricing import PricingEngine
from sniper.pricing.active_asks import ActiveAskProvider
from sniper.pricing.base import ACTIVE_ASK, CACHED_ESTIMATE, SOLD
from sniper.pricing.manual import ManualCompsProvider
from sniper.pricing.soldcomps_io import SoldCompsIoProvider
from sniper.timeutil import iso_date

FIX = Path(__file__).parent / "fixtures" / "dry_run.json"


def _asks(players, budget=10):
    ebay = FixtureEbayClient(FIX, CallBudget(budget, {"pricing": 100}))
    return ebay, ActiveAskProvider(ebay, players, category="261328", haircut_pct=5)


def test_active_asks_exact_match_only(players):
    ebay, prov = _asks(players)
    card = parse_title("2024 Panini Prizm Jayden Daniels Silver Prizm Rookie RC #301", players)
    est = prov.estimate(card, exclude_item_id="v1|1000000001|0")
    # 7 silver asks (54..72) match; the $6 BASE card must be ignored
    assert est.comp_type == ACTIVE_ASK and est.n_comps == 7
    assert est.value == pytest.approx((54 + 57 + 59) / 3 * 0.95, abs=0.01)
    assert est.confidence <= 0.58


def test_too_few_asks_gives_no_value(players):
    _, prov = _asks(players)
    card = parse_title("2024 Topps Chrome Paul Skenes Refractor RC #212", players)  # only PSA 10 asks exist
    est = prov.estimate(card)
    assert est.value is None


def test_engine_caches_and_negative_caches(players, tmp_path):
    db = DB(tmp_path / "t.db")
    ebay, prov = _asks(players)
    eng = PricingEngine(db, ask_provider=prov)
    card = parse_title("2024 Panini Prizm Jayden Daniels Silver Prizm RC #301", players)
    e1 = eng.price(card)
    calls = ebay.calls_made
    e2 = eng.price(card)
    assert e2.cached and e2.value == e1.value and ebay.calls_made == calls
    skenes = parse_title("2024 Topps Chrome Paul Skenes Refractor RC #212", players)
    eng.price(skenes)
    calls = ebay.calls_made
    eng.price(skenes)
    assert ebay.calls_made == calls  # "no comps" is cached too


def test_engine_fallback_to_expired_cache(players, tmp_path):
    db = DB(tmp_path / "t.db")
    card = parse_title("2024 Panini Prizm Jayden Daniels Silver Prizm RC #301", players)
    now = 1_000_000.0
    db.cache_put(card.key(), "eBay active asks", ACTIVE_ASK, 50.0, 6, 0.5, None, {}, now - 3 * 86400, 24)
    eng = PricingEngine(db, ask_provider=None, clock=lambda: now)
    est = eng.price(card)
    assert est.comp_type == CACHED_ESTIMATE and est.value == 50.0 and est.confidence < 0.5


def _sold_payload(today):
    d = lambda n: iso_date(today - timedelta(days=n))
    return {"credits": {"charged": 27, "remaining": 1000}, "items": [
        {"title": "2025 Topps Chrome Cam Ward Orange Refractor RC /25", "sold_price": {"value": 110}, "shipping": {"value": 0}, "sold_at": d(2), "best_offer_price_known": True, "flags": []},
        {"title": "2025 Topps Chrome Cam Ward Orange Refractor /25", "sold_price": {"value": 100}, "shipping": {"value": 5}, "sold_at": d(5), "best_offer_price_known": True, "flags": []},
        {"title": "2025 Topps Chrome Cam Ward Orange Refractor /25 RC", "sold_price": {"value": 120}, "shipping": None, "sold_at": d(9), "best_offer_price_known": True, "flags": []},
        {"title": "2025 Topps Chrome Cam Ward Orange Refractor /25", "sold_price": {"value": 90}, "shipping": {"value": 0}, "sold_at": d(1), "best_offer_price_known": False, "flags": []},
        {"title": "2025 Topps Chrome Cam Ward Orange Refractor /25 lot", "sold_price": {"value": 20}, "shipping": {"value": 0}, "sold_at": d(1), "best_offer_price_known": True, "flags": ["lot"]},
        {"title": "2025 Topps Chrome Cam Ward Gold Refractor /50", "sold_price": {"value": 70}, "shipping": {"value": 0}, "sold_at": d(1), "best_offer_price_known": True, "flags": []},
    ]}


def test_soldcomps_parse_strict(players):
    today = datetime.now(timezone.utc).date()
    prov = SoldCompsIoProvider("k", players)
    card = parse_title("2025 Topps Chrome Cam Ward Orange Refractor /25 RC", players)
    est = prov.parse(card, _sold_payload(today))
    assert est.comp_type == SOLD and est.n_comps == 3       # hidden best offer, lot and gold /50 excluded
    assert est.value == 110.0 and est.newest_days == 2 and est.attribution == "Sold data by SoldComps.io"


def test_soldcomps_http_and_budget(players):
    today = datetime.now(timezone.utc).date()
    used = {"credits": 0}
    sess = FakeSession([FakeResp(200, _sold_payload(today))])
    prov = SoldCompsIoProvider("sh_live_x", players, session=sess, monthly_budget=60,
                               credits_used_this_month=lambda: used["credits"],
                               record_credits=lambda c: used.__setitem__("credits", used["credits"] + c))
    card = parse_title("2025 Topps Chrome Cam Ward Orange Refractor /25 RC", players)
    assert prov.estimate(card).value == 110.0
    call = sess.calls[0]
    assert call["headers"]["Authorization"] == "Bearer sh_live_x" and call["params"]["days"] == 90
    assert used["credits"] == 27
    assert not prov.available()   # 27 + next ~40 would exceed the 60-credit budget


def test_soldcomps_401_disables(players):
    prov = SoldCompsIoProvider("bad", players, session=FakeSession([FakeResp(401, {"error": {}})]))
    card = parse_title("2025 Topps Chrome Cam Ward Orange Refractor /25 RC", players)
    assert prov.estimate(card) is None and not prov.available()


def test_soldcomps_without_key_is_off(players):
    assert not SoldCompsIoProvider("", players).available()


def test_manual_comps(players, tmp_path):
    f = tmp_path / "m.yaml"
    f.write_text("""
- player: Tyler Shough
  year: 2025
  set: topps chrome
  parallel: refractor
  sales:
    - {price: 12.5, date: 2026-12-10}
    - {price: 11.0, date: 2026-12-08}
    - {price: 14.25, date: 2026-12-02}
""")
    prov = ManualCompsProvider(f)
    hit = parse_title("2025 Topps Chrome Tyler Shough Refractor RC", players)
    miss = parse_title("2025 Topps Chrome Tyler Shough Gold Refractor /50 RC", players)
    est = prov.estimate(hit)
    assert est.comp_type == SOLD and est.value == 12.5 and est.n_comps == 3
    assert prov.estimate(miss) is None


def test_engine_prefers_sold_cache_over_asks(players, tmp_path):
    db = DB(tmp_path / "t.db")
    card = parse_title("2025 Topps Chrome Cam Ward Orange Refractor /25 RC", players)
    now = 2_000_000.0
    db.cache_put(card.key(), "eBay active asks", ACTIVE_ASK, 140.0, 5, 0.5, None, {}, now, 24)
    db.cache_put(card.key(), "SoldComps.io", SOLD, 110.0, 5, 0.85, 2, {}, now, 72)

    class Dummy:
        name = "SoldComps.io"
        comp_type = SOLD
        def available(self): return False
        def estimate(self, *a, **k): return None

    eng = PricingEngine(db, sold_providers=[Dummy()], ask_provider=None, clock=lambda: now + 10)
    est = eng.price(card)
    assert est.comp_type == SOLD and est.value == 110.0
