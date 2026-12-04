"""Strumenti comuni della ricerca notturna: dati Yahoo daily in cache, cancelli di validazione fissati prima dei risultati.

Cancelli (piano approvato, uguali per ogni ipotesi):
  1. netto dei costi > 0 in selezione e in holdout;
  2. holdout: bootstrap a blocchi P(media rendimento in eccesso > 0) >= 95% e DSR >= 0.95 con N_TRIALS prove;
  3. Sharpe in eccesso >= quello del benchmark semplice (buy & hold) e drawdown massimo <= 25%;
  4. positivo in almeno 2/3 dei sotto-periodi dell'holdout e ancora positivo con costi doppi.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

from quant.validation import deflated_sharpe_ratio

ROOT = Path(__file__).resolve().parents[3]
CACHE = ROOT / "data" / "cache" / "yahoo_1d"
OUT = ROOT / "reports" / "overnight"
N_TRIALS = 118          # ~110 prove gia' nel repo + 8 di questa notte
P_MIN, DSR_MIN, MAXDD = 0.95, 0.95, -0.25


def yahoo_close(sym: str, start: str = "1950-01-01") -> pd.Series:
    """Chiusura giornaliera aggiustata (dividendi inclusi) da Yahoo, in cache su disco."""
    CACHE.mkdir(parents=True, exist_ok=True)
    f = CACHE / f"{sym.replace('^', '_').replace('=', '_')}.pkl"
    if f.exists():
        return pd.read_pickle(f)
    import yfinance as yf
    for k in range(4):
        d = yf.download(sym, start=start, progress=False, auto_adjust=True)
        if len(d):
            break
        time.sleep(2 * (k + 1))
    c = d["Close"]
    if isinstance(c, pd.DataFrame):
        c = c.iloc[:, 0]
    c = c.dropna()
    c.index = pd.DatetimeIndex(c.index).tz_localize(None).normalize()
    c = c[~c.index.duplicated()].rename(sym)
    if len(c) < 100:
        raise RuntimeError(f"pochi dati per {sym}")
    c.to_pickle(f)
    return c


def rf_daily(index: pd.DatetimeIndex) -> pd.Series:
    """Tasso privo di rischio giornaliero dal T-bill 13 settimane (^IRX, in %)."""
    irx = yahoo_close("^IRX")
    return (irx.reindex(index).ffill().bfill() / 100.0 / 252.0).rename("rf")


def sharpe(x: pd.Series) -> float:
    x = x.dropna()
    return float(x.mean() / x.std(ddof=1) * np.sqrt(252)) if len(x) > 2 and x.std(ddof=1) > 0 else float("nan")


def maxdd(r: pd.Series) -> float:
    eq = (1 + r.fillna(0)).cumprod()
    return float((eq / eq.cummax() - 1).min())


def cagr(r: pd.Series) -> float:
    eq = (1 + r.fillna(0)).prod()
    yrs = len(r) / 252
    return float(eq ** (1 / yrs) - 1) if yrs > 0 and eq > 0 else float("nan")


def p_mean_positive(x: pd.Series, block: int = 20, n: int = 4000, seed: int = 0) -> float:
    """Bootstrap stazionario (blocchi geometrici, media `block` giorni): P(media > 0)."""
    a = x.dropna().to_numpy()
    T = len(a)
    if T < 3 * block:
        return float("nan")
    rng = np.random.default_rng(seed)
    idx = np.empty((n, T), dtype=np.int64)
    idx[:, 0] = rng.integers(0, T, n)
    for t in range(1, T):
        new = rng.random(n) < 1.0 / block
        idx[:, t] = np.where(new, rng.integers(0, T, n), (idx[:, t - 1] + 1) % T)
    means = a[idx].mean(axis=1)
    return float((means > 0).mean())


def evaluate(net: pd.Series, rf: pd.Series, bench_excess: Dict[str, pd.Series], net_double_cost: pd.Series,
             subperiods: List[tuple], var_sr_trials: float, n_trials: int = N_TRIALS) -> Dict:
    """Applica i cancelli 1-4 a una serie di rendimenti netti giornalieri dell'HOLDOUT."""
    ex = (net - rf.reindex(net.index).fillna(0.0)).dropna()
    ex2 = (net_double_cost - rf.reindex(net_double_cost.index).fillna(0.0)).dropna()
    dsr = float(deflated_sharpe_ratio(ex.values, n_trials, var_sr_trials))
    p = p_mean_positive(ex)
    sh = sharpe(ex)
    bsh = {k: sharpe(v.loc[ex.index[0]:ex.index[-1]]) for k, v in bench_excess.items()}
    subs = {f"{a}..{b}": float(ex.loc[a:b].mean() * 252) for a, b in subperiods}
    dd = maxdd(net)
    g = {
        "1_net_positive": bool(net.mean() > 0),
        "2a_bootstrap_p_ge_95": bool(p >= P_MIN),
        "2b_dsr_ge_95": bool(dsr >= DSR_MIN),
        "3a_sharpe_ge_benchmark": bool(all(sh >= v for v in bsh.values() if v == v)),
        "3b_maxdd_le_25": bool(dd >= MAXDD),
        "4a_subperiods_2of3": bool(sum(v > 0 for v in subs.values()) >= int(np.ceil(2 * len(subs) / 3))),
        "4b_double_cost_positive": bool(ex2.mean() > 0),
    }
    return {"excess_sharpe": sh, "cagr": cagr(net), "excess_ann": float(ex.mean() * 252), "maxdd": dd,
            "p_mean_excess_gt_0": p, "dsr": dsr, "n_trials": n_trials, "benchmark_excess_sharpe": bsh,
            "subperiods_excess_ann": subs, "double_cost_excess_ann": float(ex2.mean() * 252),
            "gates": g, "passes_all": bool(all(g.values())), "n_days": int(len(ex)),
            "window": [str(ex.index[0].date()), str(ex.index[-1].date())]}


def log_trial(name: str, stage: str, result: Dict) -> None:
    """Registro delle prove (append): conta le prove e documenta che l'holdout e' stato aperto una volta."""
    OUT.mkdir(parents=True, exist_ok=True)
    f = OUT / "trials.json"
    log = json.loads(f.read_text()) if f.exists() else []
    log.append({"trial": name, "stage": stage, "time": pd.Timestamp.utcnow().isoformat(),
                "passes_all": result.get("passes_all"), "gates": result.get("gates")})
    f.write_text(json.dumps(log, indent=1))


def holdout_already_opened(name: str) -> bool:
    f = OUT / "trials.json"
    return f.exists() and any(t["trial"] == name and t["stage"] == "holdout" for t in json.loads(f.read_text()))
