"""Test della replica v2: dati Bybit (CVD-50, OBI-15) e allocatore point-in-time."""
import json
import os
import random
import sys

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from quant.data.bybit_public import replay_orderbook_minutes, trades_to_minutes  # noqa: E402
from quant.research.live_replica_v2 import AllocState, _cvd_info, _obi_info, _poll_offsets  # noqa: E402
from services.learning_engine_service import _compute_allocation_from_obs  # noqa: E402


def test_trades_to_minutes_cvd_last_50_trades_before_minute_end():
    day = pd.Timestamp("2024-01-15", tz="UTC")
    t0 = day.timestamp()
    # 60 buy nel minuto 0, poi 30 sell nel minuto 1
    ts = np.concatenate([t0 + np.linspace(1, 50, 60), t0 + 60 + np.linspace(1, 50, 30)])
    side = np.concatenate([np.ones(60, bool), np.zeros(30, bool)])
    size = np.ones(90)
    price = np.concatenate([np.full(60, 100.0), np.full(30, 99.0)])
    b = trades_to_minutes(ts, side, size, price, day)
    assert len(b) == 1440
    assert b.iloc[0]["cvd50_buy"] == 50 and b.iloc[0]["cvd50_sell"] == 0
    # fine minuto 1: ultimi 50 trade = 20 buy + 30 sell
    assert b.iloc[1]["cvd50_buy"] == 20 and b.iloc[1]["cvd50_sell"] == 30
    assert b.iloc[0]["taker_buy_volume"] == 60 and b.iloc[1]["volume"] == 30
    assert b.iloc[1]["close"] == 99.0
    # minuti senza trade: prezzo piatto, volume 0
    assert b.iloc[5]["volume"] == 0 and b.iloc[5]["close"] == 99.0


def test_replay_orderbook_minutes_top15_state_at_minute_end():
    base = int(pd.Timestamp("2024-01-15", tz="UTC").value // 1_000_000)
    snap = {"topic": "x", "type": "snapshot", "ts": base + 1000,
            "data": {"b": [[str(100 - i), "1"] for i in range(20)], "a": [[str(101 + i), "1"] for i in range(20)]}}
    delta = {"topic": "x", "type": "delta", "ts": base + 30_000,
             "data": {"b": [["100", "16"]], "a": [["101", "0"]]}}
    nxt = {"topic": "x", "type": "delta", "ts": base + 61_000, "data": {"b": [], "a": []}}
    lines = [json.dumps(m).encode() for m in (snap, delta, nxt)]
    out = replay_orderbook_minutes(lines)
    first = out.iloc[0]
    assert out.index[0] == pd.Timestamp("2024-01-15", tz="UTC")
    # bid top15: 16 + 14*1 = 30 ; ask top15 (101 rimosso): 15
    assert first["bid15"] == pytest.approx(30.0) and first["ask15"] == pytest.approx(15.0)
    assert first["obi15"] == pytest.approx((30 - 15) / 45)


def test_cvd_obi_info_match_live_thresholds():
    assert _cvd_info(140, 100)["bias"] == "BULLISH"
    assert _cvd_info(60, 100)["bias"] == "BEARISH"
    assert _cvd_info(0, 0)["ratio"] == 1.0
    assert _obi_info(0.4)["bias"] == "BUY_WALL" and _obi_info(-0.4)["bias"] == "SELL_WALL"
    assert _obi_info(None)["bias"] == "BALANCED"


def test_poll_offsets_even_minutes():
    assert list(_poll_offsets(pd.Timestamp("2024-01-01 10:00", tz="UTC"))) == [0, 2, 4, 6, 8, 10, 12, 14]
    assert list(_poll_offsets(pd.Timestamp("2024-01-01 10:15", tz="UTC"))) == [1, 3, 5, 7, 9, 11, 13]


def test_alloc_state_matches_production_allocation_math():
    rng = random.Random(3)
    t0 = pd.Timestamp("2024-01-01", tz="UTC")
    st = AllocState(t0)
    obs = []
    keys = ["BYBIT|LONG|BULLISH|VOL_LOW|EUROPE|TREND_PULLBACK_4H", "BYBIT|LONG|BULLISH|VOL_MED|US_PEAK|TREND_PULLBACK_4H",
            "BYBIT|LONG|BULLISH|VOL_LOW|EUROPE|LIQUIDITY_SWEEP_MR", "BYBIT|SHORT|BEARISH|VOL_HIGH|LATE|INTRADAY_MOMENTUM"]
    for i in range(400):
        k = rng.choice(keys)
        t = t0 + pd.Timedelta(hours=6 * i)
        r = rng.gauss(-0.2 if "SHORT" in k else 0.05, 1.0)
        src = "REAL" if i % 3 else "SHADOW"
        st.add(t, tuple(k.split("|")), r, src)
        obs.append((t, tuple(k.split("|")), r, src))
    now = t0 + pd.Timedelta(hours=6 * 400)
    hl = 35.0
    prod_obs = [{"source": s, "parts": p, "r": r, "w": 0.5 ** (((now - t).total_seconds() / 86400.0) / hl)}
                for t, p, r, s in obs]
    for k in keys + ["BYBIT|LONG|BULLISH|VOL_HIGH|OVERNIGHT|INTRADAY_MOMENTUM"]:
        a = st.query(now, k)
        b = _compute_allocation_from_obs(prod_obs, k)
        assert a["mode"] == b["mode"] and a["scale"] == b["scale"]
        assert a["matched_key"] == b["matched_key"]
        assert a["n_eff"] == pytest.approx(b["n_eff"], abs=0.01)
        assert a["mean_r"] == pytest.approx(b["mean_r"], abs=1e-3)
        assert a["lcb_r"] == pytest.approx(b["lcb_r"], abs=1e-3)


def test_bybit_index_is_nanoseconds():
    # asi8 deve essere in ns come i dati Binance: con indice in secondi le searchsorted sbagliano di 1e9
    day = pd.Timestamp("2024-01-15", tz="UTC")
    b = trades_to_minutes(np.array([day.timestamp() + 1.0]), np.array([True]), np.array([1.0]), np.array([10.0]), day)
    assert b.index.asi8[0] == day.value


def test_estimate_funding_bybit_formula():
    from quant.data.bybit_public import estimate_funding
    idx = pd.date_range("2024-01-01", periods=60 * 24, freq="1min", tz="UTC")
    spot = pd.Series(100.0, index=idx)
    # premium costante +0.03%: F = P + clamp(0.01% - P, +-0.05%) = 0.01% (interesse)
    f = estimate_funding(pd.Series(100.03, index=idx), spot)
    assert list(f.index.hour) == [8, 16]
    assert f.iloc[0] == pytest.approx(0.0001)
    # premium +0.20%: clamp a -0.05% -> F = 0.15%
    f2 = estimate_funding(pd.Series(100.2, index=idx), spot)
    assert f2.iloc[0] == pytest.approx(0.0015)
