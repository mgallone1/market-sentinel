"""H4: funding carry delta-neutral (SHORT perp + LONG spot, notional uguale) con funding REALE da Binance Vision.

Pre-registrazione (fissata PRIMA di vedere i risultati, da non modificare dopo):
  - motivazione: `quant/research/funding_carry_check.py` (dati Bybit, funding STIMATO dal premium perp/spot) ha dato
    selezione (< 2025-07-01) +14% e holdout (>= 2025-07-01) ~0%. Qui si ripete la prova con il funding REALE
    (fundingRate mensili di data.binance.vision) e prezzi Binance USD-M perp + Binance spot, barre 1h (open time);
  - simboli: BTCUSDT ETHUSDT SOLUSDT XRPUSDT DOGEUSDT; portafoglio equal-weight (`combine_equal_weight`);
  - dati 2023-10-01 -> 2026-11-30; selezione = 2023-10-01..2025-06-30, holdout = 2025-07-01..2026-11-30;
    ogni finestra e' simulata separatamente con equity fresca (nessuna posizione ereditata);
  - regola (`quant/backtest/carry.py: run_carry`, nessun fit): leg_frac 0.5, nessuna leva, allow_reverse False,
    ingresso/uscita taker; costi `binance_perp` sulla gamba perp e `crypto_spot` sulla gamba spot;
  - due prove (entrambe taker):
      H4a: entry_apr 0.10, exit_apr 0.03, n_prints 9 (regola del lab);
      H4b: entry_apr 0.10, exit_apr 0.00, n_prints 9 (uscita piu' tardiva -> meno round trip / costi);
  - rendimenti giornalieri netti: equity combinata ricampionata a 1 giorno (ultimo valore), pct_change; il primo
    giorno e' misurato rispetto all'equity iniziale;
  - selezione: deve avere netto > 0, altrimenti l'holdout NON viene aperto (e lo si registra);
  - holdout: cancelli di `common.evaluate`. rf = serie di ZERI (il capitale del carry non e' investito in T-bill,
    quindi eccesso = rendimento grezzo; l'eccesso sul T-bill e' riportato solo a titolo informativo);
    benchmark = {"BTC_buy_hold": rendimenti giornalieri BTC spot} (il cancello 3a chiede Sharpe >= quello di BTC);
    costi doppi = nuova simulazione con fee e slippage raddoppiati su entrambe le gambe (preset copiati con
    dataclasses.replace in un dizionario temporaneo); sotto-periodi = tre terzi uguali delle date dell'holdout;
    var_sr_trials da reports/tsmom_multiasset/report.json;
  - log_trial una volta per fase per prova; un holdout gia' registrato non viene mai rieseguito.
Uso: python -m quant.research.overnight.h4_funding_real  -> reports/overnight/h4_results.json
"""
from __future__ import annotations

import contextlib
import dataclasses
import json
from typing import Dict, Tuple

import numpy as np
import pandas as pd

from quant.backtest import carry as carry_mod
from quant.backtest.carry import combine_equal_weight, run_carry
from quant.research.overnight.common import OUT, evaluate, holdout_already_opened, log_trial, rf_daily, sharpe

SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT"]
START, END = "2023-10-01", "2026-11-30 23:00"
WINDOWS = {"selection": ("2023-10-01", "2025-06-30 23:00"), "holdout": ("2025-07-01", "2026-11-30 23:00")}
INTERVAL = "1h"
COMMON_KW = dict(leg_frac=0.5, allow_reverse=False, entry_mode="taker")
PERP_COST, SPOT_COST = "binance_perp", "crypto_spot"
TRIALS = {
    "H4a_funding_carry_real_exit3": dict(entry_apr=0.10, exit_apr=0.03, n_prints=9),
    "H4b_funding_carry_real_exit0": dict(entry_apr=0.10, exit_apr=0.00, n_prints=9),
}
RESULTS = OUT / "h4_results.json"


def _spot_month_from_daily(symbol: str, m0: pd.Timestamp) -> pd.DataFrame:
    """Ripiego: mese spot 1h dai file giornalieri di Binance Vision (il mensile esce con qualche giorno di ritardo).
    Stesso intervallo 1h, timestamp = open time; messo in cache solo se tutti i giorni del mese sono presenti."""
    from concurrent.futures import ThreadPoolExecutor

    from quant.data import binance_vision as bv
    from quant.data.cache import cache_path, write_cache
    days = pd.date_range(m0, m0 + pd.offsets.MonthEnd(0), freq="D")
    urls = [f"{bv.BASE_SPOT}/daily/klines/{symbol}/{INTERVAL}/{symbol}-{INTERVAL}-{d:%Y-%m-%d}.zip" for d in days]
    with ThreadPoolExecutor(8) as ex:
        blobs = list(ex.map(bv._fetch, urls))
    parts = [bv.parse_klines(b) for b in blobs if b]
    if not parts:
        return pd.DataFrame()
    df = pd.concat(parts)
    df = df[~df.index.duplicated(keep="last")].sort_index()
    if all(blobs):
        write_cache(cache_path("binance_spot", symbol, INTERVAL, m0.strftime("%Y-%m")), df)
    return df


def load_data() -> Dict[str, Tuple[pd.DataFrame, pd.DataFrame]]:
    """{sym: (perp 1h con funding_rate, spot 1h)} da Binance Vision (cache in data/cache)."""
    from quant.data import binance_vision as bv
    out = {}
    months = pd.date_range(pd.Timestamp(START).replace(day=1), END, freq="MS", tz="UTC")
    for s in SYMBOLS:
        perp = bv.get_bars(s, INTERVAL, START, END, market="um")
        spot = bv.get_bars(s, INTERVAL, START, END, market="spot")
        have = set(spot.index.tz_convert("UTC").to_period("M").astype(str)) if len(spot) else set()
        extra = [_spot_month_from_daily(s, m0) for m0 in months if m0.strftime("%Y-%m") not in have]
        extra = [e for e in extra if len(e)]
        if extra:
            spot = pd.concat([spot, *extra])
            spot = spot[~spot.index.duplicated(keep="last")].sort_index()
            spot = spot.loc[START:END]
        if perp.empty or spot.empty:
            raise RuntimeError(f"dati mancanti per {s}: perp {perp.shape} spot {spot.shape}")
        out[s] = (perp, spot)
    return out


def data_quality(data) -> Dict:
    exp = len(pd.date_range(START, END, freq="1h"))
    q = {}
    for s, (p, sp) in data.items():
        ev = p["funding_rate"].dropna()
        months = pd.period_range(START, END, freq="M")
        per_m = ev.groupby(ev.index.tz_localize(None).to_period("M")).size().reindex(months, fill_value=0)
        gaps_h = np.diff(ev.index.asi8) / 3.6e12 if len(ev) > 1 else np.array([])
        q[s] = {"perp_bars": int(len(p)), "spot_bars": int(len(sp)), "expected_bars": exp,
                "common_bars": int(len(p.index.intersection(sp.index))), "funding_events": int(len(ev)),
                "months_without_funding": [str(m) for m, v in per_m.items() if v == 0],
                "funding_gap_hours_counts": {str(int(k)): int(v) for k, v in
                                             pd.Series(np.round(gaps_h)).value_counts().items()},
                "first_bar": str(p.index[0]), "last_bar": str(p.index[-1])}
    return q


def daily_returns(eq: pd.Series) -> pd.Series:
    """Rendimenti giornalieri da equity intraday: ultimo valore del giorno, pct_change; giorno 1 vs equity iniziale."""
    d = eq.resample("1D").last().dropna()
    r = d.pct_change()
    r.iloc[0] = d.iloc[0] / eq.iloc[0] - 1.0
    idx = d.index.tz_localize(None) if d.index.tz is not None else d.index
    return pd.Series(r.to_numpy(float), index=idx.normalize(), name="ret")


def thirds(index: pd.DatetimeIndex) -> list:
    return [(str(c[0].date()), str(c[-1].date())) for c in np.array_split(index, 3)]


@contextlib.contextmanager
def cost_multiplier(mult: float):
    """Sostituisce temporaneamente COST_PRESETS in carry con una copia a fee e slippage moltiplicati."""
    orig = carry_mod.COST_PRESETS
    patched = dict(orig)
    for k in (PERP_COST, SPOT_COST):
        c = orig[k]
        patched[k] = dataclasses.replace(c, taker_fee=c.taker_fee * mult, maker_fee=c.maker_fee * mult,
                                         slippage_bps=c.slippage_bps * mult)
    carry_mod.COST_PRESETS = patched
    try:
        yield
    finally:
        carry_mod.COST_PRESETS = orig


def run_window(data, a: str, b: str, params: Dict, cost_mult: float = 1.0):
    res = {}
    with cost_multiplier(cost_mult):
        for s, (perp, spot) in data.items():
            res[s] = run_carry(perp.loc[a:b], spot.loc[a:b], INTERVAL, perp_cost=PERP_COST, spot_cost=SPOT_COST,
                               **params, **COMMON_KW)
    return combine_equal_weight(res), res


def btc_daily(data, a: str, b: str) -> pd.Series:
    """BTC spot buy & hold dal primo open della finestra (stessa costruzione giornaliera del carry)."""
    sp = data["BTCUSDT"][1].loc[a:b]
    d = sp["close"].resample("1D").last().dropna()
    r = d.pct_change()
    r.iloc[0] = d.iloc[0] / sp["open"].iloc[0] - 1.0
    return pd.Series(r.to_numpy(float), index=d.index.tz_localize(None).normalize(), name="BTC")


def funding_apr(data, a: str, b: str) -> Dict[str, float]:
    """Funding medio annualizzato (somma eventi / anni) per simbolo: misura grezza del carry disponibile."""
    out = {}
    for s, (p, _) in data.items():
        ev = p["funding_rate"].loc[a:b].dropna()
        yrs = (pd.Timestamp(b) - pd.Timestamp(a)).total_seconds() / (365.25 * 86400)
        out[s] = float(ev.sum() / yrs) if yrs > 0 else float("nan")
    return out


def summarize(comb, res, net_daily: pd.Series) -> Dict:
    m = comb.metrics
    eq = comb.equity
    return {
        "total_return": float(eq.iloc[-1] / eq.iloc[0] - 1),
        "cagr_calendar": float(m["CAGR"]), "sharpe_daily_365": float(m["sharpe"]),
        "sharpe_daily_252": sharpe(net_daily), "max_drawdown": float(m["max_drawdown"]),
        "time_in_market": float(m["time_in_market"]), "n_trades": int(m["n_trades"]),
        "decomposition_per_100k": {k: float(m[k]) for k in ("funding", "basis", "fees", "net")},
        "funding_share_of_gross": float(m["funding_share"]),
        "per_symbol": {s: {"net": float(r.metrics["net"]), "funding": float(r.metrics["funding"]),
                           "basis": float(r.metrics["basis"]), "fees": float(r.metrics["fees"]),
                           "trades": int(r.metrics["n_trades"]), "time_in_market": float(r.metrics["time_in_market"])}
                       for s, r in res.items()},
        "n_days": int(len(net_daily)),
    }


def gate_inputs(data, a: str, b: str, params: Dict):
    comb, res = run_window(data, a, b, params)
    comb2, _ = run_window(data, a, b, params, cost_mult=2.0)
    net, net2 = daily_returns(comb.equity), daily_returns(comb2.equity)
    rf0 = pd.Series(0.0, index=net.index)
    bench = {"BTC_buy_hold": btc_daily(data, a, b)}
    return comb, res, net, net2, rf0, bench


def tbill_info(net: pd.Series) -> Dict:
    """Solo informativo: eccesso sul T-bill (^IRX). Non usato nei cancelli."""
    try:
        rf = rf_daily(net.index)
        ex = net - rf
        return {"excess_vs_tbill_ann": float(ex.mean() * 252), "excess_vs_tbill_sharpe": sharpe(ex),
                "tbill_ann": float(rf.mean() * 252)}
    except Exception as e:  # rete/cache Yahoo non disponibile
        return {"error": repr(e)}


def _already_logged(name: str, stage: str) -> bool:
    f = OUT / "trials.json"
    return f.exists() and any(t["trial"] == name and t["stage"] == stage for t in json.loads(f.read_text()))


def run_trial(name: str, params: Dict, data, var_sr: float, previous: Dict) -> Dict:
    out: Dict = {"params": {**params, **COMMON_KW, "perp_cost": PERP_COST, "spot_cost": SPOT_COST}}
    a, b = WINDOWS["selection"]
    comb, res, net, net2, rf0, bench = gate_inputs(data, a, b, params)
    sel = summarize(comb, res, net)
    sel_ok = bool(sel["total_return"] > 0)
    sel["gate_net_positive"] = sel_ok
    sel["double_cost_total_return"] = float((1 + net2).prod() - 1)
    sel["evaluate_informative"] = evaluate(net, rf0, bench, net2, thirds(net.index), var_sr)
    sel["tbill_info"] = tbill_info(net)
    out["selection"] = sel
    if not _already_logged(name, "selection"):
        log_trial(name, "selection", {"passes_all": sel_ok, "gates": {"selection_net_positive": sel_ok}})
    if not sel_ok:
        out["holdout_opened"] = False
        out["holdout_note"] = "selezione con netto <= 0: holdout NON aperto"
        return out
    if holdout_already_opened(name):
        out["holdout_opened"] = True
        out["holdout_note"] = "holdout gia' registrato in trials.json: NON rieseguito"
        prev = previous.get(name, {}).get("holdout")
        if prev is not None:
            out["holdout"] = prev
        return out
    a, b = WINDOWS["holdout"]
    comb, res, net, net2, rf0, bench = gate_inputs(data, a, b, params)
    ho = summarize(comb, res, net)
    ho["evaluate"] = evaluate(net, rf0, bench, net2, thirds(net.index), var_sr)
    ho["tbill_info"] = tbill_info(net)
    log_trial(name, "holdout", ho["evaluate"])
    out["holdout_opened"] = True
    out["holdout"] = ho
    return out


def estimated_funding_reference() -> Dict:
    ref = {}
    for st in ("train", "holdout"):
        f = OUT.parent / "funding_carry" / f"results_{st}.json"
        if f.exists():
            v = json.loads(f.read_text()).get("A_taker", {})
            ref[st] = {k: v.get(k) for k in ("funding", "basis", "fees", "net", "n_trades", "CAGR", "sharpe",
                                             "max_drawdown", "time_in_market", "total_return_pct")}
    return ref


def main() -> None:
    var_sr = json.loads((OUT.parent / "tsmom_multiasset" / "report.json").read_text())["var_sr_trials"]
    previous = json.loads(RESULTS.read_text()) if RESULTS.exists() else {}
    data = load_data()
    out = {"_meta": {"source": "Binance Vision USD-M perp 1h (funding reale) + Binance spot 1h, open time",
                     "symbols": SYMBOLS, "windows": WINDOWS,
                     "rf_in_gates": "zero (capitale del carry non investito in T-bill): eccesso = rendimento grezzo",
                     "benchmark": "BTC spot buy & hold (Binance), stessi giorni",
                     "double_cost": "run_carry rieseguito con taker/maker fee e slippage x2 su entrambe le gambe",
                     "annualization_note": "evaluate usa 252 giorni/anno su serie crypto a 365 giorni "
                                           "(anni contati come giorni/252: cagr di evaluate sottostimato in modulo; cagr_calendar e' quello di calendario)",
                     "var_sr_trials": var_sr},
           "data_quality": data_quality(data),
           "funding_apr_real": {w: funding_apr(data, *ab) for w, ab in WINDOWS.items()},
           "estimated_funding_reference_A_taker": estimated_funding_reference()}
    for name, params in TRIALS.items():
        out[name] = run_trial(name, params, data, var_sr, previous)
    OUT.mkdir(parents=True, exist_ok=True)
    RESULTS.write_text(json.dumps(out, indent=1, default=str))
    for name in TRIALS:
        r = out[name]
        s = r["selection"]
        print(name, "SEL ret %.4f cagr %.4f sh365 %.2f trades %d" % (s["total_return"], s["cagr_calendar"],
                                                                     s["sharpe_daily_365"], s["n_trades"]),
              "holdout_opened", r["holdout_opened"])
        if "holdout" in r:
            e = r["holdout"]["evaluate"]
            print("  HOLD", {k: e[k] for k in ("excess_sharpe", "cagr", "maxdd", "p_mean_excess_gt_0", "dsr",
                                                "benchmark_excess_sharpe", "passes_all")}, e["gates"])


if __name__ == "__main__":
    main()
