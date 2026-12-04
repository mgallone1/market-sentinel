"""Prova del funding carry (short perp + long spot, delta-neutral) sui dati Bybit. Non indovina la direzione.

Fissato PRIMA dei risultati (regola gia' esistente in `quant/backtest/carry.py` e `quant/lab/strategies/funding_carry.py`, nessun fit):
  - simboli BTC, ETH, SOL, XRP, DOGE; entra se media 9 print annualizzata > 10%, esce se < 3%; gamba = 50% del capitale per lato,
    nessuna leva (niente rischio di liquidazione); portafoglio equal-weight;
  - dati: Bybit perp (trade pubblici -> barre 1h) e spot Bybit; funding STIMATO con la formula Bybit dal premium perp/spot
    (l'API storica e' geo-bloccata): e' il limite principale, il carry vive proprio di funding;
  - 2 prove (conteggiate nei trial): A = ingresso/uscita taker, B = ingresso/uscita maker;
  - selezione: ingressi prima del 2025-07-01; holdout dal 2025-07-01 aperto solo se la selezione passa;
  - "funziona" solo se netto > 0, P(media giornaliera > 0) >= 95% (bootstrap a blocchi di 7 giorni) e l'holdout conferma.
Uso: python -m quant.research.funding_carry_check train|holdout
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any, Dict

import numpy as np
import pandas as pd

from quant.backtest.carry import combine_equal_weight, run_carry
from quant.data import bybit_public

SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT"]
START, SPLIT, END = "2023-10-01", "2025-07-01", "2026-11-30"
VARIANTS = {"A_taker": "taker", "B_maker": "maker"}
OUT = Path(os.environ.get("FUNDING_CARRY_OUT", "reports/funding_carry"))


def hourly(sym: str) -> tuple:
    m1 = bybit_public.load("trades", sym, START, END)
    sp = bybit_public.load("spot", sym, START, END)
    fund = bybit_public.estimate_funding(m1["close"], sp["spot_close"])
    perp = m1[["open", "high", "low", "close", "volume"]].resample("1h").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}).dropna()
    perp["funding_rate"] = fund.reindex(perp.index)
    s = sp["spot_close"].resample("1h").agg(["first", "last"]).dropna().rename(columns={"first": "open", "last": "close"})
    return perp, s


def bootstrap_blocks(daily: pd.Series, block: int = 7, n: int = 5000, seed: int = 0) -> Dict[str, Any]:
    x = daily.dropna().to_numpy()
    if len(x) < 2 * block:
        return {"p_mean_gt_0": float("nan")}
    rng = np.random.default_rng(seed)
    nb = int(np.ceil(len(x) / block))
    starts = rng.integers(0, len(x) - block + 1, (n, nb))
    means = np.array([np.concatenate([x[s:s + block] for s in row])[:len(x)].mean() for row in starts])
    return {"p_mean_gt_0": float((means > 0).mean()), "ci95_daily": [float(np.percentile(means, 2.5)), float(np.percentile(means, 97.5))]}


def run_window(data: Dict[str, tuple], a: str, b: str, mode: str) -> Dict[str, Any]:
    res = {}
    for s, (perp, spot) in data.items():
        p, q = perp.loc[a:b], spot.loc[a:b]
        res[s] = run_carry(p, q, "1h", entry_mode=mode)
    comb = combine_equal_weight(res)
    eq = comb.equity
    daily = eq.resample("1D").last().dropna().pct_change().dropna()
    m = {k: (float(v) if isinstance(v, (int, float, np.floating)) else v) for k, v in comb.metrics.items()}
    m["total_return_pct"] = float((eq.iloc[-1] / eq.iloc[0] - 1) * 100)
    m["days"] = int(len(daily))
    m["bootstrap"] = bootstrap_blocks(daily)
    m["per_symbol"] = {s: {"net_per_100k": float(r.metrics["net"]), "funding": float(r.metrics["funding"]),
                           "basis": float(r.metrics["basis"]), "fees": float(r.metrics["fees"]),
                           "trades": int(r.metrics["n_trades"])} for s, r in res.items()}
    return m


def passes(m: Dict[str, Any]) -> bool:
    return bool(m["net"] > 0 and m["bootstrap"].get("p_mean_gt_0", 0) >= 0.95)


def main(argv=None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("stage", choices=["train", "holdout"])
    stage = ap.parse_args(argv).stage
    OUT.mkdir(parents=True, exist_ok=True)
    data = {s: hourly(s) for s in SYMBOLS}
    a, b = (START, str(pd.Timestamp(SPLIT) - pd.Timedelta(hours=1))) if stage == "train" else (SPLIT, END)
    out = {name: run_window(data, a, b, mode) for name, mode in VARIANTS.items()}
    out["_meta"] = {"stage": stage, "window": [a, b], "funding": "stimato (formula Bybit da premium perp/spot)", "n_trials": len(VARIANTS)}
    (OUT / f"results_{stage}.json").write_text(json.dumps(out, indent=1, default=str))
    for k, v in out.items():
        if k.startswith("_"):
            continue
        print(k, {x: v[x] for x in ("n_trades", "funding", "basis", "fees", "net", "CAGR", "sharpe", "max_drawdown", "time_in_market")},
              v["bootstrap"], "passa:", passes(v))


if __name__ == "__main__":
    main()
