"""Test di regressione per i bug corretti nell'audit di profittabilita' (2026-12).

Ogni test riproduce uno scenario che prima portava a perdite, ordini doppi o dati sbagliati.
"""
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import telegram_bot  # noqa: E402
from services import risk_limits  # noqa: E402
from services.alpaca_execution_service import AlpacaExecutionService, aggregate_closed_slices  # noqa: E402
from services.bybit_execution_service import BybitAPIError, BybitExecutionService, floor_to_step  # noqa: E402


def _bare_bybit(session):
    svc = BybitExecutionService.__new__(BybitExecutionService)
    svc.session = session
    return svc


# ---------------------------------------------------------------- Bybit: errore API != nessuna posizione

def test_get_open_positions_strict_raises_on_api_error():
    sess = MagicMock()
    sess.get_positions.return_value = {"retCode": 10006, "retMsg": "rate limit"}
    svc = _bare_bybit(sess)
    assert svc.get_open_positions() == []  # comportamento storico per dashboard/comandi
    with pytest.raises(BybitAPIError):
        svc.get_open_positions(strict=True)


def test_race_guard_blocks_on_read_error_and_on_pending_limit():
    fake = MagicMock()
    fake.get_open_positions.side_effect = BybitAPIError("timeout")
    with patch.object(telegram_bot, "bybit_service", fake):
        assert telegram_bot._has_open_position("SOLUSDT") is True

    fake = MagicMock()
    fake.get_open_positions.return_value = []
    fake.get_pending_entry_symbols.return_value = {"SOLUSDT"}
    with patch.object(telegram_bot, "bybit_service", fake):
        assert telegram_bot._has_open_position("SOLUSDT") is True
        assert telegram_bot._has_open_position("ETHUSDT") is False


def test_pending_entry_symbols_ignores_reduce_only():
    sess = MagicMock()
    sess.get_open_orders.return_value = {"retCode": 0, "result": {"list": [
        {"symbol": "SOLUSDT", "orderStatus": "New", "reduceOnly": False},
        {"symbol": "BTCUSDT", "orderStatus": "New", "reduceOnly": True},
    ]}}
    assert _bare_bybit(sess).get_pending_entry_symbols() == {"SOLUSDT"}


def _crypto_cycle(fake_service):
    evaluate = MagicMock(return_value=0.0)
    with patch.object(telegram_bot, "bybit_service", fake_service), \
         patch.object(telegram_bot, "_get_btc_macro_bias", return_value=("NEUTRAL", False)), \
         patch.object(telegram_bot, "_maybe_deduplicate_journal"), \
         patch.object(telegram_bot, "_get_approved_exit_params", return_value=None), \
         patch.object(telegram_bot, "_save_peak_pnl_state"), \
         patch.object(telegram_bot, "_risk_observe"), \
         patch.object(telegram_bot, "_evaluate_and_trade_bybit_candidate", evaluate):
        telegram_bot._sync_crypto_risk_and_screening()
    return evaluate


def test_crypto_cycle_skips_entries_when_wallet_unavailable():
    fake = MagicMock()
    fake.session.get_closed_pnl.return_value = {"retCode": 1}
    fake.get_open_positions.return_value = []
    fake.get_pending_entry_symbols.return_value = set()
    fake.get_wallet_summary.return_value = {"error": "timeout"}
    evaluate = _crypto_cycle(fake)
    evaluate.assert_not_called()  # prima: equity fittizia 160.000 e ingressi dimensionati su quella


def test_crypto_cycle_skips_everything_when_positions_unreadable():
    fake = MagicMock()
    fake.session.get_closed_pnl.return_value = {"retCode": 1}
    fake.get_open_positions.side_effect = BybitAPIError("rate limit")
    fake.get_wallet_summary.return_value = {"total_equity": 10000.0}
    telegram_bot._PEAK_PNL_STATE["BYBIT:SOLUSDT"] = {"peak": 1.2, "opened_epoch": 1.0, "notified_trail_lock": -999.0}
    try:
        evaluate = _crypto_cycle(fake)
        evaluate.assert_not_called()
        # lo stato del trail NON viene cancellato da un errore di lettura
        assert "BYBIT:SOLUSDT" in telegram_bot._PEAK_PNL_STATE
    finally:
        telegram_bot._PEAK_PNL_STATE.pop("BYBIT:SOLUSDT", None)


def test_crypto_cycle_with_valid_data_evaluates_candidates():
    fake = MagicMock()
    fake.session.get_closed_pnl.return_value = {"retCode": 1}
    fake.session.get_tickers.return_value = {"result": {"list": []}}
    fake.get_open_positions.return_value = []
    fake.get_pending_entry_symbols.return_value = {"SOLUSDT"}
    fake.get_wallet_summary.return_value = {"total_equity": 20000.0}
    evaluate = _crypto_cycle(fake)
    assert evaluate.call_count > 0
    evaluated = {c.kwargs["b_sym"] for c in evaluate.call_args_list}
    assert "SOLUSDT" not in evaluated  # limit pendente = simbolo occupato


# ---------------------------------------------------------------- uscite

def _exit_call(**kw):
    base = dict(
        broker="BYBIT", symbol="SOLUSDT", side_norm="LONG", entry_price=100.0, current_price=100.0,
        current_sl=99.0, pnl_pct=0.0, unrealized_usd=0.0, notional_usd=1000.0, atr_pct=1.0,
        macro_bias="NEUTRAL", stage_map={}, update_sl_fn=MagicMock(return_value={"ok": True}),
        close_fn=MagicMock(return_value={"status": "closed"}), bar_minutes=15, adaptive_params=None,
        notification_events=[], peak_state_map={}, now_epoch=1000.0,
    )
    base.update(kw)
    with patch.object(telegram_bot.trade_journal_svc, "record_exit"), patch.object(telegram_bot, "_risk_closed"):
        res = telegram_bot._apply_dynamic_ratchet_and_exits(**base)
    return res, base


def test_trail_stop_already_through_price_closes_at_market():
    # picco +1.5% -> stop desiderato +1.05%; il prezzo e' gia' a +0.6%: lo stop sarebbe sopra il prezzo.
    peak = {"BYBIT:SOLUSDT": {"peak": 1.5, "opened_epoch": 1000.0, "notified_trail_lock": -999.0}}
    res, base = _exit_call(current_price=100.6, pnl_pct=0.6, current_sl=100.3, peak_state_map=peak)
    assert res is True
    base["close_fn"].assert_called_once_with("SOLUSDT")
    base["update_sl_fn"].assert_not_called()
    assert "PEAK_TRAIL_STOP" in base["notification_events"][0]


def test_hard_exit_uses_entry_stop_not_current_atr():
    # SL all'ingresso 1.5%; ATR corrente 0.6% -> livello ATR 0.9%. A -1.0% NON si deve chiudere.
    peak = {"BYBIT:SOLUSDT": {"peak": 0.0, "opened_epoch": 1000.0, "notified_trail_lock": -999.0,
                              "entry_sl_pct": 1.5, "entry_tp_pct": 4.5}}
    res, base = _exit_call(current_price=99.0, pnl_pct=-1.0, atr_pct=0.6, peak_state_map=peak)
    base["close_fn"].assert_not_called()
    res, base = _exit_call(current_price=98.4, pnl_pct=-1.6, atr_pct=0.6, peak_state_map=peak)
    base["close_fn"].assert_called_once()


def test_early_breakeven_covers_round_trip_fees():
    res, base = _exit_call(current_price=100.6, pnl_pct=0.6, current_sl=99.0)
    new_sl = base["update_sl_fn"].call_args[0][1]
    assert new_sl == pytest.approx(100.30)  # +0.30% > fee round-trip taker (~0.11%) + slippage


# ---------------------------------------------------------------- risk gate

@pytest.fixture
def rstate(tmp_path):
    return risk_limits.RiskState(str(tmp_path / "risk.json"))


def test_risk_gate_fail_closed(monkeypatch):
    monkeypatch.setattr(telegram_bot.risk_limits, "check_entry", MagicMock(side_effect=RuntimeError("boom")))
    assert telegram_bot._risk_gate("BYBIT", "SOLUSDT", 10000, [], 100, 99, 103, 1000, [], is_notional=True) is False


def test_open_risk_ignores_stop_locked_in_profit():
    cfg = risk_limits.RiskConfig()
    long_locked = [{"entry_price": 100, "size": 10, "stop_loss": 101, "side": "Buy"}]
    short_locked = [{"entry_price": 100, "size": 10, "stop_loss": 99, "side": "SHORT"}]
    long_risk = [{"entry_price": 100, "size": 10, "stop_loss": 98, "side": "LONG"}]
    assert risk_limits.open_risk_usd(cfg, long_locked) == 0.0
    assert risk_limits.open_risk_usd(cfg, short_locked) == 0.0
    assert risk_limits.open_risk_usd(cfg, long_risk) == pytest.approx(20.0)


def test_stop_on_wrong_side_rejected(rstate):
    cfg = risk_limits.RiskConfig(state_path="")
    ok, why = risk_limits.check_entry(cfg, rstate, "BYBIT", 10000, [], 100, 101, 103, 1000, is_notional=True)
    assert not ok and why.startswith("STOP_SIDE")


def test_reward_risk_is_net_of_fees(rstate):
    cfg = risk_limits.RiskConfig(state_path="")
    # vecchio ordine manuale: TP 0.8% / SL 0.6% -> 1.33R lordo, 0.94R netto di 0.12% di costi
    ok, why = risk_limits.check_entry(cfg, rstate, "BYBIT", 100000, [], 100, 99.4, 100.8, 1000,
                                      is_notional=True, fee_rt_pct=0.12)
    assert not ok and why.startswith("REWARD_RISK")
    ok, _ = risk_limits.check_entry(cfg, rstate, "BYBIT", 100000, [], 100, 98.8, 103.0, 1000,
                                    is_notional=True, fee_rt_pct=0.12)
    assert ok


# ---------------------------------------------------------------- quantita', Alpaca

def test_qty_floor_never_rounds_up():
    assert floor_to_step(0.0105, 0.001) == "0.010"
    assert floor_to_step(12.99, 0.1) == "12.9"
    assert floor_to_step(123.7, 1) == "123"


def test_alpaca_bracket_is_gtc_and_idempotent():
    svc = AlpacaExecutionService.__new__(AlpacaExecutionService)
    svc._api_request = MagicMock(return_value={"id": "x"})
    svc.place_bracket_order("NVDA", 3, "buy", 110.0, 95.0, client_order_id="msNVDAL123")
    payload = svc._api_request.call_args.kwargs["payload"]
    assert payload["time_in_force"] == "gtc"
    assert payload["client_order_id"] == "msNVDAL123"


def test_alpaca_partial_exit_fills_are_one_round_trip():
    slices = [
        {"symbol": "NVDA", "side": "LONG", "qty": 2, "entry_price": 100, "exit_price": 101, "pnl": 2.0,
         "raw_time": "2026-12-01T15:00:00Z", "date": "", "time": "", "exit_order_id": "o1"},
        {"symbol": "NVDA", "side": "LONG", "qty": 3, "entry_price": 100, "exit_price": 102, "pnl": 6.0,
         "raw_time": "2026-12-01T15:00:02Z", "date": "", "time": "", "exit_order_id": "o1"},
    ]
    out = aggregate_closed_slices(slices)
    assert len(out) == 1
    assert out[0]["qty"] == 5 and out[0]["pnl"] == pytest.approx(8.0)
    assert out[0]["exit_price"] == pytest.approx(101.6)


def test_alpaca_stop_and_pending_helpers():
    orders = [
        {"symbol": "NVDA", "type": "stop", "stop_price": "95.5", "status": "held"},
        {"symbol": "AMD", "type": "limit", "status": "new"},
        {"symbol": "NVDA", "type": "limit", "status": "new"},  # gamba TP di una posizione aperta
    ]
    assert AlpacaExecutionService.stop_prices_by_symbol(orders) == {"NVDA": 95.5}
    assert AlpacaExecutionService.pending_entry_symbols(orders, {"NVDA"}) == {"AMD"}


def test_flat_market_rsi_is_neutral():
    import pandas as pd
    from services.indicators_safe import wilder_rsi
    assert float(wilder_rsi(pd.Series([10.0] * 30)).iloc[-1]) == pytest.approx(50.0)


# ---------------------------------------------------------------- Sentinel: news e PTR davvero letti

def _bare_sentinel(reports, news_titles):
    from services.proactive_sentinel import ProactiveSentinelService
    svc = ProactiveSentinelService.__new__(ProactiveSentinelService)
    svc.day_trader_svc = MagicMock()
    svc.day_trader_svc.get_congress_trades.return_value = reports
    return svc, [{"title": t} for t in news_titles]


def test_sentinel_reads_ptr_transactions_field():
    reports = [{"transactions": [{"ticker": "NVDA", "type": "Purchase"}, {"ticker": "NVDAX", "type": "Sale"}]}]
    svc, news = _bare_sentinel(reports, [])
    with patch("services.proactive_sentinel.NewsSentimentService.fetch_google_realtime_news", return_value=news):
        res = svc.get_asset_fundamental_sentiment("NVDA")
    assert res["has_political_interest"] is True
    assert res["score"] == pytest.approx(0.45)
    assert res["sentiment"] == "BULLISH"


def test_sentinel_negative_crypto_news_is_bearish_and_cached():
    svc, news = _bare_sentinel([], ["Solana price falls 8% after outage"])
    with patch("services.proactive_sentinel.NewsSentimentService.fetch_google_realtime_news", return_value=news) as f:
        r1 = svc.get_asset_fundamental_sentiment("SOLUSDT")
        r2 = svc.get_asset_fundamental_sentiment("SOLUSDT")
    assert r1["sentiment"] == "BEARISH" and r2["sentiment"] == "BEARISH"
    assert f.call_count == 1  # cache: niente chiamata di rete per ogni candidato
    assert "Solana" in f.call_args.kwargs["query"]


def test_sentinel_headline_word_boundaries():
    from services.proactive_sentinel import news_headline_score
    assert news_headline_score("Missouri lawmakers meet") == 0.0
    assert news_headline_score("Ethereum dropped overnight") < 0
    assert news_headline_score("Bitcoin bullish breakout") > 0
