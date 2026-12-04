"""Lettore di direzione (piano approvato): per ogni setup del bot decide LONG, SHORT o niente. Solo dati Bybit.

Domanda: dove il bot oggi prende un long finito sullo stop, un modello che legge meglio il movimento
(prezzo, ciclo Hurst/Migliorino, esito Time Machine, contesto BTC) avrebbe scelto lo short?

Regole fissate PRIMA dei risultati (una sola configurazione):
  - candidati: segnali `proxy` deduplicati per (simbolo, slot, motore), primo poll;
  - etichette: LONG e SHORT con gli stessi SL/TP del segnale, ingresso a mercato al poll, orizzonte 6 ore,
    costi taker 0,055% per lato + slippage (2 bps market, 3 bps stop). Funding ignorato (orizzonte breve);
  - feature solo del passato (ultima barra 15m chiusa <= slot, ultime 720 barre 1h chiuse per il ciclo);
  - modello: due HistGradientBoostingRegressor (r_long, r_short), walk-forward 240g train / 60g test / 2g embargo;
  - decisione: direzione con previsione piu' alta, entra solo se >= +0,10% netto; dopo un ingresso su un simbolo
    si ignorano gli altri candidati dello stesso simbolo per 6 ore;
  - selezione: ingressi prima del 2025-07-01; verifica (da quella data) aperta SOLO se in selezione
    n >= 200, rendimento netto medio > 0 e P(exp>0) >= 0.95. Il codice lo impone.

Non inclusi (dichiarato): notizie e Pelosi/SEC (nessun archivio storico), onde di Elliott (non riproducibili).

Uso:  python -m quant.research.direction_reader build
      python -m quant.research.direction_reader train
      python -m quant.research.direction_reader holdout
"""
from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor

from quant.research.live_replica import H1, SLIP, STOP_SLIP, SYMBOLS, TAKER, _resample, bootstrap
from quant.research.live_replica_v2 import M15, _features_15m, load_symbol_bybit
from quant.validation.stats import deflated_sharpe_ratio
from services.hurst_migliorino_cycles import HurstMigliorinoCycleService

OUT = Path(os.environ.get("DIRECTION_OUT", "reports/direction_reader"))
SIGNALS = Path(os.environ.get("LIVE_REPLICA_V2_OUT", "reports/live_replica_v2")) / "signals.pkl.gz"
WARM, END = "2023-10-01", "2026-11-30"
SPLIT = pd.Timestamp("2025-07-01", tz="UTC")
HORIZON_MIN = 360
CAP_H = 6
MARGIN_PCT = 0.10
TRAIN_D, TEST_D, EMBARGO_D = 240, 60, 2
N_TRIALS_CUMULATIVE = 14
ENGINES = ["TREND_PULLBACK_4H", "LIQUIDITY_SWEEP_MR", "INTRADAY_MOMENTUM"]


# ================================================================ etichette (funzioni pure, testate)

def label_trade(sgn: int, ref_px: float, sl_pct: float, tp_pct: float, o: np.ndarray, h: np.ndarray,
                l: np.ndarray, c: np.ndarray) -> Tuple[float, int]:
    """Risultato netto in % e minuti di permanenza di un trade a mercato aperto all'apertura di o[0].

    SL/TP ancorati a `ref_px` (ultimo prezzo del segnale, come la replica). Se SL e TP cadono nello stesso minuto vince lo SL.
    """
    entry = o[0] * (1 + sgn * SLIP)
    stop_px = ref_px * (1 - sgn * sl_pct / 100.0)
    tp_px = ref_px * (1 + sgn * tp_pct / 100.0)
    adverse, favorable = (l, h) if sgn > 0 else (h, l)
    stop_hit = sgn * (adverse - stop_px) <= 0
    tp_hit = sgn * (favorable - tp_px) >= 0
    i_s = int(np.argmax(stop_hit)) if stop_hit.any() else len(o)
    i_t = int(np.argmax(tp_hit)) if tp_hit.any() else len(o)
    if i_s < len(o) and i_s <= i_t:
        gap = sgn * (o[i_s] - stop_px) <= 0
        exit_px = (o[i_s] if gap else stop_px) * (1 - sgn * STOP_SLIP)
        k = i_s
    elif i_t < len(o):
        gap = sgn * (o[i_t] - tp_px) >= 0
        exit_px = (o[i_t] if gap else tp_px) * (1 - sgn * SLIP)
        k = i_t
    else:
        exit_px = c[-1] * (1 - sgn * SLIP)
        k = len(o) - 1
    return (sgn * (exit_px / entry - 1.0) - 2 * TAKER) * 100.0, k + 1


def asof_index(idx_ns: np.ndarray, t_ns: int) -> int:
    """Indice dell'ultimo elemento con tempo <= t (cioe' solo informazione gia' disponibile), -1 se nessuno."""
    return int(np.searchsorted(idx_ns, t_ns, side="right")) - 1


def choose_side(pred_long: float, pred_short: float, margin: float = MARGIN_PCT) -> int:
    """+1 LONG, -1 SHORT, 0 nessun ingresso."""
    best, side = (pred_long, 1) if pred_long >= pred_short else (pred_short, -1)
    return side if best >= margin else 0


def apply_symbol_cap(df: pd.DataFrame, side_col: str, hours: float = CAP_H) -> pd.DataFrame:
    """Tiene i candidati con side != 0 evitando ingressi sullo stesso simbolo entro `hours` dal precedente."""
    keep, blocked = [], {}
    for row in df.sort_values("ts").itertuples():
        side = getattr(row, side_col)
        if side == 0:
            continue
        if row.ts < blocked.get(row.symbol, pd.Timestamp.min.tz_localize("UTC")):
            continue
        keep.append(row.Index)
        blocked[row.symbol] = row.ts + pd.Timedelta(hours=hours)
    return df.loc[keep]


def walk_forward_windows(t0: pd.Timestamp, t_end: pd.Timestamp) -> List[Tuple[pd.Timestamp, pd.Timestamp, pd.Timestamp, pd.Timestamp]]:
    """(train_start, train_end, test_start, test_end): train_end = test_start - embargo, train di TRAIN_D giorni."""
    out = []
    test_start = t0 + pd.Timedelta(days=TRAIN_D + EMBARGO_D)
    while test_start < t_end:
        out.append((test_start - pd.Timedelta(days=EMBARGO_D + TRAIN_D), test_start - pd.Timedelta(days=EMBARGO_D),
                    test_start, test_start + pd.Timedelta(days=TEST_D)))
        test_start += pd.Timedelta(days=TEST_D)
    return out


# ================================================================ feature ciclo

def cycle_features(c1: np.ndarray, last_c: float, atr_pct: float) -> Dict[str, float]:
    nan = {"cyc_fld_dist_atr": np.nan, "cyc_since_inter": np.nan, "cyc_since_week": np.nan, "cyc_since_month": np.nan,
           "cyc_min_len": np.nan, "cyc_tempo": np.nan, "cyc_progress": np.nan, "cyc_free": np.nan}
    if len(c1) < 65:
        return nan
    r = HurstMigliorinoCycleService.calculate_cycle_metrics(pd.DataFrame({"Close": c1}))
    fld = float(r.get("hurst_fld_value", 0.0) or 0.0)
    atr_abs = max(atr_pct * last_c / 100.0, 1e-9)
    battle = str(r.get("tempo_battleplan", ""))
    m = re.match(r"\s*(\d)", battle)
    p = re.search(r"Barra\s+(\d+)\s+di\s+~?(\d+)", battle)
    return {"cyc_fld_dist_atr": (last_c - fld) / atr_abs if fld > 0 else np.nan,
            "cyc_since_inter": float(r.get("bars_since_intermedio_min", np.nan)),
            "cyc_since_week": float(r.get("bars_since_settimanale_min", np.nan)),
            "cyc_since_month": float(r.get("bars_since_mensile_min", np.nan)),
            "cyc_min_len": float(r.get("candele_al_minimo", np.nan)),
            "cyc_tempo": float(m.group(1)) if m else np.nan,
            "cyc_progress": float(p.group(1)) / max(float(p.group(2)), 1.0) if p else np.nan,
            "cyc_free": 1.0 if str(r.get("vincolo_migliorino", "")).upper().startswith("LIBERO") else 0.0}


# ================================================================ dataset

def build_dataset() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    sig = pd.read_pickle(SIGNALS, compression="gzip")
    sig = sig[sig["mode"] == "proxy"].sort_values("ts").drop_duplicates(["symbol", "slot_t", "engine"], keep="first")
    print(f"candidati (dedup): {len(sig)}", flush=True)

    _, btc15, _ = load_symbol_bybit("BTCUSDT", WARM, END)
    btc_close_ns = (btc15.index + M15).asi8
    btc_c = btc15["close"].to_numpy()

    parts = []
    for sym in SYMBOLS:
        g = sig[sig["symbol"] == sym]
        if g.empty:
            continue
        m1, d15, _ = load_symbol_bybit(sym, WARM, END)
        F = _features_15m(sym, d15).select_dtypes(include=[np.number])
        F_ns = F.index.asi8
        h1 = _resample(d15, "1h")
        h1_close_ns = (h1.index + H1).asi8
        h1_c = h1["close"].to_numpy()
        m_idx = m1.index.asi8
        mo, mh, ml, mc = (m1[k].to_numpy() for k in ("open", "high", "low", "close"))
        rows, fidx, cyc = [], [], []
        for r in g.itertuples():
            T, P = r.slot_t.value, r.ts.value
            fi = asof_index(F_ns, T)
            k0 = int(np.searchsorted(m_idx, P, side="left"))
            if fi < 0 or k0 >= len(m_idx) or m_idx[k0] != P or len(m_idx) - k0 < 60:
                continue
            k1 = min(k0 + HORIZON_MIN, len(m_idx))
            sl, tp = float(r.sl_pct), float(r.tp_pct)
            rl, hold_l = label_trade(1, float(r.last_c), sl, tp, mo[k0:k1], mh[k0:k1], ml[k0:k1], mc[k0:k1])
            rs, hold_s = label_trade(-1, float(r.last_c), sl, tp, mo[k0:k1], mh[k0:k1], ml[k0:k1], mc[k0:k1])
            j1 = int(np.searchsorted(h1_close_ns, T, side="right"))
            cyc.append(cycle_features(h1_c[max(0, j1 - 720):j1], float(r.last_c), float(r.atr_pct)))
            b = asof_index(btc_close_ns, T)
            bret1 = btc_c[b] / btc_c[b - 4] - 1.0 if b >= 4 else np.nan
            bret4 = btc_c[b] / btc_c[b - 16] - 1.0 if b >= 16 else np.nan
            fidx.append(fi)
            rows.append({"ts": r.ts, "slot_t": r.slot_t, "symbol": sym, "engine": r.engine,
                         "orig_side": 1 if r.side == "LONG" else -1, "r_long": rl, "r_short": rs,
                         "hold_long": hold_l, "hold_short": hold_s, "sl_pct": sl, "tp_pct": tp,
                         "atr_pct": float(r.atr_pct), "chg24": float(r.chg24), "rome_hour": float(r.rome_hour),
                         "tm_block": float(bool(r.tm_block)), "macro": {"BULLISH": 1.0, "BEARISH": -1.0}.get(str(r.macro_bias), 0.0),
                         "btc_ret1h": bret1, "btc_ret4h": bret4, "regime": str(r.regime)})
        base = pd.DataFrame(rows)
        feats = F.iloc[fidx].reset_index(drop=True)
        parts.append(pd.concat([base, feats, pd.DataFrame(cyc)], axis=1))
        print(f"{sym}: {len(base)} candidati", flush=True)
    ds = pd.concat(parts, ignore_index=True).sort_values("ts").reset_index(drop=True)
    ds["regime"] = pd.factorize(ds["regime"])[0].astype(float)
    for e in ENGINES:
        ds[f"eng_{e}"] = (ds["engine"] == e).astype(float)
    ds.to_pickle(OUT / "dataset.pkl.gz", compression="gzip")
    print("dataset:", ds.shape, flush=True)


# ================================================================ modello walk-forward

META_COLS = {"ts", "slot_t", "symbol", "engine", "r_long", "r_short", "hold_long", "hold_short"}


def _regressor() -> HistGradientBoostingRegressor:
    return HistGradientBoostingRegressor(max_depth=3, learning_rate=0.05, max_iter=300, l2_regularization=0.1,
                                         min_samples_leaf=200, early_stopping=False, random_state=0)


def run_walk_forward() -> None:
    ds = pd.read_pickle(OUT / "dataset.pkl.gz", compression="gzip")
    X_cols = [c for c in ds.columns if c not in META_COLS]
    t0, t_end = ds["ts"].min(), ds["ts"].max()
    preds = []
    for tr_a, tr_b, te_a, te_b in walk_forward_windows(t0, t_end):
        tr = ds[(ds["ts"] >= tr_a) & (ds["ts"] < tr_b)]
        te = ds[(ds["ts"] >= te_a) & (ds["ts"] < te_b)]
        if len(tr) < 2000 or te.empty:
            continue
        # le etichette del train finiscono al piu' 6h dopo il loro ingresso: con 2g di embargo non toccano il test
        assert (tr["ts"] + pd.Timedelta(minutes=HORIZON_MIN)).max() < te_a
        m_l, m_s = _regressor().fit(tr[X_cols], tr["r_long"]), _regressor().fit(tr[X_cols], tr["r_short"])
        out = te[["ts", "symbol", "engine", "orig_side", "r_long", "r_short", "hold_long", "hold_short"]].copy()
        out["p_long"], out["p_short"] = m_l.predict(te[X_cols]), m_s.predict(te[X_cols])
        preds.append(out)
        print(f"fold test {te_a.date()}: train {len(tr)} test {len(te)}", flush=True)
    pd.concat(preds, ignore_index=True).to_pickle(OUT / "predictions.pkl.gz", compression="gzip")


# ================================================================ valutazione

def _take(df: pd.DataFrame, side: pd.Series) -> pd.DataFrame:
    d = df.assign(side=side.to_numpy())
    d = apply_symbol_cap(d, "side")
    long_ = d["side"] == 1
    net = np.where(long_, d["r_long"], d["r_short"])
    hold = np.where(long_, d["hold_long"], d["hold_short"])
    return pd.DataFrame({"ts": d["ts"], "symbol": d["symbol"], "net_ret": net / 100.0, "gross_ret": net / 100.0,
                         "r": net / 100.0 / 0.01, "exit_t": d["ts"] + pd.to_timedelta(hold, unit="m")})


def _stats(name: str, tr: pd.DataFrame) -> Dict[str, Any]:
    if len(tr) < 2:
        return {"variante": name, "n": int(len(tr))}
    r = tr["net_ret"]
    wins, loss = r[r > 0].sum(), -r[r <= 0].sum()
    b = bootstrap(tr)
    daily = (tr.set_index("exit_t")["net_ret"] * 0.10).resample("1D").sum()
    return {"variante": name, "n": int(len(tr)), "exp_net_pct": round(float(r.mean()) * 100, 3),
            "win_rate": round(float((r > 0).mean()), 3), "profit_factor": round(float(wins / loss), 3) if loss > 0 else None,
            "p_exp_gt_0": b.get("p_expectancy_gt_0"), "_daily": daily.to_numpy()}


def evaluate(stage: str) -> Dict[str, Any]:
    p = pd.read_pickle(OUT / "predictions.pkl.gz", compression="gzip")
    p = p[p["ts"] < SPLIT] if stage == "train" else p[p["ts"] >= SPLIT]
    rng = np.random.default_rng(0)
    model_side = pd.Series([choose_side(a, b) for a, b in zip(p["p_long"], p["p_short"])], index=p.index)
    all_side = pd.Series(np.where(p["p_long"] >= p["p_short"], 1, -1), index=p.index)
    rows = [_stats("modello (>= +0,10%)", _take(p, model_side)),
            _stats("modello senza soglia (info)", _take(p, all_side)),
            _stats("direzione originale del bot", _take(p, p["orig_side"])),
            _stats("direzione sempre opposta", _take(p, -p["orig_side"])),
            _stats("direzione casuale", _take(p, pd.Series(rng.choice([-1, 1], len(p)), index=p.index)))]
    agree = float((np.sign(p["p_long"] - p["p_short"]) == np.sign(p["r_long"] - p["r_short"])).mean())
    srs = [r["_daily"].mean() / r["_daily"].std(ddof=1) for r in rows if len(r.get("_daily", [])) > 2 and r["_daily"].std(ddof=1) > 0]
    var_sr = float(np.var(srs, ddof=1)) if len(srs) > 1 else 1e-4
    main = rows[0]
    d = main.get("_daily")
    main["dsr"] = round(deflated_sharpe_ratio(d, N_TRIALS_CUMULATIVE, var_sr), 3) if d is not None and len(d) > 2 else None
    for r in rows:
        r.pop("_daily", None)
    return {"stage": stage, "n_candidati_oos": int(len(p)), "accordo_segno_previsione_realta": round(agree, 3), "righe": rows,
            "passes": bool(main.get("n", 0) >= 200 and main.get("exp_net_pct", -1) > 0 and (main.get("p_exp_gt_0") or 0) >= 0.95)}


def report(stage: str) -> None:
    if stage == "holdout":
        tr = json.loads((OUT / "results_train.json").read_text())
        if not tr.get("passes"):
            print("Il modello non ha superato la selezione: la verifica NON viene aperta.")
            return
    res = evaluate(stage)
    print(f"== {stage} ==  candidati fuori campione: {res['n_candidati_oos']}  accordo segno previsione/realta': {res['accordo_segno_previsione_realta']}")
    print(pd.DataFrame(res["righe"]).to_string(index=False))
    if stage == "train":
        print("supera la selezione:", res["passes"])
    (OUT / f"results_{stage}.json").write_text(json.dumps(res, indent=1, default=str))


def main(argv: Optional[List[str]] = None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["build", "train", "holdout"])
    a = ap.parse_args(argv)
    if a.cmd == "build":
        build_dataset()
    elif a.cmd == "train":
        run_walk_forward()
        report("train")
    else:
        report("holdout")


if __name__ == "__main__":
    main()
