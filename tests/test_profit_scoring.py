import pytest

from sniper.parser import parse_title
from sniper.pricing.base import ACTIVE_ASK, SOLD, PriceEstimate
from sniper.profit import Fees, compute, net_resale
from sniper.scoring import score_deal

TIERS = {"exceptional": 90, "strong": 80, "investigate": 70, "watchlist": 50}


def test_profit_math_by_hand():
    f = Fees()
    r = compute(30.0, 0.0, 80.0, f)
    fvf = 80 * 1.06 * 0.1325
    expected_net = 80 - (fvf + 0.40) - 4.75 - 0.50
    assert r.net_resale == pytest.approx(expected_net, abs=0.01)
    assert r.buy_cost == pytest.approx(31.80)
    assert r.net_profit == pytest.approx(expected_net - 31.80, abs=0.01)
    assert r.roi_pct == pytest.approx((expected_net - 31.8) / 31.8 * 100, abs=0.1)


def test_small_sale_uses_small_order_fee_and_pwe():
    net, ebay, out = net_resale(9.0, Fees())
    assert out == 1.00 and ebay == pytest.approx(9 * 1.06 * 0.1325 + 0.30)


def test_thirty_for_eighty_is_not_automatic():
    # The brief's example: shows real costs; a thin $30 -> $40 card fails thresholds.
    r = compute(30.0, 4.0, 40.0, Fees())
    assert not r.meets_thresholds and r.net_profit < 5


@pytest.mark.parametrize("value", [12, 25, 60, 150, 400])
def test_max_buy_clears_thresholds(value):
    f = Fees()
    r = compute(1.0, 0.0, value, f)
    if r.max_buy <= 0:
        return
    at_max = compute(r.max_buy, 0.0, value, f)
    assert at_max.net_profit >= f.min_profit_for(r.max_buy) - 0.02
    assert at_max.roi_pct >= f.min_roi_pct - 0.1
    over = compute(r.max_buy + 1, 0.0, value, f)
    assert not over.meets_thresholds


def _card(players):
    return parse_title("2025 Topps Chrome Cam Ward Orange Refractor /25 RC", players)


def test_active_asks_can_never_be_strong(players):
    est = PriceEstimate(200.0, 9, ACTIVE_ASK, 0.58, "asks")
    pr = compute(20.0, 1.0, 200.0, Fees())
    s = score_deal(_card(players), est, pr, tiers=TIERS, seller_fb_pct=100)
    assert s.raw > 80 and s.score <= 79 and s.tier == "investigate"


def test_sold_comps_can_be_exceptional(players):
    est = PriceEstimate(200.0, 9, SOLD, 0.95, "sold")
    pr = compute(20.0, 1.0, 200.0, Fees())
    s = score_deal(_card(players), est, pr, tiers=TIERS, seller_fb_pct=100)
    assert s.score >= 90 and s.tier == "exceptional"


def test_missing_thresholds_caps_to_watchlist(players):
    est = PriceEstimate(30.0, 9, SOLD, 0.95, "sold")
    pr = compute(22.0, 1.0, 30.0, Fees())
    s = score_deal(_card(players), est, pr, tiers=TIERS)
    assert s.score <= 69


def test_condition_penalty(players):
    est = PriceEstimate(200.0, 9, SOLD, 0.95, "sold")
    pr = compute(20.0, 1.0, 200.0, Fees())
    bad = parse_title("2025 Topps Chrome Cam Ward Orange Refractor /25 RC creased", players)
    assert score_deal(bad, est, pr, tiers=TIERS).raw < score_deal(_card(players), est, pr, tiers=TIERS).raw - 10


def test_fees_from_config(cfg):
    f = Fees.from_config(cfg)
    assert f.fvf_pct == 13.25 and f.min_roi_pct == 25 and f.min_profit_for(15) == 5 and f.min_profit_for(75) == 15
