"""Test del lettore di direzione: etichette corrette, nessun look-ahead, finestre walk-forward, regola di decisione."""
import os
import sys

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from quant.research.direction_reader import (  # noqa: E402
    EMBARGO_D, TEST_D, TRAIN_D, apply_symbol_cap, asof_index, choose_side, cycle_features, label_trade,
    walk_forward_windows,
)
from quant.research.live_replica import SLIP, STOP_SLIP, TAKER  # noqa: E402


def _a(*x):
    return np.array(x, dtype=float)


def _net(sgn, entry_o, exit_px):
    return (sgn * (exit_px / (entry_o * (1 + sgn * SLIP)) - 1.0) - 2 * TAKER) * 100.0


def test_long_take_profit():
    o, h, l, c = _a(100, 100, 100), _a(100.5, 103.5, 100), _a(99.9, 100, 100), _a(100, 103, 100)
    net, hold = label_trade(1, 100.0, 1.0, 3.0, o, h, l, c)
    assert hold == 2
    assert net == pytest.approx(_net(1, 100.0, 103.0 * (1 - SLIP)))


def test_stop_wins_when_sl_and_tp_in_same_minute():
    o, h, l, c = _a(100, 100), _a(100.2, 104.0), _a(99.9, 98.0), _a(100, 100)
    net, hold = label_trade(1, 100.0, 1.0, 3.0, o, h, l, c)
    assert hold == 2 and net < 0


def test_gap_through_stop_exits_at_open():
    o, h, l, c = _a(100, 97), _a(100.1, 97.5), _a(99.9, 96.5), _a(100, 97)
    net, hold = label_trade(1, 100.0, 1.0, 3.0, o, h, l, c)
    assert net == pytest.approx(_net(1, 100.0, 97.0 * (1 - STOP_SLIP)))


def test_short_mirror_take_profit():
    o, h, l, c = _a(100, 100), _a(100.1, 100.0), _a(99.9, 96.5), _a(100, 97)
    net, hold = label_trade(-1, 100.0, 1.0, 3.0, o, h, l, c)
    assert net == pytest.approx(_net(-1, 100.0, 97.0 * (1 + SLIP)))
    assert net > 0


def test_horizon_exit_when_no_barrier_hit():
    o, h, l, c = _a(100, 100, 100), _a(100.2, 100.3, 100.4), _a(99.8, 99.7, 99.9), _a(100, 100.1, 100.2)
    net, hold = label_trade(1, 100.0, 1.0, 3.0, o, h, l, c)
    assert hold == 3
    assert net == pytest.approx(_net(1, 100.0, 100.2 * (1 - SLIP)))


def test_asof_index_never_uses_future():
    idx = np.array([10, 20, 30], dtype=np.int64)
    assert asof_index(idx, 25) == 1
    assert asof_index(idx, 5) == -1
    assert asof_index(idx, 30) == 2     # una barra che chiude esattamente al poll e' gia' nota


def test_choose_side_margin():
    assert choose_side(0.20, 0.05) == 1
    assert choose_side(0.05, 0.30) == -1
    assert choose_side(0.05, 0.08) == 0          # sotto il margine +0,10%


def test_symbol_cap_blocks_overlaps_for_six_hours():
    t0 = pd.Timestamp("2024-03-01", tz="UTC")
    df = pd.DataFrame({"ts": [t0, t0 + pd.Timedelta(hours=2), t0 + pd.Timedelta(hours=7), t0 + pd.Timedelta(hours=1)],
                       "symbol": ["A", "A", "A", "B"], "side": [1, 1, -1, 1]})
    kept = apply_symbol_cap(df, "side")
    assert sorted(zip(kept["symbol"], kept["ts"])) == sorted([("A", t0), ("A", t0 + pd.Timedelta(hours=7)),
                                                              ("B", t0 + pd.Timedelta(hours=1))])


def test_symbol_cap_ignores_no_trade_rows():
    t0 = pd.Timestamp("2024-03-01", tz="UTC")
    df = pd.DataFrame({"ts": [t0], "symbol": ["A"], "side": [0]})
    assert apply_symbol_cap(df, "side").empty


def test_walk_forward_windows_have_embargo_and_do_not_overlap():
    t0 = pd.Timestamp("2024-01-01", tz="UTC")
    w = walk_forward_windows(t0, pd.Timestamp("2025-01-01", tz="UTC"))
    assert len(w) >= 3
    prev_end = None
    for tr_a, tr_b, te_a, te_b in w:
        assert tr_b - tr_a == pd.Timedelta(days=TRAIN_D)
        assert te_a - tr_b == pd.Timedelta(days=EMBARGO_D)
        assert te_b - te_a == pd.Timedelta(days=TEST_D)
        if prev_end is not None:
            assert te_a == prev_end
        prev_end = te_b
    # 240 giorni di train + 2 di embargo dopo il primo candidato
    assert w[0][2] == t0 + pd.Timedelta(days=TRAIN_D + EMBARGO_D)


def test_cycle_features_need_history_and_return_finite_values():
    short = cycle_features(np.linspace(100, 101, 30), 101.0, 1.0)
    assert all(np.isnan(v) for v in short.values())
    t = np.arange(400)
    c = 100 + 5 * np.sin(t / 12.0) + 0.01 * t
    f = cycle_features(c, float(c[-1]), 1.0)
    assert set(f) == set(short)
    assert np.isfinite(f["cyc_fld_dist_atr"]) and f["cyc_free"] in (0.0, 1.0)
