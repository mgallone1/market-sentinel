"""H2 (trend filter Faber 10 mesi) e H3 (volatilita' gestita, Moreira-Muir) sull'indice S&P 500. Regole fissate prima dei risultati.

Dati: selezione 1950-1989 su ^GSPC (solo prezzo, senza dividendi: serve solo il cancello 1, netto > 0 e Sharpe >= buy & hold);
holdout 1990-2026 su VFINX (total return, dividendi inclusi) -> mai usato per scegliere nulla.
H2: a fine mese, se la chiusura > media delle ultime 10 chiusure mensili -> 100% azioni il mese dopo, altrimenti T-bill (^IRX).
H3: a fine mese peso = min(1.5, 16% / volatilita' annualizzata dei rendimenti giornalieri del mese appena chiuso); resto al T-bill,
    leva oltre 1 pagata al T-bill.
Costi 2 bps sul turnover (doppi 4 bps). Benchmark: buy & hold dello stesso indice. Sotto-periodi holdout: 1990-2001, 2002-2013, 2014-2026.
Uso: python -m quant.research.overnight.h23_index_timing
"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd

from quant.research.overnight.common import OUT, evaluate, holdout_already_opened, log_trial, rf_daily, sharpe, yahoo_close

SUBS = [("1990-01-01", "2001-12-31"), ("2002-01-01", "2013-12-31"), ("2014-01-01", "2026-12-31")]
TARGET_VOL, CAP = 0.16, 1.5


def month_ends(idx: pd.DatetimeIndex) -> pd.DatetimeIndex:
    s = pd.Series(idx, index=idx)
    return pd.DatetimeIndex(s.groupby(idx.to_period("M")).max().values)


def weights_faber(px: pd.Series) -> pd.Series:
    me = month_ends(px.index)
    mc = px.loc[me]
    w = (mc > mc.rolling(10).mean()).astype(float).where(mc.rolling(10).mean().notna(), 0.0)
    return w.reindex(px.index).ffill().fillna(0.0)


def weights_volman(px: pd.Series) -> pd.Series:
    r = px.pct_change()
    me = month_ends(px.index)
    per = px.index.to_period("M")
    vol = r.groupby(per).std() * np.sqrt(252)
    w = (TARGET_VOL / vol).clip(upper=CAP)
    w.index = me[: len(w)] if len(me) == len(w) else pd.DatetimeIndex(r.groupby(per).apply(lambda x: x.index.max()).values)
    return w.reindex(px.index).ffill().fillna(0.0)


def run(px: pd.Series, w: pd.Series, rf: pd.Series, cost_bps: float) -> pd.Series:
    r = px.pct_change().fillna(0.0)
    wh = w.shift(1).fillna(0.0)
    return wh * r + (1 - wh) * rf - wh.diff().abs().fillna(wh.abs()) * cost_bps / 1e4


def trial(name: str, wfun, var_sr: float) -> dict:
    if holdout_already_opened(name):
        raise SystemExit(f"{name}: gia' eseguita")
    g = yahoo_close("^GSPC", "1949-01-01")
    g = g[g.index.dayofweek < 5]
    rfg = rf_daily(g.index)
    sel = run(g, wfun(g), rfg, 2.0).loc["1950-01-01":"1989-12-31"]
    bh_sel = g.pct_change().fillna(0.0).loc[sel.index]
    sel_ok = bool(sel.mean() > 0 and sharpe(sel - rfg.loc[sel.index]) >= sharpe(bh_sel - rfg.loc[sel.index]))
    v = yahoo_close("VFINX", "1985-01-01")
    v = v[v.index.dayofweek < 5]
    rf = rf_daily(v.index)
    w = wfun(v)
    net = run(v, w, rf, 2.0).loc["1990-01-01":]
    net2 = run(v, w, rf, 4.0).loc["1990-01-01":]
    bh = (v.pct_change().fillna(0.0) - rf).loc[net.index]
    ho = evaluate(net, rf, {"VFINX_buy_hold": bh}, net2, SUBS, var_sr)
    res = {"name": name, "selection_1950_1989": {"excess_sharpe": sharpe(sel - rfg.loc[sel.index]),
                                                 "bh_excess_sharpe": sharpe(bh_sel - rfg.loc[sel.index]), "ok": sel_ok},
           "holdout_1990_2026": ho, "bh_cagr": float((1 + v.pct_change().fillna(0).loc[net.index]).prod() ** (252 / len(net)) - 1),
           "avg_weight": float(w.loc[net.index].mean()), "passes_all": bool(sel_ok and ho["passes_all"])}
    log_trial(name, "holdout", res)
    return res


def main() -> None:
    var_sr = json.loads((OUT.parent / "tsmom_multiasset" / "report.json").read_text())["var_sr_trials"]
    out = {"H2_faber_10m": trial("H2_faber_10m", weights_faber, var_sr),
           "H3_vol_managed": trial("H3_vol_managed", weights_volman, var_sr)}
    (OUT / "h23_results.json").write_text(json.dumps(out, indent=1, default=float))
    for k, r in out.items():
        h = r["holdout_1990_2026"]
        print(k, "sel", r["selection_1950_1989"], "| HO SR", round(h["excess_sharpe"], 3), "bench", h["benchmark_excess_sharpe"],
              "CAGR", round(h["cagr"], 4), "bhCAGR", round(r["bh_cagr"], 4), "DD", round(h["maxdd"], 3), "P", h["p_mean_excess_gt_0"],
              "DSR", round(h["dsr"], 3), "avgw", round(r["avg_weight"], 2))
        print("  gates", h["gates"], "PASSA:", r["passes_all"])


if __name__ == "__main__":
    main()
