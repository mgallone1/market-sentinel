import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import telegram_bot
from services.learning_engine_service import compute_atr_ratchet_levels


class TestBotLearningWiring(unittest.TestCase):
    def test_concurrent_cap_uses_risk_config(self):
        self.assertGreaterEqual(telegram_bot._RISK_CFG.max_concurrent_trades, 6)

    def test_log_shadow_rejection_calls_journal(self):
        with patch.object(telegram_bot.trade_journal_svc, "record_shadow_signal", return_value=42) as mock_rec:
            telegram_bot._log_shadow_rejection(
                broker="BYBIT",
                symbol="BTCUSDT",
                side="LONG",
                engine="TREND_PULLBACK",
                macro_bias="BULLISH",
                atr_pct=1.4,
                rome_hour=15,
                reject_reason="CHOP_ADX_LOW",
                signal_price=95000.0,
                sl_pct=1.5,
                tp_pct=3.0,
                features={"adx": 14.0},
            )
            mock_rec.assert_called_once()
            kwargs = mock_rec.call_args.kwargs
            self.assertEqual(kwargs["broker"], "BYBIT")
            self.assertEqual(kwargs["symbol"], "BTCUSDT")
            self.assertEqual(kwargs["reject_reason"], "CHOP_ADX_LOW")
            self.assertIn("BYBIT|LONG|", kwargs["context_key"])
            self.assertIn("TREND_PULLBACK", kwargs["context_key"])

    def test_apply_context_allocation_blocks_and_scales(self):
        with patch.object(
            telegram_bot.learning_engine,
            "compute_context_allocation",
            return_value={"mode": "SHADOW", "scale": 0.0},
        ):
            allowed, notional, alloc = telegram_bot._apply_context_allocation("CTX", 100.0, 500.0, 15.0)
            self.assertFalse(allowed)
            self.assertEqual(notional, 0.0)
            self.assertEqual(alloc["mode"], "SHADOW")

        with patch.object(
            telegram_bot.learning_engine,
            "compute_context_allocation",
            return_value={"mode": "BOOSTED", "scale": 1.25},
        ):
            allowed, notional, alloc = telegram_bot._apply_context_allocation("CTX", 100.0, 500.0, 15.0, gate_scale=1.0)
            self.assertTrue(allowed)
            self.assertAlmostEqual(notional, 125.0)

    def test_dynamic_atr_ratchet_be_floor_and_no_phantom_alert_on_error(self):
        levels = compute_atr_ratchet_levels(side="LONG", entry_price=100.0, atr_pct=0.5)
        self.assertGreaterEqual(levels["be_lock_pct"], 0.25)

        stage_map = {}
        notifications = []
        mock_update_sl = MagicMock(return_value={"error": "exchange_rejected"})
        mock_close = MagicMock(return_value={"error": "close_rejected"})

        closed = telegram_bot._apply_dynamic_ratchet_and_exits(
            broker="ALPACA",
            symbol="AAPL",
            side_norm="LONG",
            entry_price=200.0,
            current_price=205.0,
            current_sl=195.0,
            pnl_pct=2.5,
            unrealized_usd=25.0,
            notional_usd=1000.0,
            atr_pct=1.0,
            macro_bias="BULLISH",
            stage_map=stage_map,
            update_sl_fn=mock_update_sl,
            close_fn=mock_close,
            bar_minutes=60,
            adaptive_params={},
            notification_events=notifications,
        )
        self.assertFalse(closed)
        self.assertEqual(notifications, [])
        self.assertEqual(stage_map.get("AAPL"), "INITIAL")

    def test_execution_services_support_limit_and_market_orders(self):
        import inspect
        from services.alpaca_execution_service import AlpacaExecutionService
        from services.bybit_execution_service import BybitExecutionService

        alpaca_sig = inspect.signature(AlpacaExecutionService.place_bracket_order)
        self.assertIn("order_type", alpaca_sig.parameters)
        self.assertIn("limit_price", alpaca_sig.parameters)

        bybit_sig = inspect.signature(BybitExecutionService.place_order)
        self.assertIn("order_type", bybit_sig.parameters)
        self.assertIn("limit_price", bybit_sig.parameters)
        self.assertIn("post_only", bybit_sig.parameters)

    def test_timemachine_precheck_logs_shadow_rejection_when_blocked(self):
        import pandas as pd
        idx = pd.date_range("2026-01-01 00:00", periods=50, freq="15min", tz="UTC")
        closes = [100.0 * (0.993 ** i) for i in range(50)]
        df_bear = pd.DataFrame(
            {
                "Open": closes,
                "High": [c + 0.2 for c in closes],
                "Low": [c - 0.2 for c in closes],
                "Close": closes,
                "Volume": [1000.0] * 50,
            },
            index=idx,
        )
        with patch.object(telegram_bot.trade_journal_svc, "record_shadow_signal", return_value=77) as mock_rec:
            ok, res = telegram_bot._timemachine_precheck_or_reject(
                broker="BYBIT",
                symbol="BTCUSDT",
                df_bars=df_bear,
                side="LONG",
                engine="INTRADAY_MOMENTUM",
                macro_bias="NEUTRAL",
                atr_pct=1.0,
                rome_hour=15,
                signal_price=75.0,
                sl_pct=1.0,
                tp_pct=2.5,
                features={"rsi": 50.0},
                context_key="BYBIT|LONG|NEUTRAL|MED|EU|INTRADAY_MOMENTUM",
                fee_rt_pct=0.12,
                interval_minutes=15,
            )
            self.assertFalse(ok)
            self.assertIn(res["reason"], ("TIMEMACHINE_NEG_EXPECTANCY", "TIMEMACHINE_LOW_WIN_PROB"))
            mock_rec.assert_called_once()

    def test_explicit_memory_update_text_distinguishes_portfolio_followups(self):
        self.assertFalse(
            telegram_bot.is_explicit_memory_update_text(
                "Dato che il mio orizzonte temporale è basso non voglio rischiare più"
            )
        )
        self.assertFalse(
            telegram_bot.is_explicit_memory_update_text(
                "Si ma non parlo del bot di trading parlo della mia operatività di investimento"
            )
        )
        self.assertTrue(
            telegram_bot.is_explicit_memory_update_text(
                "Ricordati che non ho un PAC attivo e aggiorna il profilo"
            )
        )

    def test_early_be_and_continuous_peak_trail_with_min_step(self):
        stage_map = {}
        peak_state = {}
        notifications = []
        sl_updates = []

        def mock_update_sl(sym, sl_val):
            sl_updates.append((sym, sl_val))
            return {"ok": True}

        mock_close = MagicMock(return_value={"ok": True})

        # 1) A +0.58% -> scatta EARLY_BE (+0.30% = 100.30 su entry 100: copre fee round-trip + slippage)
        closed = telegram_bot._apply_dynamic_ratchet_and_exits(
            broker="BYBIT",
            symbol="SOLUSDT",
            side_norm="LONG",
            entry_price=100.0,
            current_price=100.58,
            current_sl=99.0,
            pnl_pct=0.58,
            unrealized_usd=5.8,
            notional_usd=1000.0,
            atr_pct=1.0,
            macro_bias="NEUTRAL",
            stage_map=stage_map,
            update_sl_fn=mock_update_sl,
            close_fn=mock_close,
            bar_minutes=15,
            adaptive_params={},
            notification_events=notifications,
            peak_state_map=peak_state,
            now_epoch=1000.0,
        )
        self.assertFalse(closed)
        self.assertEqual(stage_map["SOLUSDT"], "EARLY_BE")
        self.assertAlmostEqual(sl_updates[-1][1], 100.30, places=4)
        self.assertEqual(len(notifications), 1)

        # 2) A +0.85% -> scatta PEAK_TRAIL (0.85 - 0.45 = +0.40% -> 100.40)
        closed = telegram_bot._apply_dynamic_ratchet_and_exits(
            broker="BYBIT",
            symbol="SOLUSDT",
            side_norm="LONG",
            entry_price=100.0,
            current_price=100.85,
            current_sl=100.30,
            pnl_pct=0.85,
            unrealized_usd=8.5,
            notional_usd=1000.0,
            atr_pct=1.0,
            macro_bias="NEUTRAL",
            stage_map=stage_map,
            update_sl_fn=mock_update_sl,
            close_fn=mock_close,
            bar_minutes=15,
            adaptive_params={},
            notification_events=notifications,
            peak_state_map=peak_state,
            now_epoch=1060.0,
        )
        self.assertFalse(closed)
        self.assertEqual(stage_map["SOLUSDT"], "PEAK_TRAIL")
        self.assertAlmostEqual(sl_updates[-1][1], 100.40, places=4)
        self.assertEqual(len(notifications), 2)

        # 3) Micro-movimento +0.89% -> step +0.04% < min_sl_step_pct (0.08%) -> nessun call API
        prev_count = len(sl_updates)
        telegram_bot._apply_dynamic_ratchet_and_exits(
            broker="BYBIT",
            symbol="SOLUSDT",
            side_norm="LONG",
            entry_price=100.0,
            current_price=100.89,
            current_sl=100.40,
            pnl_pct=0.89,
            unrealized_usd=8.9,
            notional_usd=1000.0,
            atr_pct=1.0,
            macro_bias="NEUTRAL",
            stage_map=stage_map,
            update_sl_fn=mock_update_sl,
            close_fn=mock_close,
            bar_minutes=15,
            adaptive_params={},
            notification_events=notifications,
            peak_state_map=peak_state,
            now_epoch=1120.0,
        )
        self.assertEqual(len(sl_updates), prev_count)

    def test_time_stop_6h_closes_stalled_bybit_trade(self):
        stage_map = {"XRPUSDT": "INITIAL"}
        peak_state = {
            "BYBIT:XRPUSDT": {
                "peak": 0.25,
                "opened_epoch": 1000.0,
                "notified_trail_lock": -999.0,
            }
        }
        notifications = []
        mock_update_sl = MagicMock(return_value={"ok": True})
        mock_close = MagicMock(return_value={"ok": True})

        with patch.object(telegram_bot.trade_journal_svc, "record_exit"):
            closed_default = telegram_bot._apply_dynamic_ratchet_and_exits(
                broker="BYBIT",
                symbol="XRPUSDT",
                side_norm="SHORT",
                entry_price=1.0,
                current_price=0.999,
                current_sl=1.015,
                pnl_pct=0.10,
                unrealized_usd=1.0,
                notional_usd=1000.0,
                atr_pct=1.0,
                macro_bias="NEUTRAL",
                stage_map=stage_map,
                update_sl_fn=mock_update_sl,
                close_fn=mock_close,
                bar_minutes=15,
                adaptive_params={},
                notification_events=notifications,
                peak_state_map=peak_state,
                now_epoch=1000.0 + 6.1 * 3600.0,
            )
            self.assertFalse(closed_default)
            mock_close.assert_not_called()

            closed = telegram_bot._apply_dynamic_ratchet_and_exits(
                broker="BYBIT",
                symbol="XRPUSDT",
                side_norm="SHORT",
                entry_price=1.0,
                current_price=0.999,
                current_sl=1.015,
                pnl_pct=0.10,
                unrealized_usd=1.0,
                notional_usd=1000.0,
                atr_pct=1.0,
                macro_bias="NEUTRAL",
                stage_map=stage_map,
                update_sl_fn=mock_update_sl,
                close_fn=mock_close,
                bar_minutes=15,
                adaptive_params={},
                notification_events=notifications,
                peak_state_map=peak_state,
                now_epoch=1000.0 + 6.1 * 3600.0,
                enable_time_stop=True,
            )
        self.assertTrue(closed)
        mock_close.assert_called_once_with("XRPUSDT")
        self.assertNotIn("XRPUSDT", stage_map)
        self.assertNotIn("BYBIT:XRPUSDT", peak_state)
        self.assertEqual(len(notifications), 1)
        self.assertIn("TIME-STOP", notifications[0])

    def test_collect_bybit_signals_blocks_long_when_allow_long_false(self):
        import pandas as pd
        idx_15 = pd.date_range("2026-11-29T10:00:00Z", periods=50, freq="15min")
        df_15 = pd.DataFrame(
            {
                "Open": [100.0] * 50,
                "High": [101.0] * 50,
                "Low": [99.0] * 50,
                "Close": [100.5] * 50,
                "Volume": [1000.0] * 50,
            },
            index=idx_15,
        )
        long_sig = {
            "triggered": True,
            "side": "LONG",
            "engine": "INTRADAY_MOMENTUM",
            "score": 82.0,
            "sl_pct": 1.2,
            "tp_pct": 3.6,
            "features": {"rsi": 55.0},
        }
        with patch.object(telegram_bot, "_fetch_bybit_closed_ohlcv", return_value=df_15), \
             patch.object(telegram_bot, "regime_router", return_value={"allowed_engines": ["INTRADAY_MOMENTUM"], "prefer_limit": False}), \
             patch.object(telegram_bot, "engine_intraday_momentum", return_value=long_sig), \
             patch.object(telegram_bot, "_log_shadow_rejection") as mock_shadow:
            res = telegram_bot._collect_bybit_signals(
                b_sym="ETHUSDT",
                b_yf="ETH-USD",
                macro_bias="NEUTRAL",
                c_funding=0.0,
                spread_bps=2.0,
                rome_hour=15,
                allow_long=False,
            )
            self.assertIsNone(res)
            mock_shadow.assert_called_once()
            self.assertEqual(mock_shadow.call_args.args[7], "BTC_4H_BEAR_NO_LONG")

            # SHORT nella stessa condizione resta consentito
            short_sig = {**long_sig, "side": "SHORT"}
            with patch.object(telegram_bot, "engine_intraday_momentum", return_value=short_sig):
                res_short = telegram_bot._collect_bybit_signals(
                    b_sym="ETHUSDT",
                    b_yf="ETH-USD",
                    macro_bias="NEUTRAL",
                    c_funding=0.0,
                    spread_bps=2.0,
                    rome_hour=15,
                    allow_long=False,
                )
            self.assertIsNotNone(res_short)
            self.assertEqual(res_short["signal"]["side"], "SHORT")


if __name__ == "__main__":
    unittest.main()
