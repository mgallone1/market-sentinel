"""Replica fedele del bot crypto LIVE (Bybit) su dati storici.

A differenza di `quant/strategies/legacy.py` (replica superata) qui si chiamano DIRETTAMENTE le funzioni
di produzione:
- segnali: `regime_router`, `engine_trend_pullback_4h1d`, `engine_liquidity_sweep_mr`,
  `engine_intraday_momentum`, `select_best_signal` (services/strategy_engines_service.py), bias BTC con
  `classify_btc_bias` + `hysteresis_bias` + blocco LONG con `is_btc_4h_structurally_bearish`;
- uscite: `telegram_bot._apply_dynamic_ratchet_and_exits` (macro shield, time-stop 6h, peak trail,
  early break-even, tier ATR, TP/SL del bot), chiamata ad ogni barra 5m come fa il job ogni 2 minuti.

Finestre di dati identiche al live (15m: 179 barre chiuse, 1h: 119, 4h: 99; BTC bias: 199 barre 4h/1h).

Approssimazioni dichiarate (non disponibili nello storico):
- CVD: rapporto taker buy/sell dell'ultima barra 15m (il live usa gli ultimi 50 trade);
- order book imbalance: neutro (0);
- spread: 1 bp; ciclo Hurst: calcolato sulle ultime 720 barre 1h del simbolo (il live usa yfinance 1h 1 mese);
- non modellati: Sentinella news, MetaGate (off di default), allocatore bayesiano (scala 1.0),
  veto Time Machine (blocca solo con E[R] lordo < -0.10 e drift z <= -1), poll ogni 5m invece di 2m.

Uso:
    python -m quant.research.live_replica --start 2024-01-01 --end 2026-11-30 --out reports/live_replica
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from quant.data import binance_vision  # noqa: E402
from services.bybit_execution_service import (  # noqa: E402
    classify_btc_bias, hysteresis_bias, is_btc_4h_structurally_bearish,
)
from services.hurst_migliorino_cycles import HurstMigliorinoCycleService  # noqa: E402
from services.indicators_safe import atr_wilder, wilder_rsi  # noqa: E402
from services.strategy_engines_service import (  # noqa: E402
    ENGINE_INTRADAY_MOMENTUM, ENGINE_LIQUIDITY_SWEEP, ENGINE_TREND_PULLBACK, compute_adx,
    engine_intraday_momentum, engine_liquidity_sweep_mr, engine_trend_pullback_4h1d, regime_router,
    select_best_signal,
)

SYMBOLS = ["SOLUSDT", "BTCUSDT", "ETHUSDT", "LINKUSDT", "AVAXUSDT", "XRPUSDT", "ADAUSDT", "SUIUSDT",
           "NEARUSDT", "DOGEUSDT"]
ROME = ZoneInfo("Europe/Rome")
M15 = pd.Timedelta(minutes=15)
H1 = pd.Timedelta(hours=1)
H4 = pd.Timedelta(hours=4)
M5 = pd.Timedelta(minutes=5)

# Costi Bybit (stessi del preset quant/core.py "bybit_perp")
TAKER = 0.00055
MAKER = 0.00020
SLIP = 0.0002        # 2 bps su ordini market
STOP_SLIP = 0.0003   # 3 bps sugli stop


def _title(df: pd.DataFrame) -> pd.DataFrame:
    return df.rename(columns={"open": "Open", "high": "High", "low": "Low", "close": "Close", "volume": "Volume"})


def _resample(df15: pd.DataFrame, rule: str) -> pd.DataFrame:
    agg = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum",
           "taker_buy_volume": "sum"}
    return df15.resample(rule, label="left", closed="left").agg(agg).dropna(subset=["close"])


def load_symbol(sym: str, start: str, end: str, interval: str) -> pd.DataFrame:
    df = binance_vision.get_bars(sym, interval, start, end)
    return df.sort_index()


# ---------------------------------------------------------------- bias BTC (come _get_btc_macro_bias)

def btc_bias_by_hour(btc15: pd.DataFrame) -> pd.DataFrame:
    """Bias macro BTC con isteresi e flag 4H bearish, valutato ad ogni chiusura oraria.
    Indice = istante dal quale la valutazione e' disponibile (chiusura della 1h)."""
    h1 = _resample(btc15, "1h")
    h4 = _resample(btc15, "4h")
    c1 = h1["close"].to_numpy()
    t1_close = (h1.index + H1)
    c4 = h4["close"].to_numpy()
    t4_close = (h4.index + H4)
    rows = []
    for j in range(len(h1)):
        T = t1_close[j]
        n4 = int(np.searchsorted(t4_close.asi8, T.value, side="right"))
        if n4 < 31 or j < 3:
            continue
        cl4 = list(c4[max(0, n4 - 199):n4])
        cl1 = list(c1[max(0, j + 1 - 199):j + 1])
        bear = is_btc_4h_structurally_bearish(cl4)
        cur = classify_btc_bias(cl4, cl1)
        prev_T = t1_close[j - 1]
        n4p = int(np.searchsorted(t4_close.asi8, prev_T.value, side="right"))
        if n4p < 30:
            continue
        prev = classify_btc_bias(list(c4[max(0, n4 - 199):n4p]), cl1[:-1])
        rows.append((T, hysteresis_bias(cur, prev), bear))
    out = pd.DataFrame(rows, columns=["ts", "bias", "bear4h"]).set_index("ts")
    return out


# ---------------------------------------------------------------- fase A: segnali per simbolo

def _signals_for_symbol(args) -> pd.DataFrame:
    sym, df15, bias_df, eval_start = args
    df15 = df15.copy()
    df15["funding_pct"] = (df15["funding_rate"].ffill().fillna(0.0) * 100.0)
    h1 = _resample(df15, "1h")
    h4 = _resample(df15, "4h")
    t15_close = df15.index + M15
    h1_close = (h1.index + H1).asi8
    h4_close = (h4.index + H4).asi8
    T15 = _title(df15)
    T1 = _title(h1)
    T4 = _title(h4)
    close = df15["close"].to_numpy()
    high = df15["high"].to_numpy()
    low = df15["low"].to_numpy()
    vol = df15["volume"].to_numpy()
    tbv = df15["taker_buy_volume"].to_numpy()
    fund = df15["funding_pct"].to_numpy()

    # prefiltri vettoriali larghi (condizioni NECESSARIE dei motori), il controllo vero e' la funzione live
    s_close = pd.Series(close)
    prior_hi4 = pd.Series(high).shift(1).rolling(4).max().to_numpy()
    prior_lo4 = pd.Series(low).shift(1).rolling(4).min().to_numpy()
    prior_hi12 = pd.Series(high).shift(1).rolling(12).max().to_numpy()
    prior_lo12 = pd.Series(low).shift(1).rolling(12).min().to_numpy()
    mom_cand = (close > prior_hi4) | (close < prior_lo4)
    sweep_cand = ((low < prior_lo12) & (close > prior_lo12)) | ((high > prior_hi12) & (close < prior_hi12))
    on_hour = (t15_close.minute == 0)
    rsi1h_full = wilder_rsi(h1["close"], 14).to_numpy()

    bias_idx = bias_df.index.asi8
    bias_vals = bias_df["bias"].to_numpy()
    bear_vals = bias_df["bear4h"].to_numpy()
    start_ns = pd.Timestamp(eval_start).value

    out = []
    for i in range(200, len(df15)):
        T = t15_close[i]
        if T.value < start_ns:
            continue
        j1 = int(np.searchsorted(h1_close, T.value, side="right"))   # n barre 1h chiuse
        trend_cand = bool(on_hour[i]) and j1 >= 2 and 36.0 <= rsi1h_full[j1 - 1] <= 64.0
        if not (mom_cand[i] or sweep_cand[i] or trend_cand):
            continue
        kb = int(np.searchsorted(bias_idx, T.value, side="right")) - 1
        if kb < 0:
            continue
        macro_bias = str(bias_vals[kb])
        bear4h = bool(bear_vals[kb])
        j4 = int(np.searchsorted(h4_close, T.value, side="right"))
        w15 = T15.iloc[i - 178:i + 1]
        w1h = T1.iloc[max(0, j1 - 119):j1]
        w4h = T4.iloc[max(0, j4 - 99):j4]
        if len(w1h) < 20 or len(w4h) < 20:
            continue
        last_c = float(close[i])
        avg_vol = float(np.mean(vol[i - 19:i + 1]))
        vol_ratio = float(vol[i]) / (avg_vol + 1e-5)
        atr_v = float(atr_wilder(w15["High"], w15["Low"], w15["Close"], 14).iloc[-1])
        atr_pct = max(0.20, round(atr_v / last_c * 100.0, 4)) if atr_v > 0 else 1.0
        adx_src = w1h if len(w1h) >= 28 else w15
        adx_1h = float(compute_adx(adx_src["High"], adx_src["Low"], adx_src["Close"], 14).iloc[-1] or 20.0)
        c_funding = float(fund[i])
        route = regime_router(macro_bias, adx_1h, atr_pct, funding_rate=c_funding, spread_bps=1.0)
        allowed = set(route["allowed_engines"])
        sell_v = float(vol[i] - tbv[i])
        ratio = float(tbv[i]) / (sell_v + 1e-6) if vol[i] > 0 else 1.0
        cvd_info = {"ratio": round(ratio, 2),
                    "bias": "BULLISH" if ratio > 1.35 else ("BEARISH" if ratio < 0.70 else "NEUTRAL")}
        obi_info = {"bias": "BALANCED", "imbalance": 0.0}
        c1 = T1["Close"].iloc[max(0, j1 - 720):j1]
        cycle = HurstMigliorinoCycleService.calculate_cycle_metrics(pd.DataFrame({"Close": c1})) if len(c1) >= 65 else {}
        rome_hour = T.tz_convert(ROME).hour
        cands = []
        if trend_cand and ENGINE_TREND_PULLBACK in allowed:
            sig = engine_trend_pullback_4h1d(w4h, w1h, macro_bias, cycle_data=cycle, funding_rate=c_funding)
            if sig:
                cands.append(sig)
        if sweep_cand[i] and ENGINE_LIQUIDITY_SWEEP in allowed:
            sig = engine_liquidity_sweep_mr(w15, cvd_info, obi_info, c_funding, macro_bias)
            if sig:
                cands.append(sig)
        if mom_cand[i] and ENGINE_INTRADAY_MOMENTUM in allowed:
            sig = engine_intraday_momentum(w15, macro_bias, cycle, cvd_info, obi_info, c_funding, vol_ratio,
                                           is_overnight=(0 <= rome_hour < 7), is_equities=False, adx_min=16.0)
            if sig.get("triggered"):
                cands.append(sig)
        if bear4h:
            cands = [c for c in cands if str(c.get("side")).upper() != "LONG"]
        best = select_best_signal(cands)
        if not best:
            continue
        prefer_limit = bool(route.get("prefer_limit"))
        otype = str(best.get("order_type") or ("Limit" if prefer_limit else "Market")).lower()
        lim = best.get("limit_price")
        if otype == "limit" and (lim is None or float(lim) <= 0):
            lim = last_c * (0.999 if best["side"] == "LONG" else 1.001)
        chg24 = (last_c / float(close[i - 96]) - 1.0) * 100.0 if i >= 96 else 0.0
        out.append({
            "ts": T, "symbol": sym, "side": best["side"], "engine": best["engine"], "order_type": otype,
            "limit_price": float(lim) if otype == "limit" else np.nan, "last_c": last_c,
            "sl_pct": float(best["sl_pct"]), "tp_pct": float(best["tp_pct"]), "score": float(best["score"]),
            "macro_bias": macro_bias, "atr_pct": atr_pct, "chg24": chg24, "regime": route["regime"],
        })
    return pd.DataFrame(out)


# ---------------------------------------------------------------- fase B: portafoglio + uscite live

@dataclass
class Variant:
    name: str
    early_be_lock_pct: float = 0.30
    use_entry_levels: bool = True
    close_if_stop_through: bool = True


VARIANTS = {
    "fixed": Variant("fixed"),
    "pre_fix": Variant("pre_fix", early_be_lock_pct=0.20, use_entry_levels=False, close_if_stop_through=False),
}


@dataclass
class Pos:
    symbol: str
    side: str
    engine: str
    entry_t: pd.Timestamp
    entry_px: float
    ref_px: float
    notional: float
    sl_px: float
    tp_px: float
    sl_pct: float
    tp_pct: float
    maker: bool
    stage: Dict[str, str] = field(default_factory=dict)
    peak: Dict[str, Dict[str, float]] = field(default_factory=dict)
    pending_close: Optional[str] = None
    funding_paid: float = 0.0


def _bot_module():
    import telegram_bot as tb
    tb.trade_journal_svc.record_exit = lambda **kw: None
    tb._risk_closed = lambda *a, **k: None
    tb._estimate_exit_fees_and_bars = lambda *a, **k: (0.0, None)
    return tb


def simulate_portfolio(signals: pd.DataFrame, bars5: Dict[str, pd.DataFrame], atr15: Dict[str, pd.Series],
                       bias_df: pd.DataFrame, variant: Variant, max_conc: int = 6, notional_frac: float = 0.10,
                       max_exposure: float = 0.70, daily_loss_pct: float = 2.0, consec_losses: int = 4,
                       cooldown_min: int = 240) -> Dict[str, Any]:
    tb = _bot_module()
    equity = 1.0
    open_pos: Dict[str, Pos] = {}
    pending: Dict[str, Dict[str, Any]] = {}
    trades: List[Dict[str, Any]] = []
    eq_curve = []
    consec = 0
    pause_until = pd.Timestamp(0, tz="UTC")
    day = None
    day_start_eq = equity
    day_realized = 0.0

    sig_by_t: Dict[pd.Timestamp, List[dict]] = {}
    for r in signals.sort_values("ts").to_dict("records"):
        sig_by_t.setdefault(r["ts"], []).append(r)

    # timeline 5m comune
    all_idx = sorted(set().union(*[set(b.index) for b in bars5.values()]))
    timeline = pd.DatetimeIndex(all_idx)
    bias_idx = bias_df.index.asi8
    bias_vals = bias_df["bias"].to_numpy()
    sig_times = sorted(sig_by_t)
    sp = 0
    arr = {s: (b.index.asi8, b["open"].to_numpy(), b["high"].to_numpy(), b["low"].to_numpy(),
               b["close"].to_numpy(), b["funding_rate"].fillna(0.0).to_numpy()) for s, b in bars5.items()}
    pos_i = {s: 0 for s in bars5}

    def _row(sym, t):
        idx = arr[sym][0]
        k = pos_i[sym]
        while k < len(idx) and idx[k] < t.value:
            k += 1
        pos_i[sym] = k
        if k < len(idx) and idx[k] == t.value:
            return k
        return None

    def _finish(p: Pos, exit_px: float, t: pd.Timestamp, reason: str, taker_exit: bool = True):
        nonlocal equity, consec, pause_until, day_realized
        sgn = 1 if p.side == "LONG" else -1
        gross = sgn * (exit_px / p.entry_px - 1.0)
        fees = (MAKER if p.maker else TAKER) + (TAKER if taker_exit else MAKER)
        net = gross - fees - p.funding_paid
        pnl = net * p.notional
        equity += pnl
        day_realized += pnl
        if pnl < 0:
            consec += 1
            if consec >= consec_losses:
                pause_until = t + pd.Timedelta(minutes=cooldown_min)
        elif pnl > 0:
            consec = 0
        trades.append({
            "symbol": p.symbol, "side": p.side, "engine": p.engine, "entry_t": p.entry_t, "exit_t": t,
            "entry_px": p.entry_px, "exit_px": exit_px, "gross_ret": gross, "fees": fees,
            "funding": p.funding_paid, "net_ret": net, "r": net / (p.sl_pct / 100.0), "reason": reason,
            "maker_entry": p.maker, "notional_frac": p.notional / max(equity - pnl, 1e-9),
            "hold_h": (t - p.entry_t).total_seconds() / 3600.0,
        })

    for t in timeline:
        # ---- rollover giornaliero (UTC) per il limite di perdita
        if day != t.date():
            day = t.date()
            day_start_eq = equity
            day_realized = 0.0
        # ---- 1) posizioni aperte: ordini market dal poll precedente, poi stop/TP sull'exchange intra-barra
        for sym in list(open_pos):
            p = open_pos[sym]
            k = _row(sym, t)
            if k is None:
                continue
            o, h, l, c, f =arr[sym][1][k], arr[sym][2][k], arr[sym][3][k], arr[sym][4][k], arr[sym][5][k]
            sgn = 1 if p.side == "LONG" else -1
            if f:
                p.funding_paid += sgn * float(f)  # long paga funding positivo
            if p.pending_close:
                px = o * (1 - sgn * SLIP)
                _finish(p, px, t, p.pending_close)
                del open_pos[sym]
                continue
            hit_sl = (l <= p.sl_px) if sgn > 0 else (h >= p.sl_px)
            hit_tp = (h >= p.tp_px) if sgn > 0 else (l <= p.tp_px)
            if hit_sl:
                gap = (o <= p.sl_px) if sgn > 0 else (o >= p.sl_px)
                px = (o if gap else p.sl_px) * (1 - sgn * STOP_SLIP)
                reason = "EXCHANGE_SL" if sgn * (p.sl_px - p.entry_px) < 0 else "EXCHANGE_TRAIL_STOP"
                _finish(p, px, t, reason)
                del open_pos[sym]
                continue
            if hit_tp:
                gap = (o >= p.tp_px) if sgn > 0 else (o <= p.tp_px)
                px = (o if gap else p.tp_px) * (1 - sgn * SLIP)
                _finish(p, px, t, "EXCHANGE_TP")
                del open_pos[sym]
                continue
            # ---- 2) poll del bot alla chiusura della barra (logica di produzione)
            t_close = t + M5
            pnl_pct = sgn * (c / p.entry_px - 1.0) * 100.0
            kb = int(np.searchsorted(bias_idx, t_close.value, side="right")) - 1
            mbias = str(bias_vals[kb]) if kb >= 0 else "NEUTRAL"
            a15 = atr15[sym]
            ka = int(np.searchsorted(a15.index.asi8, t_close.value, side="right")) - 1
            atr_now = float(a15.iloc[ka]) if ka >= 0 else 1.0
            res = {}

            def _upd(_s, new_sl, _p=p):
                through = (new_sl >= c) if sgn > 0 else (new_sl <= c)
                if through:
                    return {"error": "stop oltre il prezzo (rifiutato dall'exchange)"}
                _p.sl_px = float(new_sl)
                return {"status": "success"}

            def _close(_s, _res=res):
                _res["close"] = True
                return {"status": "closed"}

            ev: List[str] = []
            tb._apply_dynamic_ratchet_and_exits(
                broker="BYBIT", symbol=sym, side_norm=p.side, entry_price=p.entry_px, current_price=float(c),
                current_sl=p.sl_px, pnl_pct=pnl_pct, unrealized_usd=pnl_pct * p.notional / 100.0,
                notional_usd=p.notional, atr_pct=atr_now, macro_bias=mbias, stage_map=p.stage,
                update_sl_fn=_upd, close_fn=_close, bar_minutes=15, adaptive_params=None,
                notification_events=ev, macro_close_thresh=-0.10, peak_state_map=p.peak,
                now_epoch=t_close.timestamp(), enable_time_stop=True,
                early_be_lock_pct=variant.early_be_lock_pct, close_if_stop_through=variant.close_if_stop_through,
            )
            if res.get("close"):
                txt = (ev[0] if ev else "").upper()
                if "MACRO SHIELD" in txt:
                    p.pending_close = "MACRO_SHIELD"
                elif "TIME-STOP" in txt:
                    p.pending_close = "TIME_STOP_6H"
                elif "PEAK_TRAIL_STOP" in txt:
                    p.pending_close = "PEAK_TRAIL_STOP"
                elif "TAKE PROFIT" in txt:
                    p.pending_close = "BOT_TP"
                else:
                    p.pending_close = "BOT_SL"

        # ---- 3) limit pendenti: fill (maker) o cancellazione dopo 2h
        for sym in list(pending):
            pd_ = pending[sym]
            k = _row(sym, t)
            if k is None:
                continue
            o, h, l = arr[sym][1][k], arr[sym][2][k], arr[sym][3][k]
            sgn = 1 if pd_["side"] == "LONG" else -1
            if t >= pd_["placed"] + pd.Timedelta(hours=2):
                del pending[sym]
                continue
            touched = (l <= pd_["limit"]) if sgn > 0 else (h >= pd_["limit"])
            if touched and len(open_pos) < max_conc:
                L = pd_["limit"]
                p = Pos(sym, pd_["side"], pd_["engine"], t, L, L, pd_["notional"],
                        L * (1 - sgn * pd_["sl_pct"] / 100), L * (1 + sgn * pd_["tp_pct"] / 100),
                        pd_["sl_pct"], pd_["tp_pct"], maker=True)
                if variant.use_entry_levels:
                    p.peak[f"BYBIT:{sym}"] = {"peak": 0.0, "opened_epoch": t.timestamp(), "notified_trail_lock": -999.0,
                                              "entry_sl_pct": pd_["sl_pct"], "entry_tp_pct": pd_["tp_pct"]}
                open_pos[sym] = p
                del pending[sym]
                # stop nella stessa barra del fill: ordine pessimistico
                if (l <= p.sl_px) if sgn > 0 else (h >= p.sl_px):
                    _finish(p, p.sl_px * (1 - sgn * STOP_SLIP), t, "EXCHANGE_SL")
                    del open_pos[sym]

        # ---- 4) nuovi segnali disponibili alla chiusura di questa barra 5m
        t_close = t + M5
        while sp < len(sig_times) and sig_times[sp] <= t_close:
            ts = sig_times[sp]
            sp += 1
            cands = sig_by_t[ts]
            bias_now = cands[0]["macro_bias"]
            btc_chg = next((c["chg24"] for c in cands if c["symbol"] == "BTCUSDT"), 0.0)
            cands = sorted(cands, key=lambda c: (c["chg24"] - btc_chg) if bias_now == "BEARISH" else -(c["chg24"] - btc_chg))
            for s in cands:
                sym = s["symbol"]
                if sym in open_pos or sym in pending:
                    continue
                if len(open_pos) + len(pending) >= max_conc:
                    break
                if ts < pause_until:
                    continue
                if min(equity - day_start_eq, day_realized) <= -day_start_eq * daily_loss_pct / 100.0:
                    continue
                invested = sum(p.notional for p in open_pos.values()) + sum(p["notional"] for p in pending.values())
                avail = max(0.0, equity * max_exposure - invested)
                notional = min(equity * notional_frac, avail)
                if notional < equity * notional_frac * 0.5:
                    continue
                sgn = 1 if s["side"] == "LONG" else -1
                if s["order_type"] == "limit":
                    pending[sym] = {"side": s["side"], "engine": s["engine"], "limit": float(s["limit_price"]),
                                    "sl_pct": s["sl_pct"], "tp_pct": s["tp_pct"], "notional": notional, "placed": ts}
                else:
                    k = _row(sym, ts)
                    if k is None:
                        continue
                    o = arr[sym][1][k]
                    ref = float(s["last_c"])
                    p = Pos(sym, s["side"], s["engine"], ts, o * (1 + sgn * SLIP), ref, notional,
                            ref * (1 - sgn * s["sl_pct"] / 100), ref * (1 + sgn * s["tp_pct"] / 100),
                            s["sl_pct"], s["tp_pct"], maker=False)
                    if variant.use_entry_levels:
                        p.peak[f"BYBIT:{sym}"] = {"peak": 0.0, "opened_epoch": ts.timestamp(), "notified_trail_lock": -999.0,
                                                  "entry_sl_pct": s["sl_pct"], "entry_tp_pct": s["tp_pct"]}
                    open_pos[sym] = p
        if t.minute == 0 and t.hour == 0:
            eq_curve.append((t, equity))

    for sym, p in list(open_pos.items()):
        k = len(arr[sym][0]) - 1
        _finish(p, float(arr[sym][4][k]), timeline[-1], "END_OF_DATA")
    eq_curve.append((timeline[-1], equity))
    return {"trades": pd.DataFrame(trades), "equity": pd.Series(dict(eq_curve)).sort_index()}


# ---------------------------------------------------------------- metriche

def summarize(trades: pd.DataFrame, equity: pd.Series) -> Dict[str, Any]:
    if trades is None or trades.empty:
        return {"n_trades": 0}
    r = trades["net_ret"]
    wins = r[r > 0]
    losses = r[r <= 0]
    daily = equity.pct_change().dropna()
    years = max((equity.index[-1] - equity.index[0]).days / 365.25, 1e-9)
    dd = (equity / equity.cummax() - 1.0).min()
    gross_sum = trades["gross_ret"].abs().sum()
    out = {
        "n_trades": int(len(trades)),
        "trades_per_month": float(len(trades) / (years * 12)),
        "win_rate": float((r > 0).mean()),
        "avg_win": float(wins.mean()) if len(wins) else 0.0,
        "avg_loss": float(losses.mean()) if len(losses) else 0.0,
        "payoff": float(wins.mean() / abs(losses.mean())) if len(wins) and len(losses) and losses.mean() != 0 else float("nan"),
        "expectancy_net_pct": float(r.mean() * 100),
        "expectancy_gross_pct": float(trades["gross_ret"].mean() * 100),
        "expectancy_r": float(trades["r"].mean()),
        "fees_per_trade_pct": float(trades["fees"].mean() * 100),
        "funding_per_trade_pct": float(trades["funding"].mean() * 100),
        "profit_factor": float(wins.sum() / abs(losses.sum())) if len(losses) and losses.sum() != 0 else float("nan"),
        "total_return": float(equity.iloc[-1] / equity.iloc[0] - 1.0),
        "cagr": float((equity.iloc[-1] / equity.iloc[0]) ** (1 / years) - 1.0),
        "sharpe_daily_ann": float(daily.mean() / daily.std() * math.sqrt(365)) if daily.std() > 0 else 0.0,
        "max_drawdown": float(dd),
        "cost_share_of_gross": float((trades["fees"].sum() + trades["funding"].clip(lower=0).sum()) / gross_sum) if gross_sum else float("nan"),
        "avg_hold_h": float(trades["hold_h"].mean()),
    }
    return out


def by_group(trades: pd.DataFrame, col: str) -> Dict[str, Any]:
    res = {}
    for k, g in trades.groupby(col):
        r = g["net_ret"]
        res[str(k)] = {"n": int(len(g)), "win_rate": float((r > 0).mean()), "exp_net_pct": float(r.mean() * 100),
                       "exp_r": float(g["r"].mean()),
                       "pf": float(r[r > 0].sum() / abs(r[r <= 0].sum())) if (r <= 0).any() and r[r <= 0].sum() != 0 else float("nan")}
    return res


def bootstrap(trades: pd.DataFrame, n_boot: int = 5000, block: int = 10, seed: int = 0,
              trades_per_year: Optional[float] = None, notional_frac: float = 0.10) -> Dict[str, Any]:
    """Bootstrap a blocchi (ordine temporale) dei rendimenti per trade."""
    rng = np.random.default_rng(seed)
    r = trades.sort_values("exit_t")["net_ret"].to_numpy()
    n = len(r)
    if n < 2 * block:
        return {}
    nb = int(math.ceil(n / block))
    means = np.empty(n_boot)
    for b in range(n_boot):
        starts = rng.integers(0, n - block + 1, nb)
        sample = np.concatenate([r[s:s + block] for s in starts])[:n]
        means[b] = sample.mean()
    out = {
        "p_expectancy_gt_0": float((means > 0).mean()),
        "expectancy_ci95_pct": [float(np.percentile(means, 2.5) * 100), float(np.percentile(means, 97.5) * 100)],
    }
    if trades_per_year:
        m = int(round(trades_per_year))
        yr = np.empty(n_boot)
        dds = np.empty(n_boot)
        nb_y = int(math.ceil(m / block))
        for b in range(n_boot):
            starts = rng.integers(0, n - block + 1, nb_y)
            sample = np.concatenate([r[s:s + block] for s in starts])[:m]
            eq = np.cumprod(1.0 + notional_frac * sample)
            yr[b] = eq[-1] - 1.0
            dds[b] = (eq / np.maximum.accumulate(eq) - 1.0).min()
        out.update({
            "p_12m_return_gt_0": float((yr > 0).mean()),
            "median_12m_return": float(np.median(yr)),
            "p5_12m_return": float(np.percentile(yr, 5)),
            "p95_12m_return": float(np.percentile(yr, 95)),
            "median_12m_max_dd": float(np.median(dds)),
            "p5_12m_max_dd": float(np.percentile(dds, 5)),
        })
    return out


# ---------------------------------------------------------------- main

def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2024-01-01")
    ap.add_argument("--end", default="2026-11-30")
    ap.add_argument("--out", default="reports/live_replica")
    ap.add_argument("--symbols", default=",".join(SYMBOLS))
    ap.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2)))
    args = ap.parse_args(argv)
    syms = args.symbols.split(",")
    warm = (pd.Timestamp(args.start) - pd.Timedelta(days=60)).strftime("%Y-%m-%d")
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    d15 = {s: load_symbol(s, warm, args.end, "15m") for s in syms}
    btc = d15.get("BTCUSDT") if "BTCUSDT" in d15 else load_symbol("BTCUSDT", warm, args.end, "15m")
    bias_df = btc_bias_by_hour(btc)
    start_ts = pd.Timestamp(args.start, tz="UTC")

    sig_path = out_dir / "signals.csv.gz"
    if sig_path.exists():
        signals = pd.read_csv(sig_path, parse_dates=["ts"])
    else:
        with ProcessPoolExecutor(max_workers=args.workers) as ex:
            parts = list(ex.map(_signals_for_symbol, [(s, d15[s], bias_df, start_ts) for s in syms]))
        signals = pd.concat([p for p in parts if len(p)], ignore_index=True)
        signals.to_csv(sig_path, index=False)
    print(f"segnali: {len(signals)}", flush=True)

    bars5 = {}
    atr15 = {}
    for s in syms:
        b5 = load_symbol(s, args.start, args.end, "5m")
        bars5[s] = b5
        d = d15[s]
        a = atr_wilder(d["high"], d["low"], d["close"], 14) / d["close"] * 100.0
        a.index = d.index + M15  # disponibile alla chiusura della barra
        atr15[s] = a.clip(lower=0.20)

    results = {"period": [args.start, args.end], "symbols": syms, "n_signals": int(len(signals)),
               "signals_by_engine": signals["engine"].value_counts().to_dict(), "variants": {}}
    for vname, var in VARIANTS.items():
        sim = simulate_portfolio(signals, bars5, atr15, bias_df, var)
        tr, eq = sim["trades"], sim["equity"]
        tr.to_csv(out_dir / f"trades_{vname}.csv.gz", index=False)
        eq.to_csv(out_dir / f"equity_{vname}.csv")
        summ = summarize(tr, eq)
        years = max((eq.index[-1] - eq.index[0]).days / 365.25, 1e-9)
        res = {
            "summary": summ,
            "by_engine": by_group(tr, "engine"),
            "by_side": by_group(tr, "side"),
            "by_exit_reason": by_group(tr, "reason"),
            "by_symbol": by_group(tr, "symbol"),
            "by_quarter": by_group(tr.assign(q=pd.to_datetime(tr["exit_t"]).dt.tz_convert(None).dt.to_period("Q").astype(str)), "q"),
            "bootstrap": bootstrap(tr, trades_per_year=len(tr) / years),
        }
        results["variants"][vname] = res
        print(vname, json.dumps(summ, indent=1), flush=True)

    bh = btc["close"].loc[start_ts:]
    results["btc_buy_hold"] = {"total_return": float(bh.iloc[-1] / bh.iloc[0] - 1.0)}
    (out_dir / "results.json").write_text(json.dumps(results, indent=1, default=str))
    print("scritto", out_dir / "results.json")


if __name__ == "__main__":
    main()
