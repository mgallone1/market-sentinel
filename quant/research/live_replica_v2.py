"""Replica live v2: dati Bybit, poll ogni 2 minuti, CVD/OBI reali, Time Machine, allocatore, MetaGate.

Estende `quant/research/live_replica.py` (v1). Le funzioni di produzione chiamate sono le stesse; cambia cio' che
v1 approssimava:

- dati: SOLO Bybit. Barre 1m costruite dai trade pubblici Bybit (`quant/data/bybit_public.py`), 15m/1h/4h
  ricampionate da queste; funding stimato con la formula Bybit dal premium perp/spot Bybit al minuto
  (`bybit_public.estimate_funding`: l'API storica Bybit e' geo-bloccata e gli archivi non hanno il funding USDT);
- poll del bot ogni 2 minuti (minuti pari, come il CronTrigger */2): a ogni poll si rivalutano i motori sulle ultime
  barre 15m chiuse con CVD e OBI di quell'istante; le uscite del bot girano a ogni poll, SL/TP dell'exchange dentro
  la barra 1m;
- CVD = buy/sell degli ultimi 50 trade Bybit (come `get_cumulative_volume_delta`);
- OBI = top-15 livelli del libro Bybit ricostruito (come `get_orderbook_imbalance`) dove l'archivio order book e'
  stato scaricato, altrimenti neutro (colonna `obi_src`);
- Time Machine: `evaluate_timemachine_gate` con gli stessi argomenti del live (fee 0.12, 24 barre 15m);
- allocatore bayesiano: osservazioni point-in-time (trade chiusi + shadow dei rifiuti a valle valutati a 6h),
  stessa matematica di `_compute_allocation_from_obs`;
- MetaGate: modello `hgb` addestrato walk-forward (240g train, 60g test, embargo 2g) sui trade della variante
  senza gate, feature OHLCV-only 15m (come il live, che passa solo OHLCV);
- risk gate: anche R:R netto >= 1.5 (fee 0.12% a/r), come `risk_limits.check_entry`.

Non replicabile: news Sentinel (nessun archivio storico; la parte PTR Pelosi non riguarda ticker crypto).

Uso:
    python -m quant.research.live_replica_v2 signals --start 2024-01-01 --end 2026-11-30
    python -m quant.research.live_replica_v2 simulate --variants base,obi_cvd,tm,alloc
    python -m quant.research.live_replica_v2 metagate
    python -m quant.research.live_replica_v2 simulate --variants full
    python -m quant.research.live_replica_v2 report
"""
from __future__ import annotations

import argparse
import json
import math
import os
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from quant.data import bybit_public
from quant.research.live_replica import (
    H1, H4, M15, MAKER, ROME, SLIP, STOP_SLIP, SYMBOLS, TAKER, Pos, _bot_module, _resample, _title,
    bootstrap, btc_bias_by_hour, by_group, summarize,
)
from services.hurst_migliorino_cycles import HurstMigliorinoCycleService
from services.indicators_safe import atr_wilder, wilder_rsi
from services.learning_engine_service import normalize_context_key
from services.strategy_engines_service import (
    ENGINE_INTRADAY_MOMENTUM, ENGINE_LIQUIDITY_SWEEP, ENGINE_TREND_PULLBACK, compute_adx,
    engine_intraday_momentum, engine_liquidity_sweep_mr, engine_trend_pullback_4h1d, evaluate_timemachine_gate,
    regime_router, select_best_signal,
)

M1 = pd.Timedelta(minutes=1)
M2 = pd.Timedelta(minutes=2)
OUT = Path(os.environ.get("LIVE_REPLICA_V2_OUT", "reports/live_replica_v2"))
FEE_RT_PCT = 0.12
SHADOW_H = pd.Timedelta(hours=6)
ALLOC_HL_DAYS = 35.0
OBI_WINDOW = ("2026-06-01", "2026-11-30")  # order book Bybit: un giorno ogni 2 in questa finestra (scelta prima dei risultati)


# ================================================================ dati

def load_symbol_bybit(sym: str, start: str, end: str) -> Tuple[pd.DataFrame, pd.DataFrame, pd.Series]:
    """(m1, d15, obi_1m). m1 con cvd50; d15 con funding_rate (eventi) e taker_buy_volume."""
    m1 = bybit_public.load("trades", sym, start, end)
    if m1.empty:
        raise RuntimeError(f"nessun dato Bybit per {sym}: lancia prima `python -m quant.data.bybit_public trades`")
    d15 = bybit_public.resample_bars(m1, "15min")
    spot = bybit_public.load("spot", sym, start, end)
    if spot.empty:
        raise RuntimeError(f"nessuno spot Bybit per {sym}: lancia prima `python -m quant.data.bybit_public spot`")
    fund = bybit_public.estimate_funding(m1["close"], spot["spot_close"])
    d15["funding_rate"] = fund.reindex(d15.index)
    m1 = m1.copy()
    m1["funding_rate"] = fund.reindex(m1.index)
    obi = bybit_public.load("ob", sym, start, end)
    obi_s = obi["obi15"] if len(obi) else pd.Series(dtype=float)
    return m1, d15, obi_s


# ================================================================ fase A: segnali a ogni poll da 2 minuti

def _poll_offsets(T: pd.Timestamp) -> range:
    """Poll a minuti pari dentro [T, T+15m)."""
    return range(0, 15, 2) if T.minute % 2 == 0 else range(1, 15, 2)


def _cvd_info(buy: float, sell: float) -> Dict[str, Any]:
    total = buy + sell
    ratio = (buy / (sell + 1e-6)) if total > 0 else 1.0
    return {"cvd": round(buy - sell, 4), "buy_vol": round(buy, 4), "sell_vol": round(sell, 4),
            "ratio": round(ratio, 2), "bias": "BULLISH" if ratio > 1.35 else ("BEARISH" if ratio < 0.70 else "NEUTRAL")}


def _obi_info(imb: Optional[float]) -> Dict[str, Any]:
    if imb is None or not np.isfinite(imb):
        return {"imbalance": 0.0, "bias": "BALANCED"}
    return {"imbalance": round(float(imb), 3),
            "bias": "BUY_WALL" if imb > 0.35 else ("SELL_WALL" if imb < -0.35 else "BALANCED")}


def _signals_symbol(args) -> Tuple[pd.DataFrame, pd.DataFrame]:
    sym, start, end, bias_df, eval_start = args
    m1, df15, obi_s = load_symbol_bybit(sym, start, end)
    df15 = df15.copy()
    df15["funding_pct"] = df15["funding_rate"].ffill().fillna(0.0) * 100.0
    h1 = _resample(df15, "1h")
    h4 = _resample(df15, "4h")
    t15_close = df15.index + M15
    h1_close = (h1.index + H1).asi8
    h4_close = (h4.index + H4).asi8
    T15, T1, T4 = _title(df15), _title(h1), _title(h4)
    close, high, low = df15["close"].to_numpy(), df15["high"].to_numpy(), df15["low"].to_numpy()
    vol, tbv, fund = df15["volume"].to_numpy(), df15["taker_buy_volume"].to_numpy(), df15["funding_pct"].to_numpy()
    m1_idx = m1.index.asi8
    cvd_b, cvd_s = m1["cvd50_buy"].to_numpy(), m1["cvd50_sell"].to_numpy()
    obi_idx = obi_s.index.asi8 if len(obi_s) else np.array([], dtype=np.int64)
    obi_v = obi_s.to_numpy() if len(obi_s) else np.array([])

    prior_hi4 = pd.Series(high).shift(1).rolling(4).max().to_numpy()
    prior_lo4 = pd.Series(low).shift(1).rolling(4).min().to_numpy()
    prior_hi12 = pd.Series(high).shift(1).rolling(12).max().to_numpy()
    prior_lo12 = pd.Series(low).shift(1).rolling(12).min().to_numpy()
    mom_cand = (close > prior_hi4) | (close < prior_lo4)
    sweep_cand = ((low < prior_lo12) & (close > prior_lo12)) | ((high > prior_hi12) & (close < prior_hi12))
    rsi1h_full = wilder_rsi(h1["close"], 14).to_numpy()
    bias_idx, bias_vals, bear_vals = bias_df.index.asi8, bias_df["bias"].to_numpy(), bias_df["bear4h"].to_numpy()
    start_ns = pd.Timestamp(eval_start).value
    end_ns = (pd.Timestamp(end, tz="UTC") + pd.Timedelta(days=1)).value

    trend_cache: Dict[int, Optional[dict]] = {}
    rows: List[dict] = []
    shadows: List[dict] = []
    tm_cache: Dict[tuple, Dict[str, Any]] = {}

    def _m1_at(P_ns: int) -> int:
        """indice della barra 1m che termina in P (inizio P-1m), -1 se assente."""
        k = int(np.searchsorted(m1_idx, P_ns - 60_000_000_000, side="left"))
        return k if k < len(m1_idx) and m1_idx[k] == P_ns - 60_000_000_000 else -1

    def _obi_at(P_ns: int) -> Optional[float]:
        if not len(obi_idx):
            return None
        k = int(np.searchsorted(obi_idx, P_ns - 60_000_000_000, side="left"))
        return float(obi_v[k]) if k < len(obi_idx) and obi_idx[k] == P_ns - 60_000_000_000 else None

    for i in range(200, len(df15)):
        T = t15_close[i]
        if T.value < start_ns or T.value >= end_ns:
            continue
        j1 = int(np.searchsorted(h1_close, T.value, side="right"))
        trend_ok = j1 >= 2 and 36.0 <= rsi1h_full[j1 - 1] <= 64.0
        if not (mom_cand[i] or sweep_cand[i] or trend_ok):
            continue
        kb = int(np.searchsorted(bias_idx, T.value, side="right")) - 1
        if kb < 0:
            continue
        macro_bias, bear4h = str(bias_vals[kb]), bool(bear_vals[kb])
        j4 = int(np.searchsorted(h4_close, T.value, side="right"))
        w15 = T15.iloc[i - 178:i + 1]
        w1h = T1.iloc[max(0, j1 - 119):j1]
        w4h = T4.iloc[max(0, j4 - 99):j4]
        if len(w1h) < 20 or len(w4h) < 20:
            continue
        last_c = float(close[i])
        vol_ratio = float(vol[i]) / (float(np.mean(vol[i - 19:i + 1])) + 1e-5)
        atr_v = float(atr_wilder(w15["High"], w15["Low"], w15["Close"], 14).iloc[-1])
        atr_pct = max(0.20, round(atr_v / last_c * 100.0, 4)) if atr_v > 0 else 1.0
        adx_src = w1h if len(w1h) >= 28 else w15
        adx_1h = float(compute_adx(adx_src["High"], adx_src["Low"], adx_src["Close"], 14).iloc[-1] or 20.0)
        c_funding = float(fund[i])
        route = regime_router(macro_bias, adx_1h, atr_pct, funding_rate=c_funding, spread_bps=1.0)
        allowed = set(route["allowed_engines"])
        c1 = T1["Close"].iloc[max(0, j1 - 720):j1]
        cycle = HurstMigliorinoCycleService.calculate_cycle_metrics(pd.DataFrame({"Close": c1})) if len(c1) >= 65 else {}
        chg24 = (last_c / float(close[i - 96]) - 1.0) * 100.0 if i >= 96 else 0.0
        trend_sig = None
        if trend_ok and ENGINE_TREND_PULLBACK in allowed:
            if j1 not in trend_cache:
                trend_cache[j1] = engine_trend_pullback_4h1d(w4h, w1h, macro_bias, cycle_data=cycle, funding_rate=c_funding)
            trend_sig = trend_cache[j1]

        sell_v = float(vol[i] - tbv[i])
        proxy_cvd = {"ratio": round(float(tbv[i]) / (sell_v + 1e-6) if vol[i] > 0 else 1.0, 2)}
        proxy_cvd["bias"] = "BULLISH" if proxy_cvd["ratio"] > 1.35 else ("BEARISH" if proxy_cvd["ratio"] < 0.70 else "NEUTRAL")

        def _evaluate(cvd_info, obi_info, P):
            rome_hour = P.tz_convert(ROME).hour
            cands = [trend_sig] if trend_sig else []
            if sweep_cand[i] and ENGINE_LIQUIDITY_SWEEP in allowed:
                s = engine_liquidity_sweep_mr(w15, cvd_info, obi_info, c_funding, macro_bias)
                if s:
                    cands.append(s)
            if mom_cand[i] and ENGINE_INTRADAY_MOMENTUM in allowed:
                s = engine_intraday_momentum(w15, macro_bias, cycle, cvd_info, obi_info, c_funding, vol_ratio,
                                             is_overnight=(0 <= rome_hour < 7), is_equities=False, adx_min=16.0)
                if s.get("triggered"):
                    cands.append(s)
            blocked_long = []
            if bear4h:
                blocked_long = [c for c in cands if str(c.get("side")).upper() == "LONG"]
                cands = [c for c in cands if str(c.get("side")).upper() != "LONG"]
            return select_best_signal(cands), blocked_long, rome_hour

        proxy_res = None
        for off in _poll_offsets(T):
            P = T + pd.Timedelta(minutes=off)
            km = _m1_at(P.value)
            exact_cvd = _cvd_info(float(cvd_b[km]), float(cvd_s[km])) if km >= 0 else {"ratio": 1.0, "bias": "NEUTRAL"}
            imb = _obi_at(P.value)
            exact_obi = _obi_info(imb)
            if proxy_res is None:
                proxy_res = _evaluate(proxy_cvd, {"bias": "BALANCED", "imbalance": 0.0}, T)
            res_by_mode = {"proxy": proxy_res, "exact": _evaluate(exact_cvd, exact_obi, P)}
            for mode, (best, blocked_long, rome_hour) in res_by_mode.items():
                for c in blocked_long:
                    shadows.append({"ts": P, "symbol": sym, "side": "LONG", "engine": str(c.get("engine")).upper(),
                                    "reason": "BTC_4H_BEAR_NO_LONG", "price": last_c, "sl_pct": float(c.get("sl_pct") or 1.2),
                                    "tp_pct": float(c.get("tp_pct") or 3.6), "macro_bias": macro_bias, "atr_pct": atr_pct,
                                    "rome_hour": rome_hour, "mode": mode})
                if not best:
                    continue
                otype = str(best.get("order_type") or ("Limit" if route.get("prefer_limit") else "Market")).lower()
                lim = best.get("limit_price")
                if otype == "limit" and (lim is None or float(lim) <= 0):
                    lim = last_c * (0.999 if best["side"] == "LONG" else 1.001)
                ref = float(lim) if otype == "limit" else last_c
                sl, tp = float(best["sl_pct"]), float(best["tp_pct"])
                key = (best["side"], round(sl, 6), round(tp, 6))
                if key not in tm_cache:
                    tm = evaluate_timemachine_gate(w15, side=best["side"], sl_pct=sl, tp_pct=tp, n_replays=1200,
                                                   horizon_bars=24, fee_rt_pct=FEE_RT_PCT, interval_minutes=15)
                    tm_cache[key] = {"tm_block": not bool(tm.get("passed", True)), "tm_reason": str(tm.get("reason", ""))}
                tmr = tm_cache[key]
                rows.append({
                    "ts": P, "slot_t": T, "symbol": sym, "mode": mode, "side": best["side"], "engine": best["engine"],
                    "order_type": otype, "limit_price": float(lim) if otype == "limit" else np.nan, "last_c": last_c,
                    "ref_px": ref, "sl_pct": sl, "tp_pct": tp, "score": float(best["score"]), "macro_bias": macro_bias,
                    "atr_pct": atr_pct, "chg24": chg24, "regime": route["regime"], "rome_hour": rome_hour,
                    "tm_block": tmr["tm_block"], "tm_reason": tmr["tm_reason"],
                    "obi_src": "bybit_ob" if (mode == "exact" and imb is not None) else "none",
                })
        tm_cache.clear()
    return pd.DataFrame(rows), pd.DataFrame(shadows)


def build_signals(start: str, end: str, symbols: List[str], workers: int) -> None:
    warm = (pd.Timestamp(start) - pd.Timedelta(days=60)).strftime("%Y-%m-%d")
    _, btc15, _ = load_symbol_bybit("BTCUSDT", warm, end)
    bias_df = btc_bias_by_hour(btc15)
    eval_start = pd.Timestamp(start, tz="UTC")
    OUT.mkdir(parents=True, exist_ok=True)
    parts_dir = OUT / "parts"
    parts_dir.mkdir(parents=True, exist_ok=True)
    # Ogni simbolo viene salvato appena pronto: se il job si interrompe, alla ripartenza
    # riprende dai simboli mancanti invece di ricalcolare tutto.
    todo = [s for s in symbols if not (parts_dir / f"{s}.pkl.gz").exists()]
    print(f"simboli da calcolare: {todo} (già pronti: {len(symbols) - len(todo)})", flush=True)
    with ProcessPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(_signals_symbol, (s, warm, end, bias_df, eval_start)): s for s in todo}
        for fut in as_completed(futs):
            s = futs[fut]
            sig_s, sh_s = fut.result()
            pd.to_pickle({"signals": sig_s, "shadows": sh_s}, parts_dir / f"{s}.pkl.gz", compression="gzip")
            print(f"pronto {s}: {len(sig_s)} segnali, {len(sh_s)} shadow", flush=True)
    parts = [pd.read_pickle(parts_dir / f"{s}.pkl.gz", compression="gzip") for s in symbols]
    sig = pd.concat([p["signals"] for p in parts if len(p["signals"])], ignore_index=True)
    sh = pd.concat([p["shadows"] for p in parts if len(p["shadows"])], ignore_index=True) if any(len(p["shadows"]) for p in parts) else pd.DataFrame()
    sig.to_pickle(OUT / "signals.pkl.gz", compression="gzip")
    sh.to_pickle(OUT / "bear_shadows.pkl.gz", compression="gzip")
    bias_df.to_pickle(OUT / "btc_bias.pkl.gz", compression="gzip")
    print(f"segnali: {len(sig)} (per modo: {sig['mode'].value_counts().to_dict()}), shadow bear: {len(sh)}", flush=True)


# ================================================================ allocatore point-in-time

class AllocState:
    """Somme esponenziali per chiave (6, 4 e 3 parti): stessa matematica di `_compute_allocation_from_obs`.

    Peso di un'osservazione al tempo `now`: 0.5 ** ((now - t_obs) / hl) = 2**(t_obs/hl) * 2**(-now/hl).
    Si accumulano A = sum 2**(t/hl), B = sum 2**(t/hl) r, C = sum 2**(t/hl) r^2 (t in giorni da `t0`).
    """

    def __init__(self, t0: pd.Timestamp, hl_days: float = ALLOC_HL_DAYS):
        self.t0 = t0
        self.hl = hl_days
        self.sums: Dict[str, List[float]] = {}
        self.counts: Dict[str, List[int]] = {}

    def _d(self, t: pd.Timestamp) -> float:
        return (t - self.t0).total_seconds() / 86400.0

    @staticmethod
    def keys(parts: Tuple[str, ...]) -> List[str]:
        b, s, m, v, ses, e = parts
        return [f"{b}|{s}|{m}|{v}|{ses}|{e}", f"{b}|{s}|{m}|{e}", f"{b}|{s}|{m}"]

    def add(self, t: pd.Timestamp, parts: Tuple[str, ...], r: float, source: str) -> None:
        w = 2.0 ** (self._d(t) / self.hl)
        for k in self.keys(parts):
            s = self.sums.setdefault(k, [0.0, 0.0, 0.0])
            s[0] += w
            s[1] += w * r
            s[2] += w * r * r
            c = self.counts.setdefault(k, [0, 0])
            c[0 if source == "REAL" else 1] += 1

    def query(self, now: pd.Timestamp, context_key: str) -> Dict[str, Any]:
        parts = tuple(context_key.split("|"))
        scale_now = 2.0 ** (-self._d(now) / self.hl)
        n_eff = sw_r = sw_r2 = 0.0
        matched_key, level = context_key, 0
        for level, k in enumerate(self.keys(parts)):
            s = self.sums.get(k, [0.0, 0.0, 0.0])
            n_eff, sw_r, sw_r2 = s[0] * scale_now, s[1] * scale_now, s[2] * scale_now
            matched_key = k
            if n_eff >= 8.0:
                break
        return allocation_from_sums(context_key, matched_key, level, n_eff, sw_r, sw_r2)


def allocation_from_sums(context_key: str, matched_key: str, level: int, n_eff: float, sw_r: float,
                         sw_r2: float) -> Dict[str, Any]:
    prior_n, prior_mean, prior_var = 10.0, 0.0, 1.0
    if n_eff > 0:
        raw_mean = sw_r / n_eff
        ss_res = max(0.0, sw_r2 - n_eff * raw_mean * raw_mean)
    else:
        raw_mean, ss_res = 0.0, 0.0
    post_n = prior_n + n_eff
    post_mean = (prior_n * prior_mean + n_eff * raw_mean) / post_n
    coupling_ss = (prior_n * n_eff / post_n) * ((raw_mean - prior_mean) ** 2)
    post_var = (prior_n * prior_var + ss_res + coupling_ss) / max(post_n - 1.0, 1.0)
    post_se = math.sqrt(max(post_var, 1e-6) / post_n)
    lcb = post_mean - 1.28 * post_se
    if n_eff < 8.0:
        scale, mode = 1.0, "LEARNING_PRIOR"
    elif n_eff >= 15.0 and lcb >= 0.10:
        scale, mode = 1.25, "BOOSTED"
    elif n_eff >= 15.0 and lcb <= -0.25 and post_mean <= -0.15:
        scale, mode = 0.0, "SHADOW_BLOCKED"
    elif n_eff >= 10.0 and post_mean < -0.05 and lcb < -0.10:
        scale, mode = 0.5, "CAUTIOUS"
    else:
        scale, mode = 1.0, "STANDARD"
    return {"context_key": context_key, "matched_key": matched_key, "backoff_level": level, "mode": mode,
            "scale": scale, "n_eff": n_eff, "mean_r": post_mean, "lcb_r": lcb}


# ================================================================ fase B: portafoglio

@dataclass
class V2Variant:
    name: str
    mode: str = "exact"       # "proxy" (CVD 15m taker, OBI neutro) | "exact" (CVD-50 e OBI-15 Bybit)
    tm: bool = False
    allocator: bool = False
    metagate: bool = False
    drop_engines: tuple = ()                       # motori esclusi (solo per gli esperimenti sulle uscite)
    exit_kw: dict = field(default_factory=dict)    # override dei parametri del gestore uscite del bot


V2_VARIANTS = {
    "base": V2Variant("base", mode="proxy"),
    "obi_cvd": V2Variant("obi_cvd"),
    "tm": V2Variant("tm", tm=True),
    "alloc": V2Variant("alloc", tm=True, allocator=True),
    "full": V2Variant("full", tm=True, allocator=True, metagate=True),
}

# ---- Esperimenti sulle uscite e sui motori (pre-registrati: 5 prove, nessun'altra).
# Tutte su "proxy" (copre l'intero periodo), senza filtri extra, per isolare l'effetto di uscite e motori.
_NO_MACRO = {"macro_close_thresh": -1e9}                       # il Macro Shield non chiude mai
_WIDE_TRAIL = {"early_be_trigger_pct": 1.0, "trail_arm_pct": 1.5, "trail_gap_pct": 0.9}
EXIT_EXPERIMENTS = {
    "x_nomacro": V2Variant("x_nomacro", mode="proxy", exit_kw=dict(_NO_MACRO)),
    "x_wide": V2Variant("x_wide", mode="proxy", exit_kw=dict(_WIDE_TRAIL)),
    "x_nomacro_wide": V2Variant("x_nomacro_wide", mode="proxy", exit_kw={**_NO_MACRO, **_WIDE_TRAIL}),
    "x_noliq": V2Variant("x_noliq", mode="proxy", drop_engines=("LIQUIDITY_SWEEP_MR",)),
    "x_noliq_nomacro_wide": V2Variant("x_noliq_nomacro_wide", mode="proxy", drop_engines=("LIQUIDITY_SWEEP_MR",),
                                      exit_kw={**_NO_MACRO, **_WIDE_TRAIL}),
}
V2_VARIANTS.update(EXIT_EXPERIMENTS)


def _ctx_parts(side, macro, atr_pct, rome_hour, engine) -> Tuple[str, ...]:
    return tuple(normalize_context_key("BYBIT", side, macro, atr_pct, int(rome_hour), engine).split("|"))


def simulate_v2(signals: pd.DataFrame, bear_shadows: pd.DataFrame, data: Dict[str, Tuple[pd.DataFrame, pd.DataFrame]],
                bias_df: pd.DataFrame, var: V2Variant, start: pd.Timestamp, max_conc: int = 6,
                notional_frac: float = 0.10, min_notional_frac: float = 0.049, max_exposure: float = 0.70,
                daily_loss_pct: float = 2.0, consec_losses: int = 4, cooldown_min: int = 240,
                min_rr: float = 1.5) -> Dict[str, Any]:
    tb = _bot_module()
    equity = 1.0
    open_pos: Dict[str, Pos] = {}
    pending: Dict[str, Dict[str, Any]] = {}
    trades: List[Dict[str, Any]] = []
    rejections: Dict[str, int] = {}
    eq_curve = []
    consec = 0
    pause_until = pd.Timestamp(0, tz="UTC")
    day, day_start_eq, day_realized = None, equity, 0.0
    alloc = AllocState(start)
    shadow_q: List[Tuple[pd.Timestamp, dict]] = []  # (disponibile_da, shadow)
    shadow_last: Dict[tuple, pd.Timestamp] = {}
    sq_i = 0

    sig = signals[signals["mode"] == var.mode].sort_values(["ts", "symbol"])
    if var.drop_engines:
        sig = sig[~sig["engine"].isin(var.drop_engines)]
    sig_by_t: Dict[pd.Timestamp, List[dict]] = {}
    for r in sig.to_dict("records"):
        sig_by_t.setdefault(r["ts"], []).append(r)
    bsh = bear_shadows[bear_shadows["mode"] == var.mode] if len(bear_shadows) else bear_shadows
    bear_by_t: Dict[pd.Timestamp, List[dict]] = {}
    for r in (bsh.to_dict("records") if len(bsh) else []):
        bear_by_t.setdefault(r["ts"], []).append(r)

    arr = {}
    a15 = {}
    for s, (m1, d15) in data.items():
        m1 = m1.loc[start:]
        arr[s] = (m1.index.asi8, m1["open"].to_numpy(), m1["high"].to_numpy(), m1["low"].to_numpy(),
                  m1["close"].to_numpy(), m1["funding_rate"].fillna(0.0).to_numpy())
        a = atr_wilder(d15["high"], d15["low"], d15["close"], 14) / d15["close"] * 100.0
        a.index = d15.index + M15
        a15[s] = (a.index.asi8, a.clip(lower=0.20).to_numpy(), d15.index.asi8, d15["high"].to_numpy(),
                  d15["low"].to_numpy(), d15["close"].to_numpy())
    timeline = pd.to_datetime(np.unique(np.concatenate([v[0] for v in arr.values()])), utc=True)
    bias_idx, bias_vals = bias_df.index.asi8, bias_df["bias"].to_numpy()
    pos_i = {s: 0 for s in arr}

    def _row(sym, t_ns):
        idx = arr[sym][0]
        k = pos_i[sym]
        while k < len(idx) and idx[k] < t_ns:
            k += 1
        pos_i[sym] = k
        return k if k < len(idx) and idx[k] == t_ns else None

    def _shadow(t, s, reason):
        key = (s["symbol"], s["side"], s["engine"], reason)
        last = shadow_last.get(key)
        if last is not None and t - last < pd.Timedelta(minutes=15):
            return
        shadow_last[key] = t
        shadow_q.append((t + SHADOW_H, {**s, "created": t, "reason": reason}))

    def _eval_shadow(sh) -> Optional[float]:
        idx, _, o_ns, hi, lo, cl = a15[sh["symbol"]]
        c_ns, e_ns = sh["created"].value, (sh["created"] + SHADOW_H).value
        k0 = int(np.searchsorted(o_ns, c_ns, side="right"))
        k1 = int(np.searchsorted(o_ns, e_ns, side="left"))
        if k1 <= k0:
            return None
        sp, sl, tp = float(sh["price"]), float(sh["sl_pct"]), float(sh["tp_pct"])
        lg = sh["side"] == "LONG"
        sl_p = sp * (1 - sl / 100) if lg else sp * (1 + sl / 100)
        tp_p = sp * (1 + tp / 100) if lg else sp * (1 - tp / 100)
        g = 0.0
        for k in range(k0, k1):
            if (lo[k] <= sl_p) if lg else (hi[k] >= sl_p):
                g = -abs(sl)
                break
            if (hi[k] >= tp_p) if lg else (lo[k] <= tp_p):
                g = abs(tp)
                break
            g = ((cl[k] - sp) / sp * 100) if lg else ((sp - cl[k]) / sp * 100)
        return (g - FEE_RT_PCT) / max(abs(sl), 0.15)

    def _finish(p: Pos, exit_px: float, t: pd.Timestamp, reason: str, ctx: Tuple[str, ...], meta: dict):
        nonlocal equity, consec, pause_until, day_realized
        sgn = 1 if p.side == "LONG" else -1
        gross = sgn * (exit_px / p.entry_px - 1.0)
        fees = (MAKER if p.maker else TAKER) + TAKER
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
        r = net / (p.sl_pct / 100.0)
        alloc.add(t, ctx, net * 100.0 / max(0.25, p.sl_pct), "REAL")
        trades.append({"symbol": p.symbol, "side": p.side, "engine": p.engine, "entry_t": p.entry_t, "exit_t": t,
                       "entry_px": p.entry_px, "exit_px": exit_px, "gross_ret": gross, "fees": fees,
                       "funding": p.funding_paid, "net_ret": net, "r": r, "reason": reason, "maker_entry": p.maker,
                       "notional_frac": p.notional / max(equity - pnl, 1e-9),
                       "hold_h": (t - p.entry_t).total_seconds() / 3600.0,
                       "sl_pct": p.sl_pct, "tp_pct": p.tp_pct, **meta})

    ctx_of: Dict[str, Tuple[Tuple[str, ...], dict]] = {}

    def _reject(reason):
        rejections[reason] = rejections.get(reason, 0) + 1

    for t in timeline:
        # Punto di equity a mezzanotte: va prima di qualsiasi `continue` del ciclo,
        # altrimenti i giorni in cui il ciclo salta il resto vengono persi.
        if t.hour == 0 and t.minute == 0:
            eq_curve.append((t, equity))
        t_ns = t.value
        if day != t.date():
            day, day_start_eq, day_realized = t.date(), equity, 0.0
        # shadow maturati -> osservazioni dell'allocatore
        while sq_i < len(shadow_q) and shadow_q[sq_i][0] <= t:
            avail, sh = shadow_q[sq_i]
            sq_i += 1
            vr = _eval_shadow(sh)
            if vr is not None:
                alloc.add(avail, _ctx_parts(sh["side"], sh["macro_bias"], sh["atr_pct"], sh["rome_hour"], sh["engine"]), vr, "SHADOW")
        if sq_i > 5000:
            shadow_q, sq_i = shadow_q[sq_i:], 0
        t_close = t + M1
        is_poll = (t_close.minute % 2 == 0)
        # 1) posizioni aperte
        for sym in list(open_pos):
            p = open_pos[sym]
            k = _row(sym, t_ns)
            if k is None:
                continue
            o, h, l, c, f = (arr[sym][j][k] for j in range(1, 6))
            sgn = 1 if p.side == "LONG" else -1
            if f:
                p.funding_paid += sgn * float(f)
            ctx, meta = ctx_of[sym]
            if p.pending_close:
                _finish(p, o * (1 - sgn * SLIP), t, p.pending_close, ctx, meta)
                del open_pos[sym]
                continue
            if (l <= p.sl_px) if sgn > 0 else (h >= p.sl_px):
                gap = (o <= p.sl_px) if sgn > 0 else (o >= p.sl_px)
                px = (o if gap else p.sl_px) * (1 - sgn * STOP_SLIP)
                _finish(p, px, t, "EXCHANGE_SL" if sgn * (p.sl_px - p.entry_px) < 0 else "EXCHANGE_TRAIL_STOP", ctx, meta)
                del open_pos[sym]
                continue
            if (h >= p.tp_px) if sgn > 0 else (l <= p.tp_px):
                gap = (o >= p.tp_px) if sgn > 0 else (o <= p.tp_px)
                _finish(p, (o if gap else p.tp_px) * (1 - sgn * SLIP), t, "EXCHANGE_TP", ctx, meta)
                del open_pos[sym]
                continue
            if not is_poll:
                continue
            pnl_pct = sgn * (c / p.entry_px - 1.0) * 100.0
            kb = int(np.searchsorted(bias_idx, t_close.value, side="right")) - 1
            mbias = str(bias_vals[kb]) if kb >= 0 else "NEUTRAL"
            ai, av = a15[sym][0], a15[sym][1]
            ka = int(np.searchsorted(ai, t_close.value, side="right")) - 1
            atr_now = float(av[ka]) if ka >= 0 else 1.0
            res: Dict[str, Any] = {}

            def _upd(_s, new_sl, _p=p, _c=c, _sgn=sgn):
                if (new_sl >= _c) if _sgn > 0 else (new_sl <= _c):
                    return {"error": "stop oltre il prezzo"}
                _p.sl_px = float(new_sl)
                return {"status": "success"}

            def _close(_s, _res=res):
                _res["close"] = True
                return {"status": "closed"}

            ev: List[str] = []
            exit_args = {"macro_close_thresh": -0.10, "enable_time_stop": True, "early_be_lock_pct": 0.30,
                         "close_if_stop_through": True}
            exit_args.update(var.exit_kw)
            tb._apply_dynamic_ratchet_and_exits(
                broker="BYBIT", symbol=sym, side_norm=p.side, entry_price=p.entry_px, current_price=float(c),
                current_sl=p.sl_px, pnl_pct=pnl_pct, unrealized_usd=pnl_pct * p.notional / 100.0,
                notional_usd=p.notional, atr_pct=atr_now, macro_bias=mbias, stage_map=p.stage,
                update_sl_fn=_upd, close_fn=_close, bar_minutes=15, adaptive_params=None,
                notification_events=ev, peak_state_map=p.peak,
                now_epoch=t_close.timestamp(), **exit_args,
            )
            if res.get("close"):
                txt = (ev[0] if ev else "").upper()
                p.pending_close = ("MACRO_SHIELD" if "MACRO SHIELD" in txt else "TIME_STOP_6H" if "TIME-STOP" in txt
                                   else "PEAK_TRAIL_STOP" if "PEAK_TRAIL_STOP" in txt else "BOT_TP" if "TAKE PROFIT" in txt
                                   else "BOT_SL")

        # 2) limit pendenti
        for sym in list(pending):
            pd_ = pending[sym]
            k = _row(sym, t_ns)
            if k is None:
                continue
            h, l = arr[sym][2][k], arr[sym][3][k]
            sgn = 1 if pd_["side"] == "LONG" else -1
            if t >= pd_["placed"] + pd.Timedelta(hours=2):
                del pending[sym]
                continue
            if ((l <= pd_["limit"]) if sgn > 0 else (h >= pd_["limit"])) and len(open_pos) < max_conc:
                L = pd_["limit"]
                p = Pos(sym, pd_["side"], pd_["engine"], t, L, L, pd_["notional"], L * (1 - sgn * pd_["sl_pct"] / 100),
                        L * (1 + sgn * pd_["tp_pct"] / 100), pd_["sl_pct"], pd_["tp_pct"], maker=True)
                p.peak[f"BYBIT:{sym}"] = {"peak": 0.0, "opened_epoch": t.timestamp(), "notified_trail_lock": -999.0,
                                          "entry_sl_pct": pd_["sl_pct"], "entry_tp_pct": pd_["tp_pct"]}
                open_pos[sym] = p
                ctx_of[sym] = (pd_["ctx"], pd_["meta"])
                del pending[sym]
                if (l <= p.sl_px) if sgn > 0 else (h >= p.sl_px):
                    _finish(p, p.sl_px * (1 - sgn * STOP_SLIP), t, "EXCHANGE_SL", pd_["ctx"], pd_["meta"])
                    del open_pos[sym]

        # 3) poll: shadow BTC 4H bear e nuovi segnali
        if not is_poll:
            continue
        for s in bear_by_t.get(t_close, []):
            _shadow(t_close, {"symbol": s["symbol"], "side": "LONG", "engine": s["engine"], "price": s["price"],
                              "sl_pct": s["sl_pct"], "tp_pct": s["tp_pct"], "macro_bias": s["macro_bias"],
                              "atr_pct": s["atr_pct"], "rome_hour": s["rome_hour"]}, "BTC_4H_BEAR_NO_LONG")
        cands = sig_by_t.get(t_close, [])
        if not cands:
            continue
        bias_now = cands[0]["macro_bias"]
        btc_chg = next((c["chg24"] for c in cands if c["symbol"] == "BTCUSDT"), 0.0)
        cands = sorted(cands, key=lambda c: (c["chg24"] - btc_chg) if bias_now == "BEARISH" else -(c["chg24"] - btc_chg))
        for s in cands:
            sym = s["symbol"]
            if sym in open_pos or sym in pending:
                continue
            if len(open_pos) + len(pending) >= max_conc:
                break
            invested = sum(p.notional for p in open_pos.values()) + sum(p["notional"] for p in pending.values())
            avail = max(0.0, equity * max_exposure - invested)
            if avail < equity * min_notional_frac:
                _reject("BUDGET")
                continue
            base = min(equity * notional_frac, avail)
            ctx = _ctx_parts(s["side"], s["macro_bias"], s["atr_pct"], s["rome_hour"], s["engine"])
            sh_info = {"symbol": sym, "side": s["side"], "engine": s["engine"], "price": s["ref_px"],
                       "sl_pct": s["sl_pct"], "tp_pct": s["tp_pct"], "macro_bias": s["macro_bias"],
                       "atr_pct": s["atr_pct"], "rome_hour": s["rome_hour"]}
            gate_scale = 1.0
            if var.metagate and s["ts"] >= s.get("mg_from", s["ts"]):
                p_ = s.get("mg_p")
                if p_ is None or not np.isfinite(p_) or p_ <= s.get("mg_pstar", 1.0):
                    _reject("META_GATE")
                    _shadow(t_close, sh_info, "META_GATE")
                    continue
            al = {"scale": 1.0, "mode": "OFF"}
            if var.allocator:
                al = alloc.query(t_close, "|".join(ctx))
                scale = float(al["scale"])
                notional = min(avail, base * scale * gate_scale)
                if scale <= 0.0 or notional < equity * min_notional_frac:
                    _reject("SHADOW_ALLOCATOR")
                    _shadow(t_close, sh_info, "SHADOW_ALLOCATOR")
                    continue
            else:
                notional = base
            if var.tm and s["tm_block"]:
                _reject("TIMEMACHINE")
                _shadow(t_close, sh_info, "TIMEMACHINE_NEG_EXPECTANCY")
                continue
            rr_net = (s["tp_pct"] - FEE_RT_PCT) / (s["sl_pct"] + FEE_RT_PCT)
            risk_block = (t_close < pause_until or rr_net < min_rr
                          or min(equity - day_start_eq, day_realized) <= -day_start_eq * daily_loss_pct / 100.0)
            if risk_block:
                _reject("RISK_GATE")
                _shadow(t_close, sh_info, "RISK_GATE")
                continue
            sgn = 1 if s["side"] == "LONG" else -1
            meta = {"alloc_mode": al["mode"], "signal_ts": s["ts"], "slot_t": s["slot_t"], "obi_src": s["obi_src"],
                    "mg_p": s.get("mg_p", np.nan)}
            if s["order_type"] == "limit":
                pending[sym] = {"side": s["side"], "engine": s["engine"], "limit": float(s["limit_price"]),
                                "sl_pct": s["sl_pct"], "tp_pct": s["tp_pct"], "notional": notional, "placed": t_close,
                                "ctx": ctx, "meta": meta}
            else:
                k = _row(sym, t_close.value)
                if k is None:
                    continue
                o = arr[sym][1][k]
                ref = float(s["last_c"])
                p = Pos(sym, s["side"], s["engine"], t_close, o * (1 + sgn * SLIP), ref, notional,
                        ref * (1 - sgn * s["sl_pct"] / 100), ref * (1 + sgn * s["tp_pct"] / 100),
                        s["sl_pct"], s["tp_pct"], maker=False)
                p.peak[f"BYBIT:{sym}"] = {"peak": 0.0, "opened_epoch": t_close.timestamp(), "notified_trail_lock": -999.0,
                                          "entry_sl_pct": s["sl_pct"], "entry_tp_pct": s["tp_pct"]}
                open_pos[sym] = p
                ctx_of[sym] = (ctx, meta)
    for sym, p in list(open_pos.items()):
        _finish(p, float(arr[sym][4][-1]), timeline[-1], "END_OF_DATA", *ctx_of[sym])
    eq_curve.append((timeline[-1], equity))
    return {"trades": pd.DataFrame(trades), "equity": pd.Series(dict(eq_curve)).sort_index(), "rejections": rejections}


# ================================================================ MetaGate walk-forward

MG_KIND = "hgb"
MG_TRAIN_DAYS, MG_TEST_DAYS, MG_EMBARGO_DAYS = 240, 60, 2


def _features_15m(sym: str, d15: pd.DataFrame) -> pd.DataFrame:
    from quant.core import crypto_perp
    from quant.research.dataset import bar_features
    bars = d15[["open", "high", "low", "close", "volume"]]
    F = bar_features(bars, crypto_perp(sym, "bybit"), "15m")
    F.index = d15.index + M15  # disponibili alla chiusura della barra
    return F


def train_metagate(start: str, end: str, base_variant: str = "alloc") -> None:
    """Assegna a ogni segnale 'exact' p (prob. trade vincente) e p* da modelli addestrati SOLO sul passato."""
    from quant.models.meta import MetaModel
    from quant.research.dataset import add_side_columns
    sig = pd.read_pickle(OUT / "signals.pkl.gz", compression="gzip")
    trades = pd.read_csv(OUT / f"trades_{base_variant}.csv.gz", parse_dates=["entry_t", "exit_t", "signal_ts", "slot_t"])
    warm = (pd.Timestamp(start) - pd.Timedelta(days=60)).strftime("%Y-%m-%d")
    feats = {}
    for s in sig["symbol"].unique():
        _, d15, _ = load_symbol_bybit(s, warm, end)
        feats[s] = _features_15m(s, d15)

    def _X(df: pd.DataFrame, tcol: str) -> pd.DataFrame:
        parts = []
        for s, g in df.groupby("symbol"):
            F = feats[s]
            k = np.searchsorted(F.index.asi8, pd.DatetimeIndex(g[tcol]).asi8, side="right") - 1
            rows = F.iloc[np.clip(k, 0, len(F) - 1)].copy()
            rows.index = g.index
            rows.loc[k < 0] = np.nan
            parts.append(rows)
        X = pd.concat(parts).loc[df.index]
        X = add_side_columns(X, np.where(df["side"].to_numpy() == "LONG", 1.0, -1.0))
        eng = df["engine"].astype(str)
        for e in (ENGINE_TREND_PULLBACK, ENGINE_LIQUIDITY_SWEEP, ENGINE_INTRADAY_MOMENTUM):
            X[f"eng_{e}"] = (eng == e).astype(float).to_numpy()
        X["sig_sl_pct"] = df["sl_pct"].to_numpy()
        X["sig_tp_pct"] = df["tp_pct"].to_numpy()
        return X

    trades = trades.sort_values("entry_t").reset_index(drop=True)
    Xtr_all = _X(trades, "slot_t")
    ex = sig[sig["mode"] == "exact"].copy()
    t0 = pd.Timestamp(start, tz="UTC")
    first_test = t0 + pd.Timedelta(days=MG_TRAIN_DAYS)
    ex["mg_from"] = first_test
    ex["mg_p"] = np.nan
    ex["mg_pstar"] = np.nan
    folds = []
    ts = first_test
    end_ts = pd.Timestamp(end, tz="UTC") + pd.Timedelta(days=1)
    while ts < end_ts:
        te = ts + pd.Timedelta(days=MG_TEST_DAYS)
        tr_lo, tr_hi = ts - pd.Timedelta(days=MG_TRAIN_DAYS), ts - pd.Timedelta(days=MG_EMBARGO_DAYS)
        m = (trades["entry_t"] >= tr_lo) & (trades["exit_t"] < tr_hi)
        tr = trades[m]
        y = (tr["net_ret"] > 0).astype(float).to_numpy()
        assert (tr["exit_t"] < ts).all()
        model = MetaModel(MG_KIND).fit(Xtr_all.loc[tr.index], y, pd.Series(tr["exit_t"].to_numpy(), index=pd.DatetimeIndex(tr["entry_t"])))
        wins, losses = tr["net_ret"][tr["net_ret"] > 0], tr["net_ret"][tr["net_ret"] <= 0]
        pstar = float(abs(losses.mean()) / (wins.mean() + abs(losses.mean()))) if len(wins) and len(losses) else 1.0
        sel = (ex["ts"] >= ts) & (ex["ts"] < te)
        if sel.any():
            Xte = _X(ex[sel], "slot_t")
            ex.loc[sel, "mg_p"] = model.predict_proba(Xte)
            ex.loc[sel, "mg_pstar"] = pstar
            assert ex.loc[sel, "ts"].min() >= tr_hi + pd.Timedelta(days=MG_EMBARGO_DAYS) - pd.Timedelta(seconds=1)
        folds.append({"test_start": str(ts), "n_train": int(len(tr)), "pstar": pstar,
                      "base_rate": float(y.mean()) if len(y) else None, "degenerate": bool(getattr(model, "degenerate_", False)),
                      "n_test_signals": int(sel.sum()), "allow_rate": float((ex.loc[sel, "mg_p"] > pstar).mean()) if sel.any() else None})
        ts = te
    sig = pd.concat([sig[sig["mode"] != "exact"], ex], ignore_index=True)
    sig.to_pickle(OUT / "signals.pkl.gz", compression="gzip")
    (OUT / "metagate_folds.json").write_text(json.dumps({"kind": MG_KIND, "first_test": str(first_test),
                                                         "folds": folds}, indent=1))
    print(json.dumps(folds, indent=1))


# ================================================================ runner

def _run_variant(args) -> str:
    vname, start, end, symbols = args
    var = V2_VARIANTS[vname]
    sig = pd.read_pickle(OUT / "signals.pkl.gz", compression="gzip")
    bsh = pd.read_pickle(OUT / "bear_shadows.pkl.gz", compression="gzip")
    bias_df = pd.read_pickle(OUT / "btc_bias.pkl.gz", compression="gzip")
    warm = (pd.Timestamp(start) - pd.Timedelta(days=30)).strftime("%Y-%m-%d")
    data = {}
    for s in symbols:
        m1, d15, _ = load_symbol_bybit(s, warm, end)
        data[s] = (m1, d15)
    sim = simulate_v2(sig, bsh, data, bias_df, var, pd.Timestamp(start, tz="UTC"))
    sim["trades"].to_csv(OUT / f"trades_{vname}.csv.gz", index=False)
    sim["equity"].to_csv(OUT / f"equity_{vname}.csv")
    (OUT / f"rejections_{vname}.json").write_text(json.dumps(sim["rejections"], indent=1))
    return vname


def _metrics(tr: pd.DataFrame, eq: pd.Series) -> Dict[str, Any]:
    if tr.empty:
        return {"summary": {"n_trades": 0}}
    years = max((eq.index[-1] - eq.index[0]).days / 365.25, 1e-9)
    q = pd.to_datetime(tr["exit_t"], utc=True).dt.tz_convert(None).dt.to_period("Q").astype(str)
    return {"summary": summarize(tr, eq), "by_engine": by_group(tr, "engine"), "by_side": by_group(tr, "side"),
            "by_exit_reason": by_group(tr, "reason"), "by_quarter": by_group(tr.assign(q=q), "q"),
            "bootstrap": bootstrap(tr, trades_per_year=len(tr) / years)}


def _window(tr: pd.DataFrame, lo, hi) -> pd.DataFrame:
    et = pd.to_datetime(tr["entry_t"], utc=True)
    return tr[(et >= pd.Timestamp(lo, tz="UTC")) & (et < pd.Timestamp(hi, tz="UTC") + pd.Timedelta(days=1))]


def _obi_days(tr: pd.DataFrame) -> pd.DataFrame:
    """Trade aperti in un giorno (per quel simbolo) con order book Bybit ricostruito."""
    days = {s: set(bybit_public.available_days("ob", s)) for s in tr["symbol"].unique()}
    d = pd.to_datetime(tr["entry_t"], utc=True).dt.strftime("%Y-%m-%d")
    keep = [dd in days.get(sym, ()) for sym, dd in zip(tr["symbol"], d)]
    return tr[np.asarray(keep, bool)]


def _window_stats(tr: pd.DataFrame) -> Dict[str, Any]:
    if tr.empty:
        return {"n": 0}
    r = tr["net_ret"]
    out = {"n": int(len(tr)), "exp_net_pct": float(r.mean() * 100), "exp_gross_pct": float(tr["gross_ret"].mean() * 100),
           "win_rate": float((r > 0).mean()),
           "pf": float(r[r > 0].sum() / abs(r[r <= 0].sum())) if (r <= 0).any() and r[r <= 0].sum() != 0 else float("nan"),
           "sum_ret_x_notional": float((r * tr["notional_frac"]).sum())}
    out.update({k: v for k, v in bootstrap(tr, n_boot=2000).items()})
    return out


def report(start: str, end: str) -> None:
    res: Dict[str, Any] = {"period": [start, end], "obi_window": list(OBI_WINDOW), "variants": {}}
    folds = json.loads((OUT / "metagate_folds.json").read_text()) if (OUT / "metagate_folds.json").exists() else None
    mg_from = folds["first_test"] if folds else None
    if folds:
        res["metagate"] = folds
    for vname in V2_VARIANTS:
        p = OUT / f"trades_{vname}.csv.gz"
        if not p.exists():
            continue
        tr = pd.read_csv(p, parse_dates=["entry_t", "exit_t"])
        eq = pd.read_csv(OUT / f"equity_{vname}.csv", index_col=0, parse_dates=True).iloc[:, 0]
        m = _metrics(tr, eq)
        m["rejections"] = json.loads((OUT / f"rejections_{vname}.json").read_text())
        m["window_obi"] = _window_stats(_obi_days(tr))
        if mg_from:
            m["window_metagate"] = _window_stats(_window(tr, pd.Timestamp(mg_from).strftime("%Y-%m-%d"), end))
        res["variants"][vname] = m
        s = m["summary"]
        print(f"{vname:8s} n={s.get('n_trades')} exp_net={s.get('expectancy_net_pct', 0):.3f}% "
              f"pf={s.get('profit_factor', 0):.2f} tot={s.get('total_return', 0):.2%} "
              f"p>0={m.get('bootstrap', {}).get('p_expectancy_gt_0')}", flush=True)
    btc = bybit_public.load("trades", "BTCUSDT", start, end)["close"]
    res["btc_buy_hold"] = float(btc.iloc[-1] / btc.iloc[0] - 1.0)
    (OUT / "results.json").write_text(json.dumps(res, indent=1, default=str))


SPLIT = pd.Timestamp("2025-07-01", tz="UTC")   # selezione: prima; verifica: da qui in poi (fissato in anticipo)


def _window_row(name: str, tr: pd.DataFrame) -> Dict[str, Any]:
    if tr.empty:
        return {"variante": name, "n": 0}
    r = tr["net_ret"]
    wins, loss = r[r > 0].sum(), -r[r <= 0].sum()
    b = bootstrap(tr)
    return {"variante": name, "n": len(tr), "exp_net_pct": round(float(r.mean()) * 100, 3),
            "exp_R": round(float(tr["r"].mean()), 3), "win_pct": round(float((r > 0).mean()) * 100, 1),
            "profit_factor": round(float(wins / loss), 3) if loss > 0 else None,
            "p_exp_gt_0": b.get("p_expectancy_gt_0")}


def exit_experiments(stage: str, names: List[str]) -> None:
    """stage=train: solo il periodo di selezione (prima di SPLIT). stage=holdout: solo la verifica (da SPLIT)."""
    rows = []
    for name in names:
        tr = pd.read_csv(OUT / f"trades_{name}.csv.gz", parse_dates=["entry_t", "exit_t"])
        et = pd.to_datetime(tr["entry_t"], utc=True)
        tr = tr[et < SPLIT] if stage == "train" else tr[et >= SPLIT]
        rows.append(_window_row(name, tr))
    print(f"== {stage} ==")
    print(pd.DataFrame(rows).to_string(index=False))


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["signals", "simulate", "metagate", "report", "exits_train", "exits_holdout"])
    ap.add_argument("--start", default="2024-01-01")
    ap.add_argument("--end", default="2026-11-30")
    ap.add_argument("--symbols", default=",".join(SYMBOLS))
    ap.add_argument("--variants", default="base,obi_cvd,tm,alloc")
    ap.add_argument("--workers", type=int, default=max(1, os.cpu_count() or 2))
    a = ap.parse_args(argv)
    syms = a.symbols.split(",")
    if a.cmd == "signals":
        build_signals(a.start, a.end, syms, a.workers)
    elif a.cmd == "simulate":
        vs = a.variants.split(",")
        with ProcessPoolExecutor(max_workers=min(a.workers, len(vs))) as ex:
            for v in ex.map(_run_variant, [(v, a.start, a.end, syms) for v in vs]):
                print("fatto", v, flush=True)
    elif a.cmd == "metagate":
        train_metagate(a.start, a.end)
    elif a.cmd in ("exits_train", "exits_holdout"):
        exit_experiments("train" if a.cmd == "exits_train" else "holdout", a.variants.split(","))
    else:
        report(a.start, a.end)


if __name__ == "__main__":
    main()
