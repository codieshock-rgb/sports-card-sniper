"""Ledger + Telegram commands (fake Telegram), daily shadow report, getUpdates errors."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from conftest import FakeResp, FakeSession
from sniper.alerts import Telegram
from sniper.backup import compare_manifests, db_manifest
from sniper.costmodel import CostModel
from sniper.db import DB
from sniper.ledger import CommandProcessor, shadow_report

TZ = ZoneInfo("America/Detroit")
NOW = datetime(2026, 12, 15, 22, 0, tzinfo=timezone.utc)
CHAT = "4242"


class FakeTelegram:
    """Stands in for alerts.Telegram: queued getUpdates batches, records what was sent."""

    def __init__(self, batches=None, error=None, chat_id=CHAT):
        self.batches = list(batches or [])
        self.error = error
        self.chat_id = chat_id
        self.sent = []
        self.offsets = []
        self.dry_run = False

    @property
    def configured(self):
        return True

    def get_updates(self, offset=None, limit=50):
        self.offsets.append(offset)
        if self.error:
            return [], self.error
        return (self.batches.pop(0) if self.batches else []), None

    def send(self, text):
        self.sent.append(text)
        return True


def upd(uid, text, chat=CHAT, reply_text=None):
    msg = {"message_id": uid, "chat": {"id": int(chat)}, "text": text}
    if reply_text:
        msg["reply_to_message"] = {"text": reply_text}
    return {"update_id": uid, "message": msg}


@pytest.fixture
def db(tmp_path):
    d = DB(tmp_path / "l.db")
    d.add_alert({"item_id": "v1|111111111|0", "kind": "grade", "tier": "investigate", "price": 19.99,
                 "shipping": 2.0, "title": "2020 Prizm Justin Jefferson #398 RWB", "url": "https://www.ebay.com/itm/111111111"},
                NOW.timestamp() - 3600)
    d.upsert_listing({"item_id": "v1|111111111|0", "title": "2020 Prizm Justin Jefferson #398 RWB", "price": 19.99,
                      "shipping": 2.0, "url": "https://www.ebay.com/itm/111111111"}, NOW.timestamp() - 3600)
    return d


def proc(db, tg):
    return CommandProcessor(db, tg, CostModel(), NOW)


def test_bought_by_reply_sold_and_ledger(db):
    alert_text = "JUICED · GRADE FLIP\n2020 Prizm Justin Jefferson\nhttps://www.ebay.com/itm/111111111"
    tg = FakeTelegram([[upd(1, "/bought 19.99", reply_text=alert_text)],
                       [upd(2, "/graded 111111111 10"), upd(3, "/sold 111111111 181 0")],
                       [upd(4, "/ledger")]])
    p = proc(db, tg)
    assert p.poll()["processed"] == 1
    row = db.purchase("v1|111111111|0")
    assert row["price"] == 19.99 and row["shipping"] == 2.0 and row["all_in"] == pytest.approx(23.31)
    assert row["plan"] == "grade" and row["alert_id"] is not None
    assert "Logged buy" in tg.sent[-1] and "$23.31" in tg.sent[-1]
    p.poll()
    assert db.grading("v1|111111111|0")["grade"] == "10"
    sale = db.conn.execute("SELECT * FROM sales").fetchone()
    expected = CostModel().realized(23.31, 181, 0.0, graded=True)["net"]
    assert sale["net"] == pytest.approx(expected) and sale["graded"] == 1
    p.poll()
    assert "LEDGER" in tg.sent[-1] and "Bought 1" in tg.sent[-1] and "sold 1" in tg.sent[-1]
    assert db.get_meta("tg_last_update_id") == "4"
    assert tg.offsets[1:] == [2, 4]


def test_commands_are_idempotent(db):
    batch = [upd(10, "/bought 111111111 20 2"), upd(11, "/skip 999999999")]
    tg = FakeTelegram([batch, batch, [upd(12, "/bought 111111111 18 2")]])
    p = proc(db, tg)
    p.poll()
    db.set_meta("tg_last_update_id", "0")      # e.g. a run died before saving the offset
    assert p.poll()["processed"] == 0            # same updates again: nothing applied twice
    assert db.conn.execute("SELECT COUNT(*) FROM purchases").fetchone()[0] == 1
    p.poll()                                     # a new /bought for the same item corrects it
    assert db.conn.execute("SELECT COUNT(*) FROM purchases").fetchone()[0] == 1
    assert db.purchase("v1|111111111|0")["price"] == 18
    assert "Updated buy" in tg.sent[-1]
    skip = db.conn.execute("SELECT * FROM candidates WHERE item_id='v1|999999999|0'").fetchone()
    assert skip["user_action"] == "skip"


def test_other_chats_are_ignored_silently(db):
    tg = FakeTelegram([[upd(20, "/bought 111111111 1", chat="777"), upd(21, "hello")]])
    out = proc(db, tg).poll()
    assert out == {"processed": 0, "ignored": 2, "error": None}
    assert tg.sent == [] and db.purchase("v1|111111111|0") is None
    assert db.get_meta("tg_last_update_id") == "21"


def test_bad_input_gets_usage_not_a_crash(db):
    tg = FakeTelegram([[upd(30, "/sold 111111111 abc"), upd(31, "/bought"), upd(32, "/graded 111111111 eleven"),
                        upd(33, "/sold 111111111 50"), upd(34, "/whatever"), upd(35, "/bought@JuicedBot 111111111 $21.50")]])
    proc(db, tg).poll()
    assert "Usage: /sold" in tg.sent[0] and "Usage: /bought" in tg.sent[1] and "Usage: /graded" in tg.sent[2]
    assert "No /bought on file" in tg.sent[3] and "Unknown command" in tg.sent[4]
    assert db.purchase("v1|111111111|0")["price"] == 21.50


def test_webhook_error_is_reported_once_a_day(db):
    tg = FakeTelegram(error="webhook")
    p = proc(db, tg)
    assert p.poll()["error"] == "webhook"
    p.poll()
    assert len(tg.sent) == 1 and "webhook" in tg.sent[0]


def test_real_telegram_get_updates_handles_409_and_success():
    s409 = FakeSession([FakeResp(409, {"ok": False, "description": "Conflict: can't use getUpdates method while webhook is active"})])
    t = Telegram("123:abc", CHAT, session=s409)
    assert t.get_updates(5) == ([], "webhook")
    assert s409.calls[0]["params"]["offset"] == 5 and s409.calls[0]["method"] == "GET"
    ok = FakeSession([FakeResp(200, {"ok": True, "result": [upd(1, "/ledger")]})])
    updates, err = Telegram("123:abc", CHAT, session=ok).get_updates()
    assert err is None and updates[0]["update_id"] == 1
    assert Telegram("", "", dry_run=True).get_updates() == ([], None)


def test_daily_shadow_report_once_after_8pm(db):
    base = {"title": "Card", "price": 10, "shipping": 1, "market_value": 50}
    db.upsert_candidate({**base, "item_id": "a", "plan": "quick", "old_decision": "alert", "new_decision": "alert",
                         "old_net": 20, "new_net": 18}, NOW.timestamp())
    db.upsert_candidate({**base, "item_id": "b", "plan": "quick", "old_decision": "alert", "new_decision": "pass",
                         "old_net": 9, "new_net": 6, "new_reason": "net $6.00 < $8"}, NOW.timestamp())
    db.upsert_candidate({**base, "item_id": "c", "plan": "grade", "old_decision": "alert", "new_decision": "pass",
                         "old_net": 101.6, "new_net": -3.9, "title": "Jefferson RWB"}, NOW.timestamp())
    tg = FakeTelegram()
    seven_pm = datetime(2026, 12, 15, 19, 0, tzinfo=TZ)
    assert not shadow_report(db, tg, seven_pm, header="JUICED", tz=TZ, hour=20)
    eight = datetime(2026, 12, 15, 20, 5, tzinfo=TZ)
    assert shadow_report(db, tg, eight, header="JUICED", tz=TZ, hour=20, bankroll=300, grade_min_bankroll=1000)
    assert not shadow_report(db, tg, eight + timedelta(minutes=15), header="JUICED", tz=TZ, hour=20)
    msg = tg.sent[0]
    assert "Quick flips: 2 priced · old rules alert 2 · new rules 1 · both 1" in msg
    assert "Grade flips: 1 checked" in msg and "shadow until bankroll" in msg
    lines = msg.split("\n")
    i = lines.index("Biggest disagreements:")
    assert "Jefferson RWB" in lines[i + 1]          # biggest gap first


def test_ledger_rows_never_pruned_and_backup_guards_them(db, tmp_path):
    db.record_purchase({"item_id": "x", "price": 1, "shipping": 0, "tax": 0.06, "all_in": 1.06}, 0.0)
    db.upsert_candidate({"item_id": "x", "plan": "quick"}, 0.0)
    db.prune(NOW.timestamp() + 10 * 365 * 86400, {})
    assert db.purchase("x") is not None
    assert db.conn.execute("SELECT COUNT(*) FROM candidates").fetchone()[0] == 1
    db.commit()
    before = db_manifest(db.path, NOW)
    assert before["ok"] and before["counts"]["purchases"] == 1
    db.conn.execute("DELETE FROM purchases")
    db.commit()
    after = db_manifest(db.path, NOW)
    assert any("purchases" in p for p in compare_manifests(after, before))


def test_pre_phase1_database_upgrades_in_place(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    d = DB(path)
    for t in ("candidates", "purchases", "grading_submissions", "sales", "telegram_updates"):
        d.conn.execute(f"DROP TABLE {t}")
    d.close()
    m = db_manifest(path, NOW)
    assert m["ok"]                                  # an old snapshot still verifies and restores
    DB(path).close()
    tables = {r[0] for r in sqlite3.connect(path).execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"candidates", "purchases", "sales"} <= tables
    assert not compare_manifests(db_manifest(path, NOW), m)
