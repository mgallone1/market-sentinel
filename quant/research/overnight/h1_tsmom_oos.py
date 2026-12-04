"""H1: la regola `tsmom_monthly` (long_only, mensile, identica a quant/portfolio/tsmom.py) su dati MAI usati: 1991-2005.

La regola e' stata scelta sul 2006-2026 (reports/tsmom_multiasset: Sharpe netto 0.90, verdetto KEEP debole). Qui nessun
parametro cambia. Universo di sostituti con storia lunga, fissato prima dei risultati (stessa logica delle 21 ETF originali):
  azioni USA  VFINX (S&P 500 total return), ^IXIC (Nasdaq), ^RUT (small cap)
  azioni estere ^FTSE, ^N225, ^GDAXI, ^HSI, ^GSPTSE
  obbligazioni VUSTX (Treasury lunghi), VFITX (Treasury medi), VWESX (corporate lunghi), VWEHX (high yield)
  reali       FSAGX (oro), FRESX (immobiliare), ^SPGSCI (materie prime)
  valute      DX-Y.NYB (dollaro, come UUP), 1/JPY=X (yen, come FXY)
Costi 2 bps per lato (come l'originale), costi doppi 4 bps; liquidita' remunerata al T-bill (^IRX), leva pagata al T-bill.
Benchmark: VFINX buy & hold; equal-weight dell'universo ribilanciato mensilmente.
Uso: python -m quant.research.overnight.h1_tsmom_oos
"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd

from quant.portfolio.tsmom import n_active, tsmom_weights
from quant.research.overnight.common import OUT, evaluate, holdout_already_opened, log_trial, rf_daily, yahoo_close

NAME = "H1_tsmom_monthly_long_only_1991_2005"
UNIVERSE = ["VFINX", "^IXIC", "^RUT", "^FTSE", "^N225", "^GDAXI", "^HSI", "^GSPTSE", "VUSTX", "VFITX", "VWESX",
            "VWEHX", "FSAGX", "FRESX", "^SPGSCI", "DX-Y.NYB", "JPY=X"]
DATA_START, HO_START, HO_END = "1985-01-01", "1991-01-01", "2005-12-31"
COST_BPS = 2.0
SUBPERIODS = [("1991-01-01", "1995-12-31"), ("1996-01-01", "2000-12-31"), ("2001-01-01", "2005-12-31")]


def load_prices() -> pd.DataFrame:
    px = {}
    for s in UNIVERSE:
        c = yahoo_close(s, DATA_START)
        if s == "JPY=X":
            c = (1.0 / c).rename("YEN")
        px[c.name] = c
    df = pd.DataFrame(px).loc[DATA_START:"2006-01-31"]
    return df[df.index.dayofweek < 5].sort_index()


def run(prices: pd.DataFrame, rf: pd.Series, cost_bps: float) -> pd.Series:
    """Rendimenti netti: pesi decisi a t applicati da t a t+1; liquidita' (o leva) al T-bill; costi sul turnover."""
    w = tsmom_weights(prices, frozenset(), "monthly", "long_only")
    pxf = prices.ffill()
    r = pxf.pct_change(fill_method=None).fillna(0.0)
    wh = w.shift(1).fillna(0.0).where(pxf.shift(1).notna(), 0.0)
    gross = (wh * r).sum(axis=1) + (1 - wh.sum(axis=1)) * rf
    turn = wh.diff().abs().fillna(wh.abs()).sum(axis=1)
    return gross - turn * cost_bps / 1e4


def equal_weight_monthly(prices: pd.DataFrame) -> pd.Series:
    r = prices.ffill().pct_change(fill_method=None)
    avail = r.notna()
    return (r.fillna(0.0).sum(axis=1) / avail.sum(axis=1).replace(0, np.nan)).fillna(0.0)


def main() -> None:
    if holdout_already_opened(NAME):
        raise SystemExit("holdout gia' aperto per questa prova: non si ripete")
    prices = load_prices()
    rf = rf_daily(prices.index)
    na = n_active(prices)
    start = max(pd.Timestamp(HO_START), na[na >= 10].index[0])
    net = run(prices, rf, COST_BPS).loc[start:HO_END]
    net2 = run(prices, rf, 2 * COST_BPS).loc[start:HO_END]
    vf = prices["VFINX"].ffill().pct_change(fill_method=None).fillna(0.0)
    ew = equal_weight_monthly(prices)
    bench = {"VFINX_buy_hold": (vf - rf).loc[start:HO_END], "equal_weight_universe": (ew - rf).loc[start:HO_END]}
    var_sr = json.loads((OUT.parent / "tsmom_multiasset" / "report.json").read_text())["var_sr_trials"]
    res = evaluate(net, rf, bench, net2, SUBPERIODS, var_sr)
    res.update(name=NAME, universe=list(prices.columns), first_date={c: str(prices[c].first_valid_index().date()) for c in prices},
               start_used=str(start.date()), bench_cagr={"VFINX": float((1 + vf.loc[start:HO_END]).prod() ** (252 / len(net)) - 1)},
               yearly={int(y): float(v) for y, v in ((1 + net).groupby(net.index.year).prod() - 1).items()},
               avg_gross_exposure=float(tsmom_weights(prices, frozenset(), "monthly", "long_only").loc[start:HO_END].abs().sum(axis=1).mean()))
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "h1_results.json").write_text(json.dumps(res, indent=1, default=float))
    log_trial(NAME, "holdout", res)
    print(json.dumps({k: res[k] for k in ("window", "excess_sharpe", "cagr", "maxdd", "p_mean_excess_gt_0", "dsr",
                                          "benchmark_excess_sharpe", "subperiods_excess_ann", "double_cost_excess_ann",
                                          "gates", "passes_all", "bench_cagr", "avg_gross_exposure")}, indent=1, default=float))


if __name__ == "__main__":
    main()
