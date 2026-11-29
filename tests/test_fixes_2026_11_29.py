"""Regression tests for the 2026-11-29 consistency fixes (no strategy change).

1. Time-stop 6h really off on Bybit (the production call, not only the function default).
2-3. Unfilled Bybit Limit entries journaled as PENDING, then OPEN (with real fill price/time and
     _risk_opened) or CANCELLED; context and engine survive the fill.
4. Pending bot Limit orders count in the race guard and as exposure.
5. Stale-limit cleanup touches only bot entry orders and reads every page.
6. Peak trail state lives next to the trade journal.
7. Ruleset version bumped for the new exits.
8. The dashboard trade-detail GET no longer writes to the journal.
9. news_sentiment type hints resolve.
"""
import inspect
import os
import sqlite3
import sys
import tempfile
import time
import typing
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import telegram_bot
from services import bybit_execution_service as bes
from services.trade_journal_service import TradeJournalService, get_trade_journal_db_path


def _tmp_journal() -> TradeJournalService:
    d = tempfile.mkdtemp()
    return TradeJournalService(db_path=Path(d) / "journal.db")


def _status(journal: TradeJournalService, trade_id: str) -> dict:
    with sqlite3.connect(journal.db_path) as conn:
        conn.row_factory = sqlite3.Row
        return dict(conn.execute("SELECT * FROM trade_journal WHERE trade_id = ?", (trade_id,)).fetchone())


def _pending(journal: TradeJournalService, symbol="SOLUSDT", link="msSOLUSDTL29000000") -> str:
    return journal.record_entry(
        broker="BYBIT", symbol=symbol, side="LONG", entry_price=100.0, notional_usd=5000.0,
        context={"engine": "LIQUIDITY_SWEEP_MR", "sl_pct": 1.2}, client_order_id=link,
        engine="LIQUIDITY_SWEEP_MR", context_key="CTX", status="PENDING",
    )


class TestTimeStopOffOnBybit(unittest.TestCase):
    def test_production_call_uses_disabled_flag(self):
        self.assertFalse(telegram_bot.BYBIT_TIME_STOP_ENABLED)
        src = inspect.getsource(telegram_bot._sync_crypto_risk_and_screening)
        self.assertIn("enable_time_stop=BYBIT_TIME_STOP_ENABLED", src)
        self.assertNotIn("enable_time_stop=True", src)

    def test_stalled_trade_not_closed_with_production_flag(self):
        close = MagicMock(return_value={"ok": True})
        closed = telegram_bot._apply_dynamic_ratchet_and_exits(
            broker="BYBIT", symbol="XRPUSDT", side_norm="SHORT", entry_price=1.0, current_price=0.999,
            current_sl=1.015, pnl_pct=0.10, unrealized_usd=1.0, notional_usd=1000.0, atr_pct=1.0,
            macro_bias="NEUTRAL", stage_map={"XRPUSDT": "INITIAL"}, update_sl_fn=MagicMock(return_value={"ok": True}),
            close_fn=close, bar_minutes=15, adaptive_params={}, notification_events=[],
            peak_state_map={"BYBIT:XRPUSDT": {"peak": 0.25, "opened_epoch": 1000.0, "notified_trail_lock": -999.0}},
            now_epoch=1000.0 + 7 * 3600.0, enable_time_stop=telegram_bot.BYBIT_TIME_STOP_ENABLED,
        )
        self.assertFalse(closed)
        close.assert_not_called()


class TestPendingJournalLifecycle(unittest.TestCase):
    def test_pending_is_not_open_and_activates_with_context(self):
        j = _tmp_journal()
        tid = _pending(j)
        self.assertEqual(_status(j, tid)["status"], "PENDING")
        self.assertEqual(j.get_open_trade_ids(), [])
        self.assertEqual(len(j.get_pending_entries("BYBIT")), 1)

        self.assertTrue(j.activate_pending_entry(tid, fill_price=99.9, filled_at_iso="2026-11-29T10:00:00+01:00"))
        self.assertFalse(j.activate_pending_entry(tid, fill_price=1.0))  # idempotent
        row = _status(j, tid)
        self.assertEqual(row["status"], "OPEN")
        self.assertAlmostEqual(row["entry_price"], 99.9)
        self.assertEqual(row["opened_at"], "2026-11-29T10:00:00+01:00")

        j.record_exit(broker="BYBIT", symbol="SOLUSDT", exit_price=101.0, pnl_usd=50.0, pnl_pct=1.0, close_reason="TP")
        row = _status(j, tid)
        self.assertEqual(row["status"], "CLOSED")
        self.assertEqual(row["engine"], "LIQUIDITY_SWEEP_MR")
        self.assertEqual(row["side"], "LONG")
        with sqlite3.connect(j.db_path) as conn:
            n_untracked = conn.execute("SELECT COUNT(*) FROM trade_journal WHERE trade_id LIKE '%untracked%'").fetchone()[0]
        self.assertEqual(n_untracked, 0)

    def test_cancelled_pending_excluded_from_learning(self):
        j = _tmp_journal()
        tid = _pending(j)
        self.assertTrue(j.cancel_pending_entry(tid, "EC_PostOnlyWillTakeLiquidity"))
        self.assertEqual(_status(j, tid)["status"], "CANCELLED")
        self.assertEqual(j.get_open_trade_ids(), [])
        self.assertEqual(j.get_pending_entries("BYBIT"), [])

    def test_invalid_status_rejected(self):
        j = _tmp_journal()
        with self.assertRaises(ValueError):
            j.record_entry(broker="BYBIT", symbol="X", side="LONG", entry_price=1.0, notional_usd=1.0,
                           context={}, status="CLOSED")


class TestReconcilePendingEntries(unittest.TestCase):
    def _run(self, journal, order_info, open_symbols=(), entry_prices=None, side_effect=None, now=None):
        svc = MagicMock()
        if side_effect is not None:
            svc.get_order_by_link_id.side_effect = side_effect
        else:
            svc.get_order_by_link_id.return_value = order_info
        risk_opened = MagicMock()
        with patch.object(telegram_bot, "trade_journal_svc", journal), \
             patch.object(telegram_bot, "bybit_service", svc), \
             patch.object(telegram_bot, "_risk_opened", risk_opened):
            stats = telegram_bot._reconcile_bybit_pending_entries(set(open_symbols), entry_prices or {}, now_epoch=now)
        return stats, risk_opened

    def test_filled_becomes_open_and_counts_risk(self):
        j = _tmp_journal()
        tid = _pending(j)
        info = {"order_status": "Filled", "avg_price": 99.5, "cum_exec_qty": 50.0, "updated_ms": 1764406800000}
        stats, risk_opened = self._run(j, info)
        self.assertEqual(stats["activated"], 1)
        risk_opened.assert_called_once()
        row = _status(j, tid)
        self.assertEqual(row["status"], "OPEN")
        self.assertAlmostEqual(row["entry_price"], 99.5)
        # second cycle: nothing left to do, risk not counted twice
        stats, risk_opened = self._run(j, info)
        self.assertEqual(stats["activated"], 0)
        risk_opened.assert_not_called()

    def test_postonly_cancel_becomes_cancelled(self):
        j = _tmp_journal()
        tid = _pending(j)
        stats, risk_opened = self._run(j, {"order_status": "Cancelled", "cum_exec_qty": 0.0,
                                           "reject_reason": "EC_PostOnlyWillTakeLiquidity"})
        self.assertEqual(stats["cancelled"], 1)
        risk_opened.assert_not_called()
        self.assertEqual(_status(j, tid)["status"], "CANCELLED")

    def test_partially_filled_then_cancelled_is_open(self):
        j = _tmp_journal()
        tid = _pending(j)
        stats, _ = self._run(j, {"order_status": "PartiallyFilledCanceled", "cum_exec_qty": 3.0, "avg_price": 99.8})
        self.assertEqual(stats["activated"], 1)
        self.assertEqual(_status(j, tid)["status"], "OPEN")

    def test_still_new_stays_pending(self):
        j = _tmp_journal()
        tid = _pending(j)
        stats, _ = self._run(j, {"order_status": "New", "cum_exec_qty": 0.0})
        self.assertEqual(stats["pending"], 1)
        self.assertEqual(_status(j, tid)["status"], "PENDING")

    def test_not_found_with_position_becomes_open(self):
        j = _tmp_journal()
        tid = _pending(j)
        stats, risk_opened = self._run(j, None, open_symbols={"SOLUSDT"}, entry_prices={"SOLUSDT": 99.7})
        self.assertEqual(stats["activated"], 1)
        risk_opened.assert_called_once()
        self.assertAlmostEqual(_status(j, tid)["entry_price"], 99.7)

    def test_not_found_without_position_cancelled_only_after_timeout(self):
        j = _tmp_journal()
        tid = _pending(j)
        stats, _ = self._run(j, None, now=time.time() + 60)
        self.assertEqual(_status(j, tid)["status"], "PENDING")
        stats, _ = self._run(j, None, now=time.time() + (telegram_bot.PENDING_LIMIT_NOT_FOUND_MAX_HOURS + 1) * 3600)
        self.assertEqual(stats["cancelled"], 1)
        self.assertEqual(_status(j, tid)["status"], "CANCELLED")

    def test_read_error_keeps_pending(self):
        j = _tmp_journal()
        tid = _pending(j)
        stats, risk_opened = self._run(j, None, side_effect=RuntimeError("timeout"))
        self.assertEqual(stats["pending"], 1)
        risk_opened.assert_not_called()
        self.assertEqual(_status(j, tid)["status"], "PENDING")


def _order(link="msSOLUSDTL1", status="New", otype="Limit", created_ms=0, reduce_only=False, stop_type="", sym="SOLUSDT"):
    return {"symbol": sym, "orderId": f"id-{link}", "orderLinkId": link, "orderStatus": status, "orderType": otype,
            "createdTime": str(created_ms), "reduceOnly": reduce_only, "stopOrderType": stop_type,
            "price": "100", "qty": "10", "stopLoss": "98.8", "side": "Buy"}


def _service_with_pages(pages):
    svc = bes.BybitExecutionService.__new__(bes.BybitExecutionService)
    svc.session = MagicMock()
    responses = []
    for i, page in enumerate(pages):
        cursor = f"c{i + 1}" if i + 1 < len(pages) else ""
        responses.append({"retCode": 0, "result": {"list": page, "nextPageCursor": cursor}})
    svc.session.get_open_orders.side_effect = responses
    svc.session.cancel_order.return_value = {"retCode": 0}
    return svc


class TestPendingOrdersExposure(unittest.TestCase):
    def test_bot_link_prefix_matches_link_id_builder(self):
        self.assertTrue(bes.make_order_link_id("SOLUSDT", "LONG", 1764406800).startswith(bes.BOT_ORDER_LINK_PREFIX))

    def test_is_bot_entry_order_filters(self):
        self.assertTrue(bes.is_bot_entry_order(_order()))
        self.assertTrue(bes.is_bot_entry_order(_order(status="PartiallyFilled")))
        self.assertFalse(bes.is_bot_entry_order(_order(link="manual-123")))
        self.assertFalse(bes.is_bot_entry_order(_order(reduce_only=True)))
        self.assertFalse(bes.is_bot_entry_order(_order(stop_type="TakeProfit")))
        self.assertFalse(bes.is_bot_entry_order(_order(otype="Market")))
        self.assertFalse(bes.is_bot_entry_order(_order(status="Untriggered")))

    def test_pending_orders_read_every_page(self):
        svc = _service_with_pages([[_order(link="msA")], [_order(link="manual"), _order(link="msB", sym="ETHUSDT")]])
        orders = svc.get_pending_entry_orders()
        self.assertEqual([o["order_link_id"] for o in orders], ["msA", "msB"])
        self.assertEqual(svc.session.get_open_orders.call_count, 2)
        self.assertAlmostEqual(orders[0]["notional_usd"], 1000.0)

    def test_cancel_stale_only_old_bot_orders(self):
        now_ms = 1_800_000_000_000
        old = now_ms - 3 * 3600 * 1000
        fresh = now_ms - 600 * 1000
        svc = _service_with_pages([[
            _order(link="msOLD", created_ms=old),
            _order(link="msFRESH", created_ms=fresh),
            _order(link="manual-old", created_ms=old),
            _order(link="msRO", created_ms=old, reduce_only=True),
        ]])
        n = svc.cancel_stale_limit_orders(max_age_hours=2.0, now_ms=now_ms)
        self.assertEqual(n, 1)
        svc.session.cancel_order.assert_called_once_with(category="linear", symbol="SOLUSDT", orderId="id-msOLD")

    def test_race_guard_sees_pending_order_and_fails_safe(self):
        svc = MagicMock()
        svc.get_open_positions.return_value = []
        svc.get_pending_entry_orders.return_value = [{"symbol": "SOLUSDT"}]
        with patch.object(telegram_bot, "bybit_service", svc):
            self.assertTrue(telegram_bot._has_open_position("SOLUSDT"))
            self.assertFalse(telegram_bot._has_open_position("ETHUSDT"))
            svc.get_pending_entry_orders.side_effect = RuntimeError("down")
            self.assertTrue(telegram_bot._has_open_position("ETHUSDT"))

    def test_pending_orders_as_exposure_shape(self):
        exp = telegram_bot._pending_orders_as_exposure([{"symbol": "SOLUSDT", "price": 100.0, "qty": 10.0, "stop_loss": 98.8}])
        self.assertEqual(exp[0]["symbol"], "SOLUSDT")
        self.assertAlmostEqual(exp[0]["size"] * exp[0]["entry_price"], 1000.0)
        self.assertAlmostEqual(exp[0]["stop_loss"], 98.8)

    def test_no_hardcoded_bybit_credentials(self):
        src = inspect.getsource(bes.BybitExecutionService.__init__)
        self.assertIn('os.getenv("BYBIT_API_KEY", "")', src)
        self.assertIn('os.getenv("BYBIT_API_SECRET", "")', src)


class TestSmallConsistencyFixes(unittest.TestCase):
    def test_peak_state_next_to_journal(self):
        self.assertEqual(Path(telegram_bot._get_peak_state_path()).parent, get_trade_journal_db_path().parent)

    def test_ruleset_version_bumped(self):
        from services.strategy_engines_service import STRATEGY_RULESET_VERSION
        self.assertEqual(STRATEGY_RULESET_VERSION, "2026-11-29.1")

    def test_trade_detail_get_does_not_write_journal(self):
        from services import dashboard_web_service
        src = inspect.getsource(dashboard_web_service.handle_trade_history_detail_api)
        self.assertNotIn("UPDATE trade_journal", src)

    def test_news_sentiment_type_hints_resolve(self):
        from services.news_sentiment import NewsSentimentService
        hints = typing.get_type_hints(NewsSentimentService.fact_check_geopolitical_event)
        self.assertIn("return", hints)


if __name__ == "__main__":
    unittest.main()
