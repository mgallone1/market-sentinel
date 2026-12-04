"""Conferma di H5 (SMA50) su monete MAI usate, regola identica, nessun parametro nuovo. Fissato prima di eseguire.

Universo: LTC, XRP, ADA, DOGE, BNB, LINK, BCH, XLM (Yahoo daily, *-USD), equal-weight, finestra 2020-01-01..oggi.
Passa se: Sharpe >= buy & hold equal-weight delle stesse monete, P(media>0) >= 95% (bootstrap a blocchi), positivo in 2/3 dei
sotto-periodi e con costi doppi. Il drawdown si valuta dopo il dimensionamento (quota di capitale) dichiarato nel report.
"""
from __future__ import annotations

import json

import pandas as pd

from quant.research.overnight import h5_crypto_trend as h5
from quant.research.overnight.common import OUT, evaluate, holdout_already_opened, log_trial, yahoo_close

COINS = ["LTC-USD", "XRP-USD", "ADA-USD", "DOGE-USD", "BNB-USD", "LINK-USD", "BCH-USD", "XLM-USD"]
NAME = "H5_confirm_sma50_other_coins"


def main() -> None:
    if holdout_already_opened(NAME):
        raise SystemExit("gia' eseguita")
    px = pd.DataFrame({c: yahoo_close(c, "2017-01-01") for c in COINS}).sort_index()
    var_sr = json.loads((OUT.parent / "tsmom_multiasset" / "report.json").read_text())["var_sr_trials"]
    w = h5.weights(px, 50)
    net = h5.run(px, w, h5.COST_BPS).loc["2020-01-01":]
    net2 = h5.run(px, w, 2 * h5.COST_BPS).loc["2020-01-01":]
    bh = h5.bench_ew(px).loc[net.index]
    zero = pd.Series(0.0, index=px.index)
    r = evaluate(net, zero, {"EW_buy_hold": bh}, net2, h5.SUBS, var_sr)
    g = r["gates"]
    r["confirm_pass"] = bool(g["2a_bootstrap_p_ge_95"] and g["3a_sharpe_ge_benchmark"] and g["4a_subperiods_2of3"]
                             and g["4b_double_cost_positive"] and g["1_net_positive"])
    r["cagr_365"] = float((1 + net).prod() ** (365 / len(net)) - 1)
    r["bh_cagr"] = float((1 + bh).prod() ** (365 / len(net)) - 1)
    r["bh_maxdd"] = float(((1 + bh).cumprod() / (1 + bh).cumprod().cummax() - 1).min())
    r["first_dates"] = {c: str(px[c].first_valid_index().date()) for c in COINS}
    log_trial(NAME, "holdout", {"passes_all": r["confirm_pass"], "gates": g})
    (OUT / "h5_confirm_results.json").write_text(json.dumps(r, indent=1, default=float))
    print({k: r[k] for k in ("excess_sharpe", "benchmark_excess_sharpe", "cagr_365", "bh_cagr", "maxdd", "bh_maxdd",
                             "p_mean_excess_gt_0", "dsr", "subperiods_excess_ann", "double_cost_excess_ann", "confirm_pass")})


if __name__ == "__main__":
    main()
