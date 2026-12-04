"""H1b (seconda prova di H1, decisa DOPO aver visto H1 fallire solo il cancello drawdown, -25.9% con leva media 1.83x).

Regola identica a tsmom_monthly long_only mensile, unica modifica: esposizione lorda massima 1.0 (nessuna leva) invece di 2.0.
Valore naturale (niente leva), non ottimizzato. Il resto liquido al T-bill.
Criterio fissato PRIMA di eseguire:
  - tutti i cancelli su 1991-2005 (holdout gia' visto da H1: dichiarato) E su 2006-2026 (universo originale di 21 ETF + BTC/ETH);
  - finestra MAI toccata 1986-1990 (pochi anni, poca potenza): basta rendimento in eccesso > 0 come conferma di segno.
Uso: python -m quant.research.overnight.h1b_tsmom_noleverage
"""
from __future__ import annotations

import json

import pandas as pd

import quant.portfolio.tsmom as ts
from quant.portfolio.run_experiment import CRYPTO, ETF
from quant.research.overnight import h1_tsmom_oos as h1
from quant.research.overnight.common import OUT, evaluate, holdout_already_opened, log_trial, rf_daily, sharpe, yahoo_close

NAME = "H1b_tsmom_monthly_long_only_gross1"
MAX_GROSS = 1.0


def run(prices, rf, cost_bps) -> pd.Series:
    """Come h1.run ma con costo per asset (Series) e cap lordo 1.0."""
    old = ts.MAX_GROSS
    ts.MAX_GROSS = MAX_GROSS
    try:
        w = ts.tsmom_weights(prices, frozenset(c for c in prices if c in CRYPTO), "monthly", "long_only")
    finally:
        ts.MAX_GROSS = old
    pxf = prices.ffill()
    r = pxf.pct_change(fill_method=None).fillna(0.0)
    wh = w.shift(1).fillna(0.0).where(pxf.shift(1).notna(), 0.0)
    gross = (wh * r).sum(axis=1) + (1 - wh.sum(axis=1)) * rf
    turn = wh.diff().abs().fillna(wh.abs())
    cb = cost_bps if isinstance(cost_bps, pd.Series) else pd.Series(cost_bps, index=prices.columns)
    return gross - (turn * cb.reindex(turn.columns).values / 1e4).sum(axis=1), float(wh.abs().sum(axis=1).max())


def window(prices, start, end, cost, subs, bench_col, var_sr):
    rf = rf_daily(prices.index)
    na = ts.n_active(prices)
    st = max(pd.Timestamp(start), na[na >= 10].index[0]) if (na >= 10).any() else pd.Timestamp(start)
    net, gmax = run(prices, rf, cost)
    net2, _ = run(prices, rf, cost * 2)
    net, net2 = net.loc[st:end], net2.loc[st:end]
    b = prices[bench_col].ffill().pct_change(fill_method=None).fillna(0.0)
    ew = h1.equal_weight_monthly(prices)
    bench = {f"{bench_col}_buy_hold": (b - rf).loc[st:end], "equal_weight_universe": (ew - rf).loc[st:end]}
    res = evaluate(net, rf, bench, net2, subs, var_sr)
    res["max_gross_used"] = gmax
    return res, net, rf


def main() -> None:
    if holdout_already_opened(NAME):
        raise SystemExit("prova gia' eseguita")
    var_sr = json.loads((OUT.parent / "tsmom_multiasset" / "report.json").read_text())["var_sr_trials"]
    old = h1.load_prices()
    r91, _, _ = window(old, "1991-01-01", "2005-12-31", pd.Series(2.0, index=old.columns), h1.SUBPERIODS, "VFINX", var_sr)
    # 2006-2026: universo originale
    px = {}
    for s in ETF + CRYPTO:
        try:
            px[s] = yahoo_close(s, "2004-01-01")
        except Exception:  # noqa: BLE001
            pass
    new = pd.DataFrame(px).loc["2004-01-01":]
    new = new[new.index.dayofweek < 5].sort_index()
    cost = pd.Series({c: (10.0 if c in CRYPTO else 2.0) for c in new.columns})
    subs06 = [("2006-01-01", "2012-12-31"), ("2013-01-01", "2019-12-31"), ("2020-01-01", "2026-12-31")]
    r06, _, _ = window(new, "2006-01-01", "2026-12-31", cost, subs06, "SPY", var_sr)
    # 1986-1990: mai toccata (solo conferma di segno)
    early = h1.load_prices().loc[:"1991-01-31"]
    rf = rf_daily(early.index)
    na = ts.n_active(early)
    ok = na[na >= 8]
    if len(ok):
        st = ok.index[0]
        net, _ = run(early, rf, pd.Series(2.0, index=early.columns))
        ex = (net - rf).loc[st:"1990-12-31"]
        r86 = {"start": str(st.date()), "excess_ann": float(ex.mean() * 252), "excess_sharpe": sharpe(ex), "n_days": int(len(ex)),
               "n_assets_at_start": int(na.loc[st]), "sign_ok": bool(ex.mean() > 0)}
    else:
        r86 = {"sign_ok": False, "note": "meno di 8 asset con 252g di storia"}
    passes = bool(r91["passes_all"] and r06["passes_all"] and r86["sign_ok"])
    res = {"name": NAME, "holdout_1991_2005": r91, "selection_2006_2026": r06, "fresh_1986_1990": r86, "passes_all": passes,
           "gates": {"1991_2005": r91["passes_all"], "2006_2026": r06["passes_all"], "1986_1990_sign": r86["sign_ok"]}}
    (OUT / "h1b_results.json").write_text(json.dumps(res, indent=1, default=float))
    log_trial(NAME, "holdout", res)
    for k in ("holdout_1991_2005", "selection_2006_2026"):
        v = res[k]
        print(k, {x: v[x] for x in ("window", "excess_sharpe", "cagr", "maxdd", "p_mean_excess_gt_0", "dsr", "benchmark_excess_sharpe",
                                     "subperiods_excess_ann", "double_cost_excess_ann", "max_gross_used")})
        print("  gates", v["gates"])
    print("1986-1990", r86)
    print("PASSA TUTTO:", passes)


if __name__ == "__main__":
    main()
