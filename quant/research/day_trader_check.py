"""Prova della skill day-trader da sola (piano approvato): la regola ORB funziona? Il Time Machine serve?

La skill (cartella `day_trader/`) e' una catena per fare day trading LONG su azioni USA con il breakout dell'opening range:
entry = prima barra 5m che CHIUDE sopra il massimo dei primi 15 minuti (09:45-15:30), stop a meta' del range, target 1R o 2R,
flat alle 15:55. Qui si usano le funzioni della skill stessa (`entry.evaluate`, `exit.compute`, `timemachine.time_machine`).

Fissato PRIMA dei risultati:
  - dati: grafici Yahoo 5m a 60 giorni (limite di Yahoo, ~41 sedute), solo sedute complete da 78 barre;
  - universo: l'elenco UNIVERSE qui sotto (Nasdaq Trader e' bloccato, lo scanner non puo' scaricare il suo);
  - 2 prove: target 1R e target 2R; stop a meta' range; ingresso all'APERTURA della barra dopo il trigger (non alla chiusura);
  - stop e target dentro la barra, se entrambi nella stessa barra vince lo stop; uscita a fine giornata alla chiusura della barra 15:50
    (equivale a `--until 15:55` del Time Machine); costi 3 bps per lato (assunzione), sensibilita' 0 e 6 bps;
  - "funziona" solo se: rendimento netto > 0, P(exp>0) >= 95% con bootstrap a blocchi PER GIORNO e media R maggiore degli ingressi
    casuali con la stessa distanza dello stop e lo stesso multiplo di R.
  Limite dichiarato: ~41 sedute, una sola fase di mercato; un esito positivo sarebbe solo indicativo.

Uso:  python -m quant.research.day_trader_check readme     # riproduce l'esempio TSLA del README della skill
      python -m quant.research.day_trader_check fetch      # scarica e mette in cache i grafici
      python -m quant.research.day_trader_check run        # prove B e C, scrive results.json
"""
from __future__ import annotations

import argparse
import datetime
import gzip
import importlib.util
import json
import os
import time
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
SKILL = ROOT / "day_trader"
OUT = Path(os.environ.get("DAY_TRADER_CHECK_OUT", ROOT / "reports" / "day_trader_check"))
CACHE = ROOT / "data" / "cache" / "yahoo_5m"

COST_BPS = 3.0
SENS_BPS = (0.0, 6.0)
LAST_SLOT = 76                 # barra 15:50-15:55: chiusura = prezzo delle 15:55
FIRST_ENTRY_SLOT, LAST_ENTRY_SLOT = 4, 72
TARGETS = (1, 2)
N_NULL = 20
TM_REPLAYS = 2000
MIN_SESSIONS = 20
BENCH = "SPY"

UNIVERSE = [
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "TSLA", "AVGO", "COST", "NFLX", "AMD", "ADBE", "PEP", "CSCO", "TMUS",
    "INTC", "QCOM", "TXN", "AMGN", "INTU", "AMAT", "HON", "ISRG", "BKNG", "LRCX", "PANW", "VRTX", "ADI", "MU", "KLAC",
    "SNPS", "CDNS", "REGN", "MDLZ", "GILD", "CRWD", "ABNB", "MELI", "PYPL", "MAR", "ORLY", "FTNT", "ADP", "MRVL", "CSX",
    "JPM", "BAC", "WFC", "C", "GS", "MS", "V", "MA", "AXP", "BRK-B", "SCHW", "BLK", "USB", "PNC", "COF",
    "XOM", "CVX", "COP", "SLB", "OXY", "EOG", "MPC", "PSX", "VLO", "HAL",
    "UNH", "JNJ", "LLY", "PFE", "MRK", "ABBV", "TMO", "ABT", "DHR", "BMY", "CVS", "MDT", "SYK", "ELV", "CI",
    "WMT", "HD", "LOW", "TGT", "NKE", "MCD", "SBUX", "KO", "PG", "DIS", "CMCSA", "T", "VZ", "PM", "MO", "CL", "KMB",
    "BA", "CAT", "DE", "GE", "UPS", "FDX", "LMT", "RTX", "NOC", "GD", "F", "GM", "UBER", "LYFT", "DAL", "UAL", "AAL",
    "SHOP", "COIN", "PLTR", "SNOW", "DDOG", "NET", "ROKU", "SOFI", "HOOD", "RIVN", "LCID", "NIO", "MARA", "RIOT", "SMCI",
    "ARM", "DELL", "ORCL", "CRM", "NOW", "IBM", "PYPL", "ZM", "DOCU", "TWLO", "ETSY", "EBAY", "CHWY", "DKNG", "RBLX",
]
UNIVERSE = list(dict.fromkeys(UNIVERSE))

_MODS: Dict[str, Any] = {}


def _load(folder: str, name: str):
    path = SKILL / folder / f"{name}.py"
    spec = importlib.util.spec_from_file_location("skill_" + name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def mods() -> Dict[str, Any]:
    if not _MODS:
        _MODS.update(entry=_load("trader-entry", "entry"), exit=_load("trader-exit", "exit"),
                     tm=_load("trader-timemachine", "timemachine"))
    return _MODS


# ================================================================ dati

def fetch_all(symbols: List[str]) -> Dict[str, str]:
    tm = mods()["tm"]
    CACHE.mkdir(parents=True, exist_ok=True)
    failed: Dict[str, str] = {}
    for s in symbols:
        f = CACHE / f"{s}.json"
        if f.exists():
            continue
        try:
            text = tm.fetch_chart(s)
        except Exception as e:  # noqa: BLE001 - la skill alza TMError, la rete altri errori
            failed[s] = str(e)[:120]
            continue
        f.write_text(text, encoding="utf-8")
        time.sleep(tm.PAUSE)
    return failed


def full_sessions(text: str, sym: str, now_utc: datetime.datetime) -> Dict[str, List[dict]]:
    """{data: 78 barre} delle sole sedute complete, nel formato interno della skill."""
    tm = mods()["tm"]
    _, bars, _ = tm.parse_bars(tm.chart_result(text, sym), now_utc)
    days = tm.split_sessions(bars)
    return {d: [s[i] for i in range(tm.SESSION_BARS)] for d, s in sorted(days.items()) if len(s) == tm.SESSION_BARS}


# ================================================================ esecuzione (funzioni pure, testate)

def simulate_long(bars: List[dict], s: int, stop: float, target: float, cost: float, last: int = LAST_SLOT) -> Optional[dict]:
    """Long a mercato all'apertura della barra `s`. Stop prima del target nella stessa barra; gap = apertura.

    R = rendimento netto dei costi / distanza dello stop in frazione del prezzo di ingresso. None se l'apertura e' gia' sotto lo stop.
    """
    e = bars[s]["o"]
    if e <= stop:
        return None
    px, why = None, "close"
    for i in range(s, last + 1):
        b = bars[i]
        if b["l"] <= stop:
            px, why = (b["o"] if b["o"] <= stop else stop), "stop"
            break
        if b["h"] >= target:
            px, why = (b["o"] if b["o"] >= target else target), "target"
            break
    if px is None:
        px = bars[last]["c"]
    risk = (e - stop) / e
    ret = px * (1 - cost) / (e * (1 + cost)) - 1.0
    return {"entry": e, "exit": px, "outcome": why, "ret": ret, "R": ret / risk, "risk_frac": risk, "slot": s}


def null_mean_r(bars: List[dict], risk_frac: float, mult: float, cost: float, rng: np.random.Generator, n: int = N_NULL) -> float:
    """R medio di `n` ingressi long a orario casuale con la stessa distanza dello stop e lo stesso multiplo di R."""
    rs = []
    for _ in range(n):
        s = int(rng.integers(FIRST_ENTRY_SLOT, LAST_ENTRY_SLOT + 1))
        e = bars[s]["o"]
        r = simulate_long(bars, s, e * (1 - risk_frac), e * (1 + mult * risk_frac), cost)
        if r:
            rs.append(r["R"])
    return float(np.mean(rs)) if rs else float("nan")


def bootstrap_by_day(dates: List[str], values: List[float], n_boot: int = 5000, seed: int = 0) -> Dict[str, Any]:
    """Ricampiona i GIORNI (i trade dello stesso giorno sono correlati). Restituisce P(media>0) e intervallo al 95%."""
    days = sorted(set(dates))
    idx = {d: i for i, d in enumerate(days)}
    sums, cnt = np.zeros(len(days)), np.zeros(len(days))
    for d, v in zip(dates, values):
        sums[idx[d]] += v
        cnt[idx[d]] += 1
    rng = np.random.default_rng(seed)
    pick = rng.integers(0, len(days), (n_boot, len(days)))
    means = sums[pick].sum(1) / np.maximum(cnt[pick].sum(1), 1)
    return {"p_mean_gt_0": float((means > 0).mean()), "ci95": [float(np.percentile(means, 2.5)), float(np.percentile(means, 97.5))],
            "n_days": len(days)}


def summarize_r(trades: List[dict], key: str = "R") -> Dict[str, Any]:
    r = np.array([t[key] for t in trades], dtype=float)
    if len(r) == 0:
        return {"n": 0}
    wins, loss = r[r > 0].sum(), -r[r <= 0].sum()
    return {"n": int(len(r)), "exp_R": round(float(r.mean()), 4), "exp_pct": round(float(np.mean([t["ret"] for t in trades])) * 100, 4),
            "win_rate": round(float((r > 0).mean()), 4), "profit_factor": round(float(wins / loss), 3) if loss > 0 else None,
            "target": sum(t["outcome"] == "target" for t in trades), "stop": sum(t["outcome"] == "stop" for t in trades),
            "close": sum(t["outcome"] == "close" for t in trades)}


# ================================================================ segnali con le funzioni della skill

def signals_for(text: str, sym: str, now_utc: datetime.datetime) -> List[dict]:
    """Un segnale per giorno in cui `entry.evaluate` dice 'triggered' (sedute complete)."""
    m = mods()
    en = m["entry"]
    sessions = full_sessions(text, sym, now_utc)
    chart = en.parse_chart(text, sym)
    by_day: Dict[str, List[dict]] = {}
    for b in chart["bars"]:
        by_day.setdefault(en.to_eastern(en.utc_of(b["t"])).date().isoformat(), []).append(b)
    out = []
    for d, bars in sessions.items():
        day_chart = {"symbol": chart["symbol"], "bars": by_day.get(d, []), "prev_close": None, "data_time": None}
        end = en.eastern_to_utc(datetime.datetime.combine(datetime.date.fromisoformat(d), datetime.time(16, 0)))
        res = en.evaluate(day_chart, end, setup="orb", or_minutes=15, interval="5m")
        if res["status"] != "triggered":
            continue
        trig, orr = res["trigger"], res["opening_range"]
        out.append({"date": d, "bars": bars, "slot": int(trig["bar_index"]), "trig_close": float(trig["close"]),
                    "or_high": float(orr["high"]), "or_low": float(orr["low"])})
    return out


def plan_levels(sig: dict, r_mult: int) -> Optional[Tuple[float, float]]:
    """(stop, target) con `exit.compute` (stop a meta' range, target R). None se la skill rifiuta il piano."""
    ex = mods()["exit"]
    try:
        p = ex.compute(sig["trig_close"], "or_mid", None, "r", Decimal(str(r_mult)), sig["or_high"], sig["or_low"])
    except ex.PlanError:
        return None
    return float(p["stop"]), float(p["target"])


def tm_as_of(text: str, sym: str, sig: dict, stop: float, target: float) -> Optional[dict]:
    """Verdetto del Time Machine usando SOLO le barre fino alla chiusura della barra del trigger."""
    m = mods()
    tm, en = m["tm"], m["entry"]
    close_min = tm.OPEN_MIN + 5 * (sig["slot"] + 1)
    now = en.eastern_to_utc(datetime.datetime.combine(datetime.date.fromisoformat(sig["date"]),
                                                      datetime.time(close_min // 60, close_min % 60)))
    try:
        plan = tm.normalize_plan({"symbol": sym, "side": "buy", "date": sig["date"], "entry": sig["trig_close"], "stop": stop,
                                  "target": target, "entry_time": tm.clock12(close_min), "setup": "orb", "stop_rule": "or_mid",
                                  "opening_range": {"minutes": 15, "high": sig["or_high"], "low": sig["or_low"]}})
        doc = tm.time_machine(text, plan, now, replays=TM_REPLAYS, seed=19, until="15:55")
    except tm.TMError:
        return None
    mc = doc["mc"]
    lv = tm.lean(mc)
    gap = lv[0] if lv else None
    cls = "nessuno" if gap is None else ("favorevole" if gap >= tm.COIN_FLIP else "sfavorevole" if gap <= -tm.COIN_FLIP else "coin flip")
    return {"cls": cls, "gap": gap, "share": lv[1] if lv else None, "p_target": mc["p_target"], "p_stop": mc["p_stop"],
            "verdict": doc["verdict"], "pool_to": mc["pool_to"]}


# ================================================================ comandi

def readme_check() -> Dict[str, Any]:
    """Riproduce l'esempio TSLA del README con le funzioni della skill e le sue fixture."""
    m = mods()
    en, ex, tm = m["entry"], m["exit"], m["tm"]
    fx = SKILL / "tests" / "fixtures"
    text = (fx / "trader-entry" / "TSLA-2026-10-19-5m.json").read_text(encoding="utf-8")
    chart = en.parse_chart(text, "TSLA")
    now = en.eastern_to_utc(datetime.datetime(2026, 10, 19, 10, 15))
    res = en.evaluate(chart, now, setup="orb", or_minutes=15, interval="5m")
    trig, orr = res["trigger"], res["opening_range"]
    plan = ex.compute(trig["close"], "or_mid", None, "r", Decimal("1"), orr["high"], orr["low"])
    with gzip.open(fx / "trader-timemachine" / "TSLA-60d5m.json.gz", "rt", encoding="utf-8") as fh:
        tm_text = fh.read()
    raw = {"symbol": "TSLA", "side": "buy", "date": "2026-10-19", "entry": float(trig["close"]), "stop": float(plan["stop"]),
           "target": float(plan["target"]), "entry_time": "10:15 AM", "setup": "orb", "stop_rule": "or_mid",
           "opening_range": {"minutes": 15, "high": float(orr["high"]), "low": float(orr["low"])}}
    doc = tm.time_machine(tm_text, tm.normalize_plan(raw), now, replays=10000, seed=19)
    mc, hist = doc["mc"], doc["history"]
    got = {"trigger_price": float(trig["close"]), "or_high": float(orr["high"]), "or_low": float(orr["low"]),
           "stop": float(plan["stop"]), "target": float(plan["target"]), "p_target": round(100 * mc["p_target"], 1),
           "p_stop": round(100 * mc["p_stop"], 1), "p_neither": round(100 * mc["p_neither"], 1),
           "history_fired": hist["triggered"], "history_target": hist["target"], "history_stop": hist["stop"],
           "history_neither": hist["close"], "verdict": doc["verdict"]}
    expected = {"trigger_price": 364.18, "or_high": 362.18, "or_low": 354.47, "stop": 358.32, "target": 370.04,
                "p_target": 29.4, "p_stop": 25.5, "p_neither": 45.1, "history_fired": 33, "history_target": 13,
                "history_stop": 15, "history_neither": 5}
    checks = {k: abs(float(got[k]) - float(v)) < 0.051 for k, v in expected.items()}
    out = {"expected_from_readme": expected, "got": got, "match": checks, "all_match": all(checks.values())}
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "readme_check.json").write_text(json.dumps(out, indent=1))
    return out


def run() -> Dict[str, Any]:
    OUT.mkdir(parents=True, exist_ok=True)
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)
    per_variant: Dict[int, List[dict]] = {r: [] for r in TARGETS}
    refused = {r: 0 for r in TARGETS}
    texts: Dict[str, str] = {}
    skipped = []
    for sym in UNIVERSE:
        f = CACHE / f"{sym}.json"
        if not f.exists():
            skipped.append(sym)
            continue
        texts[sym] = f.read_text(encoding="utf-8")
        try:
            sigs = signals_for(texts[sym], sym, now)
        except Exception:  # noqa: BLE001 - ticker con dati mancanti o rinominato
            skipped.append(sym)
            continue
        sorted_days = sorted(full_sessions(texts[sym], sym, now))
        for sg in sigs:
            prior = sorted_days.index(sg["date"])
            for r_mult in TARGETS:
                lv = plan_levels(sg, r_mult)
                if lv is None:
                    refused[r_mult] += 1
                    continue
                stop, target = lv
                res = {c: simulate_long(sg["bars"], sg["slot"] + 1, stop, target, c / 1e4) for c in (COST_BPS, *SENS_BPS)}
                if res[COST_BPS] is None:
                    continue
                rng = np.random.default_rng(abs(hash((sym, sg["date"], r_mult))) % (2 ** 32))
                t = {"sym": sym, "date": sg["date"], "slot": sg["slot"], "stop": stop, "target": target, "prior_sessions": prior,
                     **res[COST_BPS], "null_R": null_mean_r(sg["bars"], res[COST_BPS]["risk_frac"], r_mult, COST_BPS / 1e4, rng),
                     "R_cost0": res[0.0]["R"] if res[0.0] else None, "R_cost6": res[6.0]["R"] if res[6.0] else None}
                if prior >= MIN_SESSIONS:
                    t["tm"] = tm_as_of(texts[sym], sym, sg, stop, target)
                per_variant[r_mult].append(t)
        print(f"{sym}: segnali {len(sigs)}", flush=True)

    spy = None
    if (CACHE / f"{BENCH}.json").exists():
        sess = full_sessions((CACHE / f"{BENCH}.json").read_text(encoding="utf-8"), BENCH, now)
        days = sorted(sess)
        spy = {"from": days[0], "to": days[-1], "return_pct": round((sess[days[-1]][-1]["c"] / sess[days[0]][0]["o"] - 1) * 100, 2)}

    result: Dict[str, Any] = {"universe_n": len(UNIVERSE), "skipped": skipped, "refused_by_skill": refused, "spy_buy_hold": spy,
                              "cost_bps": COST_BPS, "variants": {}}
    for r_mult, trades in per_variant.items():
        dates = [t["date"] for t in trades]
        s = summarize_r(trades)
        boot = bootstrap_by_day(dates, [t["R"] for t in trades])
        null = float(np.nanmean([t["null_R"] for t in trades])) if trades else float("nan")
        days = sorted(set(dates))
        half = len(days) // 2
        first = [t for t in trades if t["date"] in days[:half]]
        second = [t for t in trades if t["date"] in days[half:]]
        v: Dict[str, Any] = {"summary": s, "bootstrap_by_day": boot, "null_exp_R": round(null, 4),
                             "first_half": summarize_r(first), "second_half": summarize_r(second),
                             "sens": {"cost0_exp_R": round(float(np.mean([t["R_cost0"] for t in trades if t["R_cost0"] is not None])), 4),
                                      "cost6_exp_R": round(float(np.mean([t["R_cost6"] for t in trades if t["R_cost6"] is not None])), 4)}
                             if trades else {}}
        v["works"] = bool(s.get("n", 0) > 0 and s["exp_R"] > 0 and boot["p_mean_gt_0"] >= 0.95 and s["exp_R"] > null)
        # Time Machine
        tmt = [t for t in trades if t.get("tm")]
        classes: Dict[str, Any] = {}
        for c in ("favorevole", "coin flip", "sfavorevole", "nessuno"):
            sub = [t for t in tmt if t["tm"]["cls"] == c]
            classes[c] = summarize_r(sub)
        cal = []
        decided = [t for t in tmt if t["tm"]["share"] is not None and t["outcome"] in ("target", "stop")]
        if len(decided) >= 50:
            shares = np.array([t["tm"]["share"] for t in decided])
            edges = np.quantile(shares, [0, .2, .4, .6, .8, 1.0])
            for a, b in zip(edges[:-1], edges[1:]):
                sub = [t for t in decided if a <= t["tm"]["share"] <= b]
                cal.append({"previsto_target_prima": round(float(np.mean([t["tm"]["share"] for t in sub])), 3),
                            "reale_target_prima": round(float(np.mean([t["outcome"] == "target" for t in sub])), 3), "n": len(sub)})
        v["time_machine"] = {"trades_with_verdict": len(tmt), "by_class": classes, "calibration": cal,
                             "max_pool_date": max((t["tm"]["pool_to"] for t in tmt), default=None)}
        result["variants"][f"{r_mult}R"] = v
        trades_light = [{k: x for k, x in t.items() if k not in ("tm",)} for t in trades]
        (OUT / f"trades_{r_mult}R.json").write_text(json.dumps(trades_light))
    (OUT / "results.json").write_text(json.dumps(result, indent=1, default=str))
    return result


def main(argv: Optional[List[str]] = None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["readme", "fetch", "run"])
    a = ap.parse_args(argv)
    if a.cmd == "readme":
        print(json.dumps(readme_check(), indent=1))
    elif a.cmd == "fetch":
        failed = fetch_all(UNIVERSE + [BENCH])
        print(f"scaricati/in cache: {len(UNIVERSE) + 1 - len(failed)}, falliti: {failed}")
    else:
        res = run()
        for k, v in res["variants"].items():
            print(k, v["summary"], v["bootstrap_by_day"], "null", v["null_exp_R"], "funziona:", v["works"])


if __name__ == "__main__":
    main()
