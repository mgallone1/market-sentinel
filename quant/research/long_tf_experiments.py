"""Esperimenti pre-registrati su timeframe lunghi (piano v3). Solo dati Bybit.

Quattro prove, una configurazione ciascuna, fissate PRIMA di vedere i risultati:
  t4h_all     trend 4h su 10 coin: breakout 20 barre, uscita canale 10 barre, stop 2 ATR(14)
  t1d_all     trend 1d su 10 coin: breakout 20 giorni, uscita canale 10 giorni, stop 2 ATR(14)
  mom7d_btceth momentum 7 giorni su BTC+ETH: long se rendimento 7g > 0, short se < 0, nessuno stop;
              dimensione = clip(0.02 / vol giornaliera 20g, 0.25, 1.0) (sizing a volatilita')
  t1d_btceth  trend 1d (come t1d_all) solo BTC+ETH

Regole anti look-ahead: il segnale usa solo barre chiuse; l'ingresso e le uscite per canale/inversione
avvengono all'APERTURA della barra successiva; lo stop e' valutato dentro la barra (gap = apertura).
Costi: taker 0.055% per lato + slippage (2 bps market, 3 bps stop) + funding stimato (formula Bybit).

Selezione: ingressi prima di 2025-07-01. Verifica: da 2025-07-01, aperta SOLO per le prove con
rendimento medio netto > 0 e P(exp>0) >= 0.95 in selezione (il codice lo impone).

Uso:  python -m quant.research.long_tf_experiments run
      python -m quant.research.long_tf_experiments train
      python -m quant.research.long_tf_experiments holdout
"""
from __future__ import annotations

import argparse
import heapq
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from quant.data import bybit_public
from quant.research.live_replica import SYMBOLS, STOP_SLIP, SLIP, TAKER, bootstrap, summarize
from quant.validation.stats import deflated_sharpe_ratio

OUT = Path(os.environ.get("LONG_TF_OUT", "reports/long_tf"))
WARM, END = "2023-10-01", "2026-11-30"
EVAL_START = pd.Timestamp("2024-01-01", tz="UTC")
SPLIT = pd.Timestamp("2025-07-01", tz="UTC")
NOTIONAL, MAX_CONC = 0.10, 6
N_TRIALS_CUMULATIVE = 9 + 4        # 5 prove su uscite/motori + 4 varianti replica gia' fatte + queste 4
ATR_MULT = 2.0
BTC_ETH = ["BTCUSDT", "ETHUSDT"]

TRIALS = {
    "t4h_all": {"kind": "trend", "rule": "4h", "n_in": 20, "n_out": 10, "symbols": SYMBOLS},
    "t1d_all": {"kind": "trend", "rule": "1D", "n_in": 20, "n_out": 10, "symbols": SYMBOLS},
    "mom7d_btceth": {"kind": "momentum", "rule": "1D", "lookback": 7, "symbols": BTC_ETH},
    "t1d_btceth": {"kind": "trend", "rule": "1D", "n_in": 20, "n_out": 10, "symbols": BTC_ETH},
}


# ================================================================ dati e indicatori

def load_bars(sym: str, rule: str) -> Tuple[pd.DataFrame, pd.Series]:
    m1 = bybit_public.load("trades", sym, WARM, END)
    spot = bybit_public.load("spot", sym, WARM, END)
    if m1.empty or spot.empty:
        raise RuntimeError(f"dati Bybit mancanti per {sym}")
    fund = bybit_public.estimate_funding(m1["close"], spot["spot_close"]).dropna()
    bars = bybit_public.resample_bars(m1, rule)
    bars.index = pd.DatetimeIndex(bars.index).as_unit("ns")
    fund.index = pd.DatetimeIndex(fund.index).as_unit("ns")
    return bars, fund


def atr_wilder(df: pd.DataFrame, n: int = 14) -> np.ndarray:
    pc = df["close"].shift(1)
    tr = pd.concat([df["high"] - df["low"], (df["high"] - pc).abs(), (df["low"] - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1.0 / n, adjust=False, min_periods=n).mean().to_numpy()


class Funding:
    """Somma del funding per intervallo (entry, exit]: positivo = paga chi e' long."""

    def __init__(self, fund: pd.Series):
        self.t = fund.index.asi8
        self.cum = np.concatenate([[0.0], np.cumsum(fund.to_numpy())])

    def paid(self, side: int, t0_ns: int, t1_ns: int) -> float:
        a = int(np.searchsorted(self.t, t0_ns, side="right"))
        b = int(np.searchsorted(self.t, t1_ns, side="right"))
        return side * float(self.cum[b] - self.cum[a])


def _record(sym, side, e_i, x_i, entry_px, exit_px, exit_t, idx_ns, idx, fund: Funding, risk_frac, reason, w=1.0):
    gross = side * (exit_px / entry_px - 1.0)
    fees = 2 * TAKER
    f = fund.paid(side, int(idx_ns[e_i]), int(exit_t.value))
    net = gross - fees - f
    return {"symbol": sym, "side": "LONG" if side > 0 else "SHORT", "entry_t": idx[e_i], "exit_t": exit_t,
            "entry_px": entry_px, "exit_px": exit_px, "gross_ret": gross, "fees": fees, "funding": f,
            "net_ret": net, "r": net / max(risk_frac, 1e-9), "reason": reason, "w": w,
            "hold_h": (exit_t - idx[e_i]).total_seconds() / 3600.0}


# ================================================================ strategie

def trend_trades(sym: str, bars: pd.DataFrame, fund: pd.Series, n_in: int, n_out: int,
                 bar_td: pd.Timedelta) -> List[Dict[str, Any]]:
    idx = bars.index
    idx_ns = idx.asi8
    o, h, l, c = (bars[k].to_numpy() for k in ("open", "high", "low", "close"))
    A = atr_wilder(bars)
    hi_in = bars["high"].shift(1).rolling(n_in).max().to_numpy()
    lo_in = bars["low"].shift(1).rolling(n_in).min().to_numpy()
    hi_out = bars["high"].shift(1).rolling(n_out).max().to_numpy()
    lo_out = bars["low"].shift(1).rolling(n_out).min().to_numpy()
    F = Funding(fund)
    trades: List[Dict[str, Any]] = []
    pos, pending, exit_pending = 0, 0, False
    e_i, entry_px, stop, risk_frac = 0, 0.0, 0.0, 0.0
    sig_atr = 0.0
    n = len(bars)
    for j in range(n):
        if pending and pos == 0:
            pos, pending = pending, 0
            e_i = j
            entry_px = o[j] * (1 + pos * SLIP)
            stop = entry_px - pos * ATR_MULT * sig_atr
            risk_frac = ATR_MULT * sig_atr / entry_px
            exit_pending = False
        if pos != 0:
            if exit_pending:
                trades.append(_record(sym, pos, e_i, j, entry_px, o[j] * (1 - pos * SLIP), idx[j], idx_ns, idx, F,
                                      risk_frac, "CHANNEL"))
                pos, exit_pending = 0, False
            else:
                hit = (l[j] <= stop) if pos > 0 else (h[j] >= stop)
                if hit:
                    gap = (o[j] <= stop) if pos > 0 else (o[j] >= stop)
                    px = (o[j] if gap else stop) * (1 - pos * STOP_SLIP)
                    trades.append(_record(sym, pos, e_i, j, entry_px, px, idx[j] + bar_td, idx_ns, idx, F, risk_frac,
                                          "STOP"))
                    pos = 0
                elif (pos > 0 and c[j] < lo_out[j]) or (pos < 0 and c[j] > hi_out[j]):
                    exit_pending = True
        if pos == 0 and not exit_pending and j + 1 < n and idx[j + 1] >= EVAL_START:
            if np.isfinite(hi_in[j]) and np.isfinite(A[j]) and A[j] > 0:
                if c[j] > hi_in[j]:
                    pending, sig_atr = 1, A[j]
                elif c[j] < lo_in[j]:
                    pending, sig_atr = -1, A[j]
    if pos != 0:
        trades.append(_record(sym, pos, e_i, n - 1, entry_px, c[n - 1] * (1 - pos * SLIP), idx[n - 1] + bar_td, idx_ns,
                              idx, F, risk_frac, "END_OF_DATA"))
    return trades


def momentum_trades(sym: str, bars: pd.DataFrame, fund: pd.Series, lookback: int,
                    bar_td: pd.Timedelta) -> List[Dict[str, Any]]:
    idx = bars.index
    idx_ns = idx.asi8
    o, c = bars["open"].to_numpy(), bars["close"].to_numpy()
    A = atr_wilder(bars)
    ret = pd.Series(c).pct_change(lookback).to_numpy()
    vol = pd.Series(np.log(c)).diff().rolling(20).std().to_numpy()
    F = Funding(fund)
    trades: List[Dict[str, Any]] = []
    n = len(bars)
    pos, e_i, entry_px, risk_frac, w = 0, 0, 0.0, 0.0, 1.0
    for j in range(n - 1):
        if not (np.isfinite(ret[j]) and np.isfinite(vol[j]) and np.isfinite(A[j]) and vol[j] > 0):
            continue
        want = 1 if ret[j] > 0 else -1 if ret[j] < 0 else pos
        k = j + 1                                     # esecuzione all'apertura della barra successiva
        if pos != 0 and want != pos:
            trades.append(_record(sym, pos, e_i, k, entry_px, o[k] * (1 - pos * SLIP), idx[k], idx_ns, idx, F,
                                  risk_frac, "FLIP", w))
            pos = 0
        if pos == 0 and want != 0 and idx[k] >= EVAL_START:
            pos, e_i = want, k
            entry_px = o[k] * (1 + pos * SLIP)
            risk_frac = ATR_MULT * A[j] / entry_px
            w = float(np.clip(0.02 / vol[j], 0.25, 1.0))
    if pos != 0:
        trades.append(_record(sym, pos, e_i, n - 1, entry_px, c[n - 1] * (1 - pos * SLIP), idx[n - 1] + bar_td, idx_ns,
                              idx, F, risk_frac, "END_OF_DATA", w))
    return trades


# ================================================================ portafoglio e metriche

def accept_portfolio(trades: pd.DataFrame, max_conc: int = MAX_CONC) -> pd.DataFrame:
    """Accetta i trade in ordine di ingresso se ci sono meno di `max_conc` posizioni aperte."""
    heap: List[pd.Timestamp] = []
    keep = []
    for row in trades.sort_values("entry_t").itertuples():
        while heap and heap[0] <= row.entry_t:
            heapq.heappop(heap)
        if len(heap) < max_conc:
            keep.append(row.Index)
            heapq.heappush(heap, row.exit_t)
    return trades.loc[keep]


def equity_from_trades(tr: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> pd.Series:
    days = pd.date_range(start.normalize(), end.normalize(), freq="D", tz="UTC")
    eq = pd.Series(1.0, index=days)
    t = tr.sort_values("exit_t")
    if t.empty:
        return eq
    mult = 1.0 + NOTIONAL * t["w"].to_numpy() * t["net_ret"].to_numpy()
    cum = pd.Series(np.cumprod(mult), index=pd.DatetimeIndex(t["exit_t"]).tz_convert("UTC").normalize())
    cum = cum.groupby(level=0).last()
    return cum.reindex(days.union(cum.index)).ffill().fillna(1.0).reindex(days)


def buy_hold_btc(start: pd.Timestamp, end: pd.Timestamp) -> float:
    bars, _ = load_bars("BTCUSDT", "1D")
    a = bars["close"][(bars.index >= start)].iloc[0]
    b = bars["close"][(bars.index <= end)].iloc[-1]
    return float(b / a - 1.0)


def window(tr: pd.DataFrame, stage: str) -> Tuple[pd.DataFrame, pd.Timestamp, pd.Timestamp]:
    if stage == "train":
        return tr[tr["entry_t"] < SPLIT], EVAL_START, SPLIT - pd.Timedelta(days=1)
    return tr[tr["entry_t"] >= SPLIT], SPLIT, pd.Timestamp(END, tz="UTC")


def evaluate(name: str, stage: str) -> Dict[str, Any]:
    tr = pd.read_csv(OUT / f"trades_{name}.csv.gz", parse_dates=["entry_t", "exit_t"])
    tr["entry_t"] = pd.to_datetime(tr["entry_t"], utc=True)
    tr["exit_t"] = pd.to_datetime(tr["exit_t"], utc=True)
    w, a, b = window(tr, stage)
    if len(w) < 2:
        return {"trial": name, "n_trades": int(len(w))}
    eq = equity_from_trades(w, a, b)
    s = summarize(w, eq)
    bs = bootstrap(w)
    daily = eq.pct_change().dropna()
    return {"trial": name, "n_trades": s["n_trades"], "exp_net_pct": round(s["expectancy_net_pct"], 3),
            "exp_gross_pct": round(s["expectancy_gross_pct"], 3), "exp_R": round(s["expectancy_r"], 3),
            "win_rate": round(s["win_rate"], 3), "profit_factor": round(s["profit_factor"], 3),
            "total_return": round(s["total_return"], 3), "max_dd": round(s["max_drawdown"], 3),
            "p_exp_gt_0": bs.get("p_expectancy_gt_0"), "avg_hold_h": round(s["avg_hold_h"], 1),
            "_daily": daily.to_numpy()}


# ================================================================ comandi

def run(names: List[str]) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for name in names:
        cfg = TRIALS[name]
        bar_td = pd.Timedelta(cfg["rule"])
        rows: List[Dict[str, Any]] = []
        for sym in cfg["symbols"]:
            bars, fund = load_bars(sym, cfg["rule"])
            if cfg["kind"] == "trend":
                rows += trend_trades(sym, bars, fund, cfg["n_in"], cfg["n_out"], bar_td)
            else:
                rows += momentum_trades(sym, bars, fund, cfg["lookback"], bar_td)
            print(f"{name} {sym}: {len(rows)} trade", flush=True)
        tr = pd.DataFrame(rows)
        tr = accept_portfolio(tr) if len(tr) else tr
        tr.to_csv(OUT / f"trades_{name}.csv.gz", index=False)
        print("fatto", name, len(tr), flush=True)


def _passes(row: Dict[str, Any]) -> bool:
    p = row.get("p_exp_gt_0")
    return bool(row.get("n_trades", 0) >= 20 and row.get("exp_net_pct", -1) > 0 and p is not None and p >= 0.95)


def report(stage: str) -> None:
    names = list(TRIALS)
    if stage == "holdout":
        train = json.loads((OUT / "results_train.json").read_text())
        names = [r["trial"] for r in train["trials"] if r.get("passes")]
        if not names:
            print("Nessuna prova ha superato la selezione: la verifica NON viene aperta.")
            return
    rows = [evaluate(n, stage) for n in names]
    srs = [r["_daily"].mean() / r["_daily"].std(ddof=1) for r in rows if len(r.get("_daily", [])) > 2 and r["_daily"].std(ddof=1) > 0]
    var_sr = float(np.var(srs, ddof=1)) if len(srs) > 1 else 1e-4
    a, b = (EVAL_START, SPLIT - pd.Timedelta(days=1)) if stage == "train" else (SPLIT, pd.Timestamp(END, tz="UTC"))
    bh = buy_hold_btc(a, b)
    for r in rows:
        d = r.pop("_daily", None)
        if d is not None and len(d) > 2:
            r["dsr"] = round(deflated_sharpe_ratio(d, N_TRIALS_CUMULATIVE, var_sr), 3)
        if stage == "train":
            r["passes"] = _passes(r)
    print(f"== {stage} ==  (comprare e tenere BTC nello stesso periodo: {bh * 100:+.1f}%)")
    print(pd.DataFrame(rows).to_string(index=False))
    (OUT / f"results_{stage}.json").write_text(json.dumps({"stage": stage, "btc_buy_hold": bh, "trials": rows},
                                                          indent=1, default=str))


def main(argv: Optional[List[str]] = None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["run", "train", "holdout"])
    ap.add_argument("--trials", default=",".join(TRIALS))
    a = ap.parse_args(argv)
    if a.cmd == "run":
        run(a.trials.split(","))
    else:
        report(a.cmd)


if __name__ == "__main__":
    main()
