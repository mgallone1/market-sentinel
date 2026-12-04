"""H5: trend giornaliero long/flat su BTC ed ETH con volatilita' gestita. 2 prove (media 50 e 200 giorni). Regole fissate prima.

Dati Yahoo daily (BTC-USD dal 2014-09, ETH-USD dal 2017-11). Selezione 2015-01-01..2019-12-31, holdout 2020-01-01..oggi.
Per ogni moneta, a ogni chiusura giornaliera (00:00 UTC): se close > SMA(N) -> peso = min(1, 60% / vol annualizzata 30g),
altrimenti 0. Portafoglio = media delle monete disponibili. Liquidita' a rendimento 0 (stablecoin, prudente).
Costi spot Bybit/Binance taker 10 bps + 3 bps slippage = 13 bps per lato sul turnover (doppi 26).
Benchmark: buy & hold equal-weight delle stesse monete. Sotto-periodi holdout: 2020-2021, 2022-2023, 2024-oggi.
Uso: python -m quant.research.overnight.h5_crypto_trend
"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd

from quant.research.overnight.common import OUT, evaluate, holdout_already_opened, log_trial, sharpe, yahoo_close

COINS = ["BTC-USD", "ETH-USD"]
COST_BPS, VOL_TGT = 13.0, 0.60
SUBS = [("2020-01-01", "2021-12-31"), ("2022-01-01", "2023-12-31"), ("2024-01-01", "2026-12-31")]


def prices() -> pd.DataFrame:
    return pd.DataFrame({c: yahoo_close(c, "2014-01-01") for c in COINS}).sort_index()


def weights(px: pd.DataFrame, n: int) -> pd.DataFrame:
    r = px.pct_change(fill_method=None)
    vol = r.rolling(30).std() * np.sqrt(365)
    on = (px > px.rolling(n).mean()) & px.rolling(n).mean().notna()
    w = on.astype(float) * (VOL_TGT / vol).clip(upper=1.0)
    w = w.fillna(0.0)
    avail = px.rolling(n).mean().notna().sum(axis=1).replace(0, np.nan)
    return w.div(avail, axis=0).fillna(0.0)


def run(px: pd.DataFrame, w: pd.DataFrame, cost_bps: float) -> pd.Series:
    r = px.pct_change(fill_method=None).fillna(0.0)
    wh = w.shift(1).fillna(0.0)
    return (wh * r).sum(axis=1) - wh.diff().abs().fillna(wh.abs()).sum(axis=1) * cost_bps / 1e4


def bench_ew(px: pd.DataFrame) -> pd.Series:
    r = px.pct_change(fill_method=None)
    return r.mean(axis=1, skipna=True).fillna(0.0)


def main() -> None:
    var_sr = json.loads((OUT.parent / "tsmom_multiasset" / "report.json").read_text())["var_sr_trials"]
    px = prices()
    zero = pd.Series(0.0, index=px.index)
    bh = bench_ew(px)
    out = {}
    for n in (50, 200):
        name = f"H5_crypto_trend_sma{n}"
        if holdout_already_opened(name):
            raise SystemExit(f"{name} gia' eseguita")
        w = weights(px, n)
        net = run(px, w, COST_BPS)
        sel = net.loc["2015-01-01":"2019-12-31"]
        sel_res = {"excess_sharpe": sharpe(sel), "bh_sharpe": sharpe(bh.loc[sel.index]), "ann": float(sel.mean() * 365),
                   "ok": bool(sel.mean() > 0)}
        log_trial(name, "selection", {"passes_all": sel_res["ok"], "gates": {"1_net_positive": sel_res["ok"]}})
        res = {"name": name, "selection_2015_2019": sel_res}
        if sel_res["ok"]:
            ho = net.loc["2020-01-01":]
            ho2 = run(px, w, 2 * COST_BPS).loc["2020-01-01":]
            # Sharpe annualizzato a 252 in common: stesso fattore per strategia e benchmark, il confronto resta coerente
            h = evaluate(ho, zero, {"EW_buy_hold": bh.loc[ho.index]}, ho2, SUBS, var_sr)
            h["time_in_market"] = float((w.loc[ho.index].sum(axis=1) > 0).mean())
            h["avg_exposure"] = float(w.loc[ho.index].sum(axis=1).mean())
            h["bh_cagr"] = float((1 + bh.loc[ho.index]).prod() ** (365 / len(ho)) - 1)
            h["cagr_365"] = float((1 + ho).prod() ** (365 / len(ho)) - 1)
            h["bh_maxdd"] = float(((1 + bh.loc[ho.index]).cumprod() / (1 + bh.loc[ho.index]).cumprod().cummax() - 1).min())
            log_trial(name, "holdout", h)
            res["holdout_2020_2026"] = h
            res["passes_all"] = h["passes_all"]
        else:
            res["passes_all"] = False
        out[name] = res
    (OUT / "h5_results.json").write_text(json.dumps(out, indent=1, default=float))
    for k, r in out.items():
        print(k, "sel", r["selection_2015_2019"])
        h = r.get("holdout_2020_2026")
        if h:
            print("  HO SR", round(h["excess_sharpe"], 3), "bench", h["benchmark_excess_sharpe"], "CAGR", round(h["cagr_365"], 3),
                  "bhCAGR", round(h["bh_cagr"], 3), "DD", round(h["maxdd"], 3), "bhDD", round(h["bh_maxdd"], 3), "P",
                  h["p_mean_excess_gt_0"], "DSR", round(h["dsr"], 3), "subs", h["subperiods_excess_ann"], "exp", round(h["avg_exposure"], 2))
            print("  gates", h["gates"], "PASSA:", r["passes_all"])


if __name__ == "__main__":
    main()
