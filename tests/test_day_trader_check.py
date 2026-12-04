"""Test della prova sulla skill day-trader: esecuzione realistica, nessun look-ahead, esempio README riprodotto."""
import datetime
import os
import sys

import numpy as np
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from quant.research import day_trader_check as dt  # noqa: E402


def bars(n=78, px=100.0):
    return [{"o": px, "h": px, "l": px, "c": px} for _ in range(n)]


def test_stop_wins_when_both_in_same_bar():
    b = bars()
    b[10] = {"o": 100, "h": 103, "l": 98, "c": 100}
    r = dt.simulate_long(b, 10, 99.0, 102.0, 0.0)
    assert r["outcome"] == "stop" and r["R"] == pytest.approx(-1.0)


def test_target_hit_gives_plus_R():
    b = bars()
    b[12] = {"o": 100, "h": 102.5, "l": 99.5, "c": 102}
    r = dt.simulate_long(b, 10, 99.0, 102.0, 0.0)
    assert r["outcome"] == "target" and r["R"] == pytest.approx(2.0)


def test_gap_through_stop_exits_at_open_and_open_below_stop_skipped():
    b = bars()
    b[11] = {"o": 97, "h": 97, "l": 96, "c": 96}
    r = dt.simulate_long(b, 10, 99.0, 102.0, 0.0)
    assert r["exit"] == 97 and r["R"] < -1
    b2 = bars(px=98)
    assert dt.simulate_long(b2, 10, 99.0, 102.0, 0.0) is None


def test_flat_at_last_slot_close_and_costs_reduce_return():
    b = bars()
    b[76] = {"o": 100, "h": 100.5, "l": 99.5, "c": 100.5}
    free = dt.simulate_long(b, 10, 99.0, 103.0, 0.0)
    paid = dt.simulate_long(b, 10, 99.0, 103.0, 0.0003)
    assert free["outcome"] == "close" and free["exit"] == 100.5
    assert paid["ret"] < free["ret"] - 0.0005


def test_bars_after_last_slot_are_ignored():
    b = bars()
    b[77] = {"o": 100, "h": 200, "l": 100, "c": 200}
    assert dt.simulate_long(b, 10, 99.0, 102.0, 0.0)["outcome"] == "close"


def test_bootstrap_by_day_positive_and_negative():
    d = [f"2026-01-{i:02d}" for i in range(1, 21)]
    assert dt.bootstrap_by_day(d, [1.0] * 20)["p_mean_gt_0"] == 1.0
    assert dt.bootstrap_by_day(d, [-1.0] * 20)["p_mean_gt_0"] == 0.0


def test_null_baseline_is_deterministic_for_seed():
    b = bars()
    a = dt.null_mean_r(b, 0.01, 1, 0.0, np.random.default_rng(1))
    c = dt.null_mean_r(b, 0.01, 1, 0.0, np.random.default_rng(1))
    assert a == c


def test_readme_example_reproduced():
    out = dt.readme_check()
    assert out["all_match"], out["match"]
