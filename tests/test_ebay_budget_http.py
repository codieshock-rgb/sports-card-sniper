from datetime import datetime, timezone

import pytest

from conftest import FakeResp, FakeSession
from sniper.ebay import (BudgetExhausted, CallBudget, EbayClient, listing_price, listing_shipping, parse_rate_limit,
                         plan_run_budget)
from sniper.http import RateLimited, request_with_retry

NOON = datetime(2026, 12, 15, 0, 0, tzinfo=timezone.utc)


def test_plan_budget_scales_with_limit():
    assert plan_run_budget(5000, 90, 96, 0, None, NOON) == 46
    assert plan_run_budget(25000, 90, 96, 0, None, NOON) == 234
    assert plan_run_budget(5000, 90, 96, 30, None, NOON) == 30  # explicit override


def test_plan_budget_spreads_remaining_calls():
    late = datetime(2026, 12, 15, 22, 0, tzinfo=timezone.utc)  # 8 runs left today
    # eBay says 900 left; 500 is safety margin -> 400 spendable / 8 runs = 50, capped at 2x base (92)
    assert plan_run_budget(5000, 90, 96, 0, None, late, remaining_today=900) == 50
    assert plan_run_budget(5000, 90, 96, 0, None, late, remaining_today=400) == 0
    assert plan_run_budget(5000, 90, 96, 0, 4500, late) == 0  # local counter says target reached


def test_daily_total_stays_under_target():
    total = sum(plan_run_budget(5000, 90, 96, 0, None, NOON) for _ in range(96))
    assert total <= 4500


def test_call_budget_buckets_and_release():
    b = CallBudget(10, {"tracking": 10, "discovery": 50, "pricing": 30, "grade": 10})
    assert b.caps == {"tracking": 2, "discovery": 4, "pricing": 3, "grade": 1}   # tracking floor of 2
    b.release("tracking")             # 2 unused tracking calls -> spare
    for _ in range(6):
        b.take("discovery")           # 4 own + 2 spare
    with pytest.raises(BudgetExhausted):
        b.take("discovery")
    b.release("discovery")
    assert b.remaining("pricing") == 3
    b.halted = True
    assert b.remaining("pricing") == 0
    with pytest.raises(BudgetExhausted):
        b.take("pricing")


def test_retry_then_success():
    s = FakeSession([FakeResp(503), FakeResp(200, {"ok": 1})])
    r = request_with_retry("GET", "https://x/y", session=s, sleep=lambda _: None)
    assert r.status_code == 200 and len(s.calls) == 2


def test_rate_limited_raises_after_retries():
    s = FakeSession([FakeResp(429, headers={"Retry-After": "1"})] * 3)
    slept = []
    with pytest.raises(RateLimited):
        request_with_retry("GET", "https://x/y", session=s, max_retries=2, sleep=slept.append)
    assert len(slept) == 2 and all(x >= 1 for x in slept)


def _client(responder, total=20):
    sess = FakeSession(responder=responder)
    return EbayClient("id", "secret", CallBudget(total), session=sess), sess


def _ebay_responder(search_payload=None, status=200):
    def r(method, url, kw):
        if "oauth2/token" in url:
            return FakeResp(200, {"access_token": "T"})
        if "item_summary/search" in url:
            return FakeResp(status, search_payload or {"itemSummaries": [{"itemId": "v1|1|0"}]})
        if "/item/" in url:
            return FakeResp(404, None)
        return FakeResp(500)
    return r


def test_search_builds_documented_filters():
    c, sess = _client(_ebay_responder())
    end = datetime(2026, 12, 15, 21, 0, tzinfo=timezone.utc)
    out = c.search("discovery", "x" * 150, category_ids="261328", buying="AUCTION", sort="endingSoonest",
                   price_max=100, end_before=end, limit=500)
    assert out == [{"itemId": "v1|1|0"}]
    call = [k for k in sess.calls if "search" in k["url"]][0]
    params = call["params"]
    assert params["limit"] == 200 and len(params["q"]) == 100 and params["category_ids"] == "261328"
    assert "buyingOptions:{AUCTION}" in params["filter"] and "price:[..100]" in params["filter"]
    assert "itemEndDate:[" in params["filter"] and "priceCurrency:USD" in params["filter"]
    assert call["headers"]["Authorization"] == "Bearer T"
    assert c.budget.used["discovery"] == 1


def test_search_429_halts_everything():
    c, _ = _client(_ebay_responder(status=429))
    c.session.responder  # noqa
    import sniper.http as h
    orig = h.time.sleep
    h.time.sleep = lambda _: None
    try:
        assert c.search("discovery", "q", category_ids="1", buying="AUCTION") == []
    finally:
        h.time.sleep = orig
    assert c.budget.halted
    with pytest.raises(BudgetExhausted):
        c.search("discovery", "q", category_ids="1", buying="AUCTION")


def test_get_item_404_returns_none():
    c, _ = _client(_ebay_responder())
    assert c.get_item("tracking", "v1|9|0") is None


def test_parse_rate_limit():
    payload = {"rateLimits": [{"apiContext": "buy", "apiName": "Browse", "resources": [
        {"name": "buy.browse", "rates": [{"count": 1200, "limit": 5000, "remaining": 3800, "timeWindow": 86400}]}]}]}
    assert parse_rate_limit(payload) == 3800
    assert parse_rate_limit({"rateLimits": []}) is None


def test_item_helpers():
    auction = {"price": {"value": "5.00"}, "currentBidPrice": {"value": "12.50"},
               "shippingOptions": [{"shippingCostType": "CALCULATED"}]}
    assert listing_price(auction) == 12.5
    assert listing_shipping(auction) == (None, False)
    assert listing_shipping({"shippingOptions": [{"shippingCost": {"value": "4.99"}}, {"shippingCost": {"value": "1.00"}}]}) == (1.0, True)


def test_us_only_toggle():
    c, sess = _client(_ebay_responder())
    c.search("discovery", "q", category_ids="1", buying="FIXED_PRICE")
    assert "itemLocationCountry:US" in sess.calls[-1]["params"]["filter"]
    c.us_only = False
    c.search("discovery", "q", category_ids="1", buying="FIXED_PRICE")
    assert "itemLocationCountry" not in sess.calls[-1]["params"]["filter"]
