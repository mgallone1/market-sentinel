"""Test della ricerca notturna: niente look-ahead nei pesi, esecuzione al giorno dopo, cancelli coerenti."""
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from quant.research.overnight import common, h5_crypto_trend as h5  # noqa: E402
from quant.research.overnight import h23_index_timing as h23  # noqa: E402


def _px(n=400, seed=0):
    idx = pd.date_range("2020-01-01", periods=n, freq="D")
    r = np.random.default_rng(seed).normal(0.001, 0.03, (n, 2))
    return pd.DataFrame(100 * np.exp(np.cumsum(r, axis=0)), index=idx, columns=["A", "B"])


def test_h5_weights_do_not_use_future():
    px = _px()
    w_full = h5.weights(px, 50)
    cut = 300
    w_cut = h5.weights(px.iloc[:cut], 50)
    pd.testing.assert_frame_equal(w_full.iloc[:cut], w_cut)


def test_h5_weights_bounded_and_flat_below_sma():
    px = _px()
    w = h5.weights(px, 50)
    assert (w.sum(axis=1) <= 1 + 1e-9).all() and (w >= 0).all().all()
    below = px < px.rolling(50).mean()
    assert (w.where(below, 0.0) == 0).all().all()


def test_run_applies_weight_next_day():
    idx = pd.date_range("2021-01-01", periods=4, freq="D")
    px = pd.DataFrame({"A": [100, 110, 121, 121]}, index=idx)
    w = pd.DataFrame({"A": [1.0, 0.0, 0.0, 0.0]}, index=idx)
    net = h5.run(px, w, 0.0)
    assert net.iloc[1] == np.float64(0.10) or abs(net.iloc[1] - 0.10) < 1e-12
    assert net.iloc[2] == 0.0


def test_faber_weight_is_month_end_and_causal():
    idx = pd.bdate_range("2000-01-03", periods=600)
    px = pd.Series(np.linspace(100, 200, 600), index=idx)
    w = h23.weights_faber(px)
    assert set(np.unique(w)) <= {0.0, 1.0}
    w2 = h23.weights_faber(px.iloc[:400])
    pd.testing.assert_series_equal(w.iloc[:400], w2)


def test_evaluate_gates_on_clear_cases():
    idx = pd.bdate_range("2010-01-01", periods=1500)
    rng = np.random.default_rng(1)
    good = pd.Series(rng.normal(0.0008, 0.005, len(idx)), index=idx)
    zero = pd.Series(0.0, index=idx)
    bench = {"b": pd.Series(rng.normal(0.0001, 0.01, len(idx)), index=idx)}
    subs = [("2010-01-01", "2011-12-31"), ("2012-01-01", "2013-12-31"), ("2014-01-01", "2016-12-31")]
    r = common.evaluate(good, zero, bench, good - 0.0001, subs, 0.0001, n_trials=10)
    assert r["passes_all"]
    r2 = common.evaluate(-good, zero, bench, -good, subs, 0.0001, n_trials=10)
    assert not r2["passes_all"] and not r2["gates"]["1_net_positive"]


def test_lab_trend_weights_match_research_weights():
    from quant.lab.strategies.crypto_trend_daily import trend_weights
    px = _px()
    px.columns = ["BTC-USD", "ETH-USD"]
    for k in (120, 250, 399):
        a = trend_weights(px.iloc[:k + 1])
        b = h5.weights(px.iloc[:k + 1], 50).iloc[-1]
        assert np.allclose(a.values, b.values)


def test_lab_strategy_decides_with_fake_data():
    from quant.lab.strategies.crypto_trend_daily import ALLOC, CryptoTrendDaily
    px = _px()

    class Fake:
        def bars(self, source, symbol, interval, lookback_days, now_utc):
            col = 0 if symbol == "BTC-USD" else 1
            df = pd.DataFrame({"close": px.iloc[:, col]})
            df.index = df.index.tz_localize("UTC")
            return df

    d = CryptoTrendDaily().decide(pd.Timestamp("2021-02-01 00:10", tz="UTC"), Fake())
    assert len(d.targets) == 2
    assert all(0 <= t.weight <= ALLOC + 1e-9 for t in d.targets)
