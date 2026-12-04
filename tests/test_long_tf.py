"""Test degli esperimenti su timeframe lunghi: nessun look-ahead, stop intrabarra, costi e funding."""
import os
import sys

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from quant.research.live_replica import SLIP, STOP_SLIP, TAKER  # noqa: E402
from quant.research.long_tf_experiments import (  # noqa: E402
    accept_portfolio, equity_from_trades, momentum_trades, trend_trades,
)

DAY = pd.Timedelta("1D")


def _bars(n=70, jump_at=40):
    idx = pd.date_range("2024-01-01", periods=n, freq="1D", tz="UTC").as_unit("ns")
    o = np.full(n, 100.0)
    h = np.full(n, 100.5)
    l = np.full(n, 99.5)
    c = np.full(n, 100.0)
    # breakout alla chiusura della barra jump_at; da li' il prezzo resta a 105
    o[jump_at:], c[jump_at:] = 105.0, 105.0
    o[jump_at] = 100.0
    h[jump_at:], l[jump_at:] = 105.5, 104.5
    h[jump_at], l[jump_at] = 105.5, 99.8
    return pd.DataFrame({"open": o, "high": h, "low": l, "close": c, "volume": 1.0}, index=idx)


def _fund(idx, rate=0.0):
    f_idx = pd.date_range(idx[0], idx[-1] + DAY, freq="8h", tz="UTC").as_unit("ns")
    return pd.Series(rate, index=f_idx)


def test_entry_is_next_bar_open_no_lookahead():
    bars = _bars()
    t = trend_trades("X", bars, _fund(bars.index), 20, 10, DAY)
    assert len(t) == 1
    # segnale sulla chiusura della barra 40 -> ingresso all'apertura della 41, mai prima
    assert t[0]["entry_t"] == bars.index[41]
    assert t[0]["entry_px"] == pytest.approx(105.0 * (1 + SLIP))
    assert t[0]["side"] == "LONG"


def test_stop_hit_inside_bar_uses_stop_price_with_slippage():
    bars = _bars()
    # barra 50: il minimo scende molto sotto lo stop ma l'apertura e' sopra
    bars.iloc[50, bars.columns.get_loc("low")] = 80.0
    t = trend_trades("X", bars, _fund(bars.index), 20, 10, DAY)
    assert t[0]["reason"] == "STOP"
    # uscita = stop * (1 - slippage stop), mai il minimo 80
    assert 80.0 < t[0]["exit_px"] < t[0]["entry_px"]
    assert t[0]["exit_t"] == bars.index[50] + DAY


def test_costs_and_funding_applied():
    bars = _bars()
    rate = 0.0001
    t = trend_trades("X", bars, _fund(bars.index, rate), 20, 10, DAY)[0]
    held_settlements = int(round((t["exit_t"] - t["entry_t"]).total_seconds() / (8 * 3600)))
    assert t["fees"] == pytest.approx(2 * TAKER)
    assert t["funding"] == pytest.approx(rate * held_settlements, rel=0.05)
    assert t["net_ret"] == pytest.approx(t["gross_ret"] - t["fees"] - t["funding"])


def test_momentum_flip_executes_next_open_and_sizes_by_vol():
    n = 80
    idx = pd.date_range("2024-01-01", periods=n, freq="1D", tz="UTC").as_unit("ns")
    rng = np.random.default_rng(1)
    c = 100 * np.exp(np.cumsum(np.r_[np.full(40, 0.01), np.full(40, -0.01)] + rng.normal(0, 0.002, n)))
    bars = pd.DataFrame({"open": c, "high": c * 1.001, "low": c * 0.999, "close": c, "volume": 1.0}, index=idx)
    t = momentum_trades("X", bars, _fund(idx), 7, DAY)
    assert {x["side"] for x in t} == {"LONG", "SHORT"}
    first = t[0]
    assert first["entry_t"] > idx[7]                      # nessun ingresso prima di avere 7 giorni di storia
    assert 0.25 <= first["w"] <= 1.0
    assert first["reason"] == "FLIP"


def test_portfolio_caps_concurrency_and_equity_compounds():
    base = pd.Timestamp("2024-02-01", tz="UTC")
    rows = [{"entry_t": base + pd.Timedelta(hours=i), "exit_t": base + pd.Timedelta(days=5), "net_ret": 0.02,
             "w": 1.0, "symbol": f"S{i}"} for i in range(8)]
    kept = accept_portfolio(pd.DataFrame(rows), max_conc=6)
    assert len(kept) == 6
    eq = equity_from_trades(kept, base, base + pd.Timedelta(days=10))
    assert eq.iloc[-1] == pytest.approx((1 + 0.10 * 0.02) ** 6)
