"""Phase 1 cost model: money math by hand, plus the Jefferson grade-flip fixture (old vs new)."""
import pytest

from sniper.config import Config
from sniper.costmodel import CostModel
from sniper.profit import Fees, grade_if_10


def _m(**kw):
    return CostModel(**kw)


def test_ebay_fee_includes_buyer_shipping_and_sales_tax():
    m = _m(buyer_shipping=0.0)
    s = m.sell(100.0, buyer_shipping=5.0)
    gross = 105.0
    tax = gross * 0.06
    assert s.sales_tax == pytest.approx(6.30)
    assert s.ebay_fees == pytest.approx((gross + tax) * 0.1325 + 0.40, abs=0.01)
    assert s.returns == pytest.approx(3.00)
    assert s.net_proceeds == pytest.approx(gross - s.ebay_fees - 4.75 - 0.50 - 3.00, abs=0.01)


def test_small_order_fee_pwe_and_no_allowance():
    m = _m()
    s = m.sell(9.0, allowance=False)
    assert s.ebay_fees == pytest.approx(9 * 1.06 * 0.1325 + 0.30, abs=0.01)
    assert s.outbound == 1.00 and s.returns == 0


def test_quick_flip_by_hand_and_thresholds():
    m = _m()
    e = m.quick_flip(30.0, 0.0, 80.0)
    buy = 30 * 1.06
    proceeds = 80 - (80 * 1.06 * 0.1325 + 0.40) - 4.75 - 0.50 - 2.40
    assert e.all_in == pytest.approx(buy)
    assert e.net == pytest.approx(proceeds - buy, abs=0.01)
    assert e.roi_pct == pytest.approx((proceeds - buy) / buy * 100, abs=0.1)
    assert e.decision == "alert"
    assert e.days_to_cash == 14 and e.pct_of_bankroll == pytest.approx(buy / 300 * 100, abs=0.1)


@pytest.mark.parametrize("value", [15, 30, 60, 150, 400])
def test_quick_max_buy_is_the_edge(value):
    m = _m()
    e = m.quick_flip(1.0, 0.0, value)
    if e.max_buy <= 0:
        assert m.quick_flip(0.5, 0.0, value).decision == "pass" or value < 15
        return
    at = m.quick_flip(e.max_buy, 0.0, value)
    assert at.decision == "alert", at.reasons
    over = m.quick_flip(e.max_buy + 0.05, 0.0, value)
    assert over.decision == "pass"


def test_bankroll_cap_blocks_big_buys():
    m = _m(bankroll=300, max_cash_pct=35)
    e = m.quick_flip(150.0, 0.0, 400.0)         # great margin, but $159 is 53% of $300
    assert e.decision == "pass" and any("bankroll" in r for r in e.reasons)
    assert e.max_buy == pytest.approx(105 / 1.06, abs=0.01)
    assert m.quick_flip(e.max_buy, 0.0, 400.0).decision == "alert"


def test_grade_probabilities_haircut_and_normalise():
    m = _m(raw_haircut=0.8)
    p = m.grade_probabilities()
    assert p["psa10"] == pytest.approx(0.20)
    assert p["psa7_or_lower"] == pytest.approx(0.20)
    assert sum(p.values()) == pytest.approx(1.0)
    m2 = _m(probabilities={"psa10": 1, "psa9": 1, "psa8": 1, "psa7_or_lower": 1}, raw_haircut=1.0)
    assert m2.grade_probabilities()["psa9"] == pytest.approx(0.25)


def test_grade_values_prefer_cached_comps():
    m = _m()
    v = m.grade_values(200, raw_value=30)
    assert v == {"psa10": 200, "psa9": 90, "psa8": 60, "psa7_or_lower": 30}
    v = m.grade_values(200, raw_value=None, psa9=120, psa8=70)
    assert v["psa9"] == 120 and v["psa8"] == 70 and v["psa7_or_lower"] == pytest.approx(24)


def test_grade_max_bid_is_the_edge():
    m = _m()
    e = m.grade_flip(1.0, 0.0, 400.0, raw_value=60)
    assert e.max_buy > 0
    assert m.grade_flip(e.max_buy, 0.0, 400.0, raw_value=60).decision == "alert"
    assert m.grade_flip(e.max_buy + 0.05, 0.0, 400.0, raw_value=60).decision == "pass"


def test_realized_profit_counts_grading_only_when_graded():
    m = _m()
    raw = m.realized(23.31, 40.0, 0.0, graded=False)
    slab = m.realized(23.31, 40.0, 0.0, graded=True)
    assert raw["net"] - slab["net"] == pytest.approx(44.99)


def test_config_loads_codies_defaults():
    m = CostModel.from_config(Config.load())
    assert m.grading_fee == 39.99 and m.grading_shipping == 5.00
    assert m.bankroll == 300 and m.max_cash_pct == 35 and m.return_allowance_pct == 3.0
    assert (m.quick_min_net, m.quick_min_roi_pct, m.grade_min_net, m.grade_min_roi_pct) == (8, 25, 25, 40)
    assert m.turnaround_days == 120


# ---------------------------------------------------------------------- fixture 1: Jefferson
# 2020 Prizm #398 Red White & Blue, $19.99 + $2.00 ship, raw ~$24, PSA 10 ~$181.
J_PRICE, J_SHIP, J_RAW, J_PSA10 = 19.99, 2.00, 24.0, 181.0


def test_jefferson_old_numbers_match_the_alert():
    old_fees = Fees(grading_cost=25.0)          # what the alert used before Phase 1
    profit_10, max_total = grade_if_10(J_PRICE, J_SHIP, J_PSA10, old_fees, 40)
    assert profit_10 == pytest.approx(101.6, abs=0.1)        # "net ~$101 if it gets a 10"
    assert max_total - J_SHIP == pytest.approx(78.1, abs=0.1)  # "max bid $78"


def test_jefferson_new_expected_value():
    m = CostModel.from_config(Config.load())
    e = m.grade_flip(J_PRICE, J_SHIP, J_PSA10, raw_value=J_RAW)
    assert e.all_in == pytest.approx(23.31, abs=0.01)
    assert e.grading == pytest.approx(44.99)
    assert e.cash_required == pytest.approx(68.30, abs=0.01)
    assert e.pct_of_bankroll == pytest.approx(22.8, abs=0.1)
    assert e.best_net == pytest.approx(76.20, abs=0.05)       # if it's a 10
    assert e.worst_net == pytest.approx(-54.04, abs=0.05)     # 7 or lower, sold at raw value
    assert e.net == pytest.approx(-3.90, abs=0.05)            # expected
    assert e.max_bid == 0.0 and e.decision == "pass"
    assert e.days_to_cash == 134
    # And as a quick flip at raw value it loses money too.
    q = m.quick_flip(J_PRICE, J_SHIP, J_RAW)
    assert q.net == pytest.approx(-9.05, abs=0.05) and q.decision == "pass"


# ---------------------------------------------------------------------- fixture 2: Burrow
def test_burrow_money_math_does_not_fix_a_wrong_identity():
    """Old alert: bid $22.22, max bid $100.50 -> implies a market value of ~$161.49 (assuming $0
    shipping). The new money rules barely move the max bid (bankroll cap 35% of $300 = $105 all-in),
    so a wrong comp still looks like a deal. The fix is card identity (Phase 2), see test_parser."""
    from sniper.profit import compute
    cfg = Config.load()
    old = compute(22.22, 0.0, 161.49, Fees.from_config(cfg))
    assert old.max_bid == pytest.approx(100.50, abs=0.02)
    new = CostModel.from_config(cfg).quick_flip(22.22, 0.0, 161.49)
    assert new.max_bid == pytest.approx(96.83, abs=0.05) and new.decision == "alert"
    assert new.net == pytest.approx(104.76, abs=0.05)
