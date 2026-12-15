import copy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from conftest import all_features_cfg, write_settings
from sniper import pipeline
from sniper.alerts import Telegram
from sniper.db import DB
from sniper.ebay import CallBudget
from sniper.fixtures import FixtureEbayClient, FixtureSoldCompsProvider, matches_q
from sniper.monitor import auction_followups, weekly_recap
from sniper.parser import PlayerIndex
from sniper.pipeline import Scanner
from sniper.timeutil import iso_date, iso_utc

FIX = Path(__file__).parent / "fixtures" / "dry_run.json"


def run_dry(tmp_path, extra=(), cfg=None):
    """Dry run with Buy It Now + grade-flip alerts on (see conftest.ALL_FEATURES) unless cfg is given."""
    msgs = []
    settings = write_settings(tmp_path / "settings.yaml", cfg or all_features_cfg())
    rc = pipeline.main(["--dry-run", "--budget", "800", "--db", str(tmp_path / "d.db"), "--settings", settings, *extra],
                       sink=msgs.append)
    assert rc == 0
    return msgs


def test_fixture_search_semantics():
    assert matches_q("2024 Prizm Jayden Daniels Silver", "(mahomes, jayden daniels) silver")
    assert not matches_q("2024 Prizm Jayden Daniels Silver", "(mahomes, allen) silver")
    assert matches_q("anything", "")


# Grade-flip alerts now also need the expected-value rules to pass. The fixture's Skenes refractor
# does not under the default odds, so this test assumes a sure PSA 10 to exercise the alert path.
SURE_10 = {"grade_flip": {"probabilities": {"psa10": 1, "psa9": 0, "psa8": 0, "psa7_or_lower": 0},
                          "raw_haircut": 1.0}}


def test_dry_run_end_to_end(tmp_path):
    msgs = run_dry(tmp_path, cfg=all_features_cfg(**SURE_10))
    text = "\n".join(msgs)
    heads = [m.split("\n")[0] for m in msgs]
    assert any("LAST CALL" in h for h in heads)
    assert any("STRONG DEAL" in h or "EXCEPTIONAL" in h for h in heads)      # Cam Ward, verified by sold comps
    assert sum("WORTH INVESTIGATING" in h for h in heads) >= 2                # ask-priced deals are capped
    assert any("GRADE FLIP" in h for h in heads)
    assert any("HOLD TARGET" in h for h in heads)
    assert any("SLEEPER" in h for h in heads) and any("LOT WORTH A LOOK" in h for h in heads)
    # junk never alerts
    for junk in ["Leaf Metal", "Reprint", "crease", "Caleb Williams Gold /10", "Malik Nabers"]:
        assert junk not in text
    # every deal alert that used asks says so
    for m in msgs:
        if "eBay active asks" in m:
            assert "NOT sold comps" in m


def test_second_run_does_not_repeat_alerts(tmp_path):
    first = run_dry(tmp_path)
    second = run_dry(tmp_path)
    deal_heads = lambda ms: [m for m in ms if "/100" in m.split("\n")[0] or "HOLD" in m.split("\n")[0]]
    assert deal_heads(first) and not deal_heads(second)
    assert not any("SLEEPER" in m or "LOT WORTH" in m or "GRADE FLIP" in m for m in second)


def _scanner(tmp_path, fixture, now, budget=800, sink=None):
    db = DB(tmp_path / "s.db")
    ebay = FixtureEbayClient(fixture, CallBudget(budget), now=now)
    msgs = []
    tg = Telegram("", "", dry_run=True, sink=(sink or msgs.append))
    cfg = all_features_cfg()
    sc = Scanner(cfg, db=db, ebay=ebay, telegram=tg, now=now, sold_providers=[])
    return sc, db, msgs


def test_price_drop_triggers_realert(tmp_path):
    fx = json.loads(FIX.read_text())
    now = datetime.now(timezone.utc)
    sc, db, msgs = _scanner(tmp_path, fx, now)
    sc.run()
    db.commit()
    assert any("Wembanyama" in m for m in msgs)
    # 20 minutes later the same listing is cut from $64 to $52 and re-listed price fresh enough to be seen
    fx2 = copy.deepcopy(fx)
    for it in fx2["listings"]:
        if "Wembanyana" in it["title"]:
            it["price"]["value"] = "52.00"
    later = now + timedelta(minutes=20)
    db.conn.execute("DELETE FROM query_stats")  # let the same searches run again
    ebay = FixtureEbayClient(fx2, CallBudget(800), now=now)
    msgs2 = []
    sc2 = Scanner(sc.cfg, db=db, ebay=ebay, telegram=Telegram("", "", dry_run=True, sink=msgs2.append), now=later,
                  sold_providers=[])
    sc2.run()
    wemby = [m for m in msgs2 if "Wembanyama" in m]
    assert wemby and "price down" in wemby[0]


def test_budget_is_never_exceeded(tmp_path):
    fx = json.loads(FIX.read_text())
    sc, db, _ = _scanner(tmp_path, fx, datetime.now(timezone.utc), budget=12)
    s = sc.run()
    assert sc.ebay.calls_made <= 12 and s.calls <= 12


def test_min_interval_guard(tmp_path, monkeypatch):
    db = DB(tmp_path / "state.db")
    db.add_run(datetime.now(timezone.utc).timestamp() - 120, calls=1)
    db.close()
    monkeypatch.setenv("EBAY_CLIENT_ID", "")
    # live mode (no --dry-run) must skip before touching eBay because the last run was 2 minutes ago
    assert pipeline.main(["--db", str(tmp_path / "state.db")]) == 0


def test_missing_secrets_fail_clearly(tmp_path, monkeypatch):
    monkeypatch.delenv("EBAY_CLIENT_ID", raising=False)
    monkeypatch.delenv("EBAY_CLIENT_SECRET", raising=False)
    assert pipeline.main(["--db", str(tmp_path / "fresh.db"), "--force"]) == 2


def test_last_call_and_final_price(tmp_path):
    now = datetime(2026, 12, 15, 20, 0, tzinfo=timezone.utc)
    db = DB(tmp_path / "m.db")
    db.add_alert({"item_id": "A", "kind": "deal", "tier": "investigate", "price": 30, "shipping": 4, "max_buy": 48,
                  "end_time": iso_utc(now + timedelta(minutes=10)), "title": "Bo Nix", "url": "u"}, now.timestamp())
    db.add_alert({"item_id": "B", "kind": "deal", "tier": "strong", "price": 30, "shipping": 4, "max_buy": 48,
                  "end_time": iso_utc(now - timedelta(minutes=10)), "title": "Ended", "url": "u2"}, now.timestamp())
    fx = {"listings": [], "items": {
        "A": {"itemId": "A", "currentBidPrice": {"value": "50"}, "price": {"value": "50"}, "bidCount": 9,
              "uniqueBidderCount": 4, "shippingOptions": [{"shippingCost": {"value": "4"}}]},
        "B": {"itemId": "B", "currentBidPrice": {"value": "41"}, "price": {"value": "41"}, "bidCount": 7}}}
    ebay = FixtureEbayClient(fx, CallBudget(10, {"tracking": 100}), now=now)
    msgs = []
    out = auction_followups(db, ebay, Telegram("", "", dry_run=True, sink=msgs.append), now, header="JUICED",
                            tz=ZoneInfo("America/Detroit"), last_call_min=20)
    assert out == {"last_calls": 1, "finals": 1}
    assert "Over your max bid $44.00" in msgs[0] and "4 bidders" in msgs[0]
    assert db.last_alert("B")["final_price"] == 41.0
    # a second pass does not ping again
    out2 = auction_followups(db, ebay, Telegram("", "", dry_run=True, sink=msgs.append), now, header="JUICED",
                             tz=ZoneInfo("America/Detroit"), last_call_min=20)
    assert out2["last_calls"] == 0


def test_weekly_recap_once_on_sunday_evening(tmp_path):
    db = DB(tmp_path / "w.db")
    tz = ZoneInfo("America/Detroit")
    sunday_9pm = datetime(2026, 12, 20, 21, 0, tzinfo=tz).astimezone(timezone.utc)
    db.add_alert({"item_id": "A", "kind": "deal", "tier": "strong", "price": 20, "shipping": 1, "max_buy": 40,
                  "market_value": 90, "comp_type": "sold", "title": "Card"}, sunday_9pm.timestamp() - 86400)
    db.conn.execute("UPDATE alerts SET final_price=25")
    msgs = []
    tg = Telegram("", "", dry_run=True, sink=msgs.append)
    assert not weekly_recap(db, tg, sunday_9pm - timedelta(hours=3), header="JUICED", tz=tz)   # 6 pm: too early
    assert weekly_recap(db, tg, sunday_9pm, header="JUICED", tz=tz)
    assert not weekly_recap(db, tg, sunday_9pm + timedelta(minutes=15), header="JUICED", tz=tz)  # once per week
    assert "WEEKLY RECAP" in msgs[0] and "1 of 1 tracked auctions closed under max bid" in msgs[0]


def test_min_tier_strong_only_sends_sold_backed_deals(tmp_path):
    fx = json.loads(FIX.read_text())
    now = datetime.now(timezone.utc)
    cfg = all_features_cfg(alerts={"min_tier": "strong"})
    db = DB(tmp_path / "t.db")
    msgs = []
    sold = [FixtureSoldCompsProvider(fx["soldcomps"], PlayerIndex.from_watchlist(cfg.watchlist), now)]
    sc = Scanner(cfg, db=db, ebay=FixtureEbayClient(fx, CallBudget(800), now=now),
                 telegram=Telegram("", "", dry_run=True, sink=msgs.append), now=now, sold_providers=sold)
    sc.run()
    deal_msgs = [m for m in msgs if "/100" in m.split("\n")[0]]
    assert deal_msgs and all("SOLD comps" in m for m in deal_msgs)
    assert not any("WORTH INVESTIGATING" in m for m in deal_msgs)


def test_workflows_are_valid_yaml():
    import yaml
    root = Path(__file__).resolve().parent.parent / ".github" / "workflows"
    scan = yaml.safe_load((root / "scan.yml").read_text())
    on = scan.get("on", scan.get(True))
    assert "workflow_dispatch" in on and "schedule" in on
    assert scan["concurrency"]["cancel-in-progress"] is False
    steps = " ".join(str(s) for s in scan["jobs"]["scan"]["steps"])
    for secret_name in ["EBAY_CLIENT_ID", "EBAY_CLIENT_SECRET", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"]:
        assert f"secrets.{secret_name}" in steps
    yaml.safe_load((root / "tests.yml").read_text())


# ---------------------------------------------------------------------- Phase 1 shadow mode
def test_live_settings_auctions_only_and_grade_flips_held(tmp_path):
    from sniper.config import Config
    msgs = []
    db_path = tmp_path / "live.db"
    rc = pipeline.main(["--dry-run", "--budget", "800", "--db", str(db_path)], sink=msgs.append)
    assert rc == 0
    assert not any("GRADE FLIP" in m.split("\n")[0] for m in msgs)      # bankroll $300 < $1000
    db = DB(db_path)
    modes = {r["mode"] for r in db.conn.execute("SELECT mode FROM query_stats")}
    assert modes == {"auction_ending"}                                     # no Buy It Now calls at all
    rows = {(r["plan"], r["title"][:20]): r for r in db.conn.execute("SELECT * FROM candidates")}
    assert any(p == "grade" for p, _ in rows) and any(p == "quick" for p, _ in rows)
    for r in rows.values():
        assert r["old_decision"] in ("alert", "pass") and r["new_decision"] in ("alert", "pass")
    assert Config.load().get("bankroll") == 300


def test_grade_flip_ev_gate_when_bankroll_allows(tmp_path):
    # Default odds: Skenes ($22 in, PSA 10 ~$164) is +$62 if it's a 10 but negative on expectation -> not sent.
    msgs = run_dry(tmp_path)
    assert not any("GRADE FLIP" in m.split("\n")[0] for m in msgs)
    db = DB(tmp_path / "d.db")
    g = db.conn.execute("SELECT * FROM candidates WHERE plan='grade'").fetchone()
    assert g["old_decision"] == "alert" and g["new_decision"] == "pass" and g["new_net"] < 0 < g["best_net"]
    assert json.loads(g["details"])["outcomes"]["psa10"]["p"] == pytest.approx(0.2)


def test_shadow_rows_are_not_duplicated_across_runs(tmp_path):
    run_dry(tmp_path)
    db = DB(tmp_path / "d.db")
    n1 = db.conn.execute("SELECT COUNT(*) FROM candidates").fetchone()[0]
    db.close()
    run_dry(tmp_path)
    db = DB(tmp_path / "d.db")
    assert db.conn.execute("SELECT COUNT(*) FROM candidates").fetchone()[0] == n1
    assert db.conn.execute("SELECT MAX(times_seen) FROM candidates").fetchone()[0] == 2
