import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from quant.backtest import carry as carry_mod  # noqa: E402
from quant.research.overnight import h4_funding_real as h4  # noqa: E402
from quant.research.overnight.common import evaluate  # noqa: E402


def test_daily_returns_from_intraday_equity():
    idx = pd.date_range("2025-07-01", periods=72, freq="1h", tz="UTC")
    eq = pd.Series(100.0, index=idx)
    eq.iloc[10:] = 101.0          # +1% nel giorno 1
    eq.iloc[30:] = 99.99          # -1% nel giorno 2
    eq.iloc[50:] = 99.99          # giorno 3 piatto
    r = h4.daily_returns(eq)
    assert list(r.index) == list(pd.date_range("2025-07-01", periods=3, freq="D"))
    assert r.index.tz is None
    np.testing.assert_allclose(r.values, [0.01, 99.99 / 101 - 1, 0.0], atol=1e-12)


def test_cost_multiplier_doubles_and_restores():
    orig = carry_mod.COST_PRESETS
    with h4.cost_multiplier(2.0):
        p = carry_mod.COST_PRESETS[h4.PERP_COST]
        assert p.taker_fee == 2 * orig[h4.PERP_COST].taker_fee
        assert p.slippage_bps == 2 * orig[h4.PERP_COST].slippage_bps
        assert carry_mod.COST_PRESETS[h4.SPOT_COST].taker_fee == 2 * orig[h4.SPOT_COST].taker_fee
    assert carry_mod.COST_PRESETS is orig


def test_gate_wiring_with_synthetic_series():
    idx = pd.date_range("2025-07-01", periods=300, freq="D")
    rng = np.random.default_rng(1)
    net = pd.Series(0.0004 + 0.0005 * rng.standard_normal(300), index=idx)
    btc = pd.Series(0.03 * rng.standard_normal(300), index=idx)
    rf0 = pd.Series(0.0, index=idx)
    res = evaluate(net, rf0, {"BTC_buy_hold": btc}, net - 0.0001, h4.thirds(idx), 2e-4, n_trials=2)
    assert len(h4.thirds(idx)) == 3 and h4.thirds(idx)[0][0] == "2025-07-01"
    assert res["gates"]["1_net_positive"] and res["gates"]["3b_maxdd_le_25"]
    assert res["gates"]["3a_sharpe_ge_benchmark"]
    assert abs(res["excess_ann"] - net.mean() * 252) < 1e-12   # rf zero -> eccesso = rendimento grezzo
    assert set(h4.TRIALS) == {"H4a_funding_carry_real_exit3", "H4b_funding_carry_real_exit0"}
