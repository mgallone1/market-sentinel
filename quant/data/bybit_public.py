"""Dati storici pubblici Bybit (stesso exchange del bot live).

L'API REST Bybit e' geo-bloccata dal container di ricerca (403), ma gli archivi pubblici no:

- trade tick:   https://public.bybit.com/trading/<SYM>/<SYM><YYYY-MM-DD>.csv.gz
- order book:   https://quote-saver.bycsi.com/orderbook/linear/<SYM>/<YYYY-MM-DD>_<SYM>_ob500.data.zip
                (snapshot + delta, 500 livelli; dal 2025 circa `ob200`, 200 livelli)

Ogni giorno viene scaricato, ridotto a barre da 1 minuto e salvato in cache; il file grezzo viene cancellato
subito (sono decine/centinaia di MB al giorno).

Colonne per minuto (indice = inizio del minuto, UTC):
- trade: open, high, low, close, volume, taker_buy_volume, cvd50_buy, cvd50_sell
  cvd50_* = volume buy/sell degli ultimi 50 trade eseguiti prima della FINE del minuto, come
  `BybitExecutionService.get_cumulative_volume_delta(limit=50)` chiamato in quell'istante.
- order book: obi15, bid15, ask15 = imbalance (bid-ask)/(bid+ask) sui primi 15 livelli allo stato del libro alla
  FINE del minuto, come `get_orderbook_imbalance(limit=15)`.
"""
from __future__ import annotations

import logging
import os
import tempfile
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

log = logging.getLogger(__name__)

TRADES_URL = "https://public.bybit.com/trading/{sym}/{sym}{day}.csv.gz"
SPOT_URL = "https://public.bybit.com/spot/{sym}/{sym}_{day}.csv.gz"
OB_URLS = (
    "https://quote-saver.bycsi.com/orderbook/linear/{sym}/{day}_{sym}_ob500.data.zip",
    "https://quote-saver.bycsi.com/orderbook/linear/{sym}/{day}_{sym}_ob200.data.zip",  # file recenti
)
CACHE = Path(__file__).resolve().parents[2] / "data" / "cache"
TRADES_CACHE = CACHE / "bybit_trades_1m"
OB_CACHE = CACHE / "bybit_ob15_1m"
SPOT_CACHE = CACHE / "bybit_spot_1m"
TMP_DIR = Path(os.environ.get("BYBIT_TMP_DIR", tempfile.gettempdir()))
CVD_WINDOW = 50
OB_LEVELS = 15
_EMPTY = "EMPTY"  # marcatore cache per giorno assente (404): non riscaricare


def _download(url: str, dest: Path, timeout: float = 300.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r, open(dest, "wb") as f:
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
        return True
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return False
        raise


def _cache_file(root: Path, sym: str, day: str) -> Path:
    return root / sym / f"{day}.pkl.gz"


def _read_day(root: Path, sym: str, day: str):
    p = _cache_file(root, sym, day)
    if not p.exists():
        return None
    df = pd.read_pickle(p, compression="gzip")
    return df


def _write_day(root: Path, sym: str, day: str, df: pd.DataFrame) -> None:
    p = _cache_file(root, sym, day)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    df.to_pickle(tmp, compression="gzip")
    tmp.replace(p)


# ----------------------------------------------------------------------------------------------- trades

def trades_to_minutes(ts: np.ndarray, side_buy: np.ndarray, size: np.ndarray, price: np.ndarray,
                      day_start: pd.Timestamp) -> pd.DataFrame:
    """Riduce i trade di un giorno a barre 1m + CVD degli ultimi 50 trade a fine minuto."""
    order = np.argsort(ts, kind="stable")
    ts, side_buy, size, price = ts[order], side_buy[order], size[order], price[order]
    minute = np.floor(ts / 60.0).astype(np.int64)
    df = pd.DataFrame({"m": minute, "p": price, "q": size, "b": np.where(side_buy, size, 0.0)})
    g = df.groupby("m", sort=True)
    bars = pd.DataFrame({
        "open": g["p"].first(), "high": g["p"].max(), "low": g["p"].min(), "close": g["p"].last(),
        "volume": g["q"].sum(), "taker_buy_volume": g["b"].sum(),
    })
    m0 = int(day_start.value // 60_000_000_000)
    full = np.arange(m0, m0 + 1440, dtype=np.int64)
    bars = bars.reindex(full)
    # minuti senza trade: prezzo piatto all'ultimo close, volume 0
    bars["close"] = bars["close"].ffill()
    for c in ("open", "high", "low"):
        bars[c] = bars[c].fillna(bars["close"])
    bars[["volume", "taker_buy_volume"]] = bars[["volume", "taker_buy_volume"]].fillna(0.0)
    # CVD-50 a fine minuto
    cb = np.concatenate([[0.0], np.cumsum(np.where(side_buy, size, 0.0))])
    cs = np.concatenate([[0.0], np.cumsum(np.where(side_buy, 0.0, size))])
    ends = (full + 1) * 60.0
    k = np.searchsorted(ts, ends, side="left")  # n. trade con ts < fine minuto
    lo = np.maximum(k - CVD_WINDOW, 0)
    bars["cvd50_buy"] = cb[k] - cb[lo]
    bars["cvd50_sell"] = cs[k] - cs[lo]
    bars.index = pd.to_datetime(full * 60, unit="s", utc=True).as_unit("ns")
    bars.index.name = "ts"
    return bars.dropna(subset=["close"])


def _trades_day(sym: str, day: str) -> str:
    if _cache_file(TRADES_CACHE, sym, day).exists():
        return "cached"
    tmp = TMP_DIR / f"bybit_tr_{sym}_{day}.csv.gz"
    try:
        if not _download(TRADES_URL.format(sym=sym, day=day), tmp):
            _write_day(TRADES_CACHE, sym, day, pd.DataFrame())
            return "missing"
        df = pd.read_csv(tmp, usecols=["timestamp", "side", "size", "price"],
                         dtype={"timestamp": "float64", "side": "string", "size": "float64", "price": "float64"})
        bars = trades_to_minutes(df["timestamp"].to_numpy(), (df["side"] == "Buy").to_numpy(),
                                 df["size"].to_numpy(), df["price"].to_numpy(), pd.Timestamp(day, tz="UTC"))
        _write_day(TRADES_CACHE, sym, day, bars)
        return "ok"
    finally:
        tmp.unlink(missing_ok=True)


# ----------------------------------------------------------------------------------------------- spot (per il funding)

def _spot_day(sym: str, day: str) -> str:
    if _cache_file(SPOT_CACHE, sym, day).exists():
        return "cached"
    tmp = TMP_DIR / f"bybit_spot_{sym}_{day}.csv.gz"
    try:
        if not _download(SPOT_URL.format(sym=sym, day=day), tmp):
            _write_day(SPOT_CACHE, sym, day, pd.DataFrame())
            return "missing"
        df = pd.read_csv(tmp, usecols=["timestamp", "price"], dtype={"timestamp": "int64", "price": "float64"})
        ts = df["timestamp"].to_numpy()
        ts = ts / 1000.0 if ts.max() > 1e11 else ts.astype(float)  # ms -> s
        m = pd.Series(df["price"].to_numpy(), index=np.floor(ts / 60.0).astype(np.int64)).groupby(level=0).last()
        m0 = int(pd.Timestamp(day, tz="UTC").value // 60_000_000_000)
        m = m.reindex(np.arange(m0, m0 + 1440, dtype=np.int64)).ffill()
        out = pd.DataFrame({"spot_close": m.to_numpy()},
                           index=pd.to_datetime(m.index.to_numpy() * 60, unit="s", utc=True).as_unit("ns"))
        out.index.name = "ts"
        _write_day(SPOT_CACHE, sym, day, out.dropna())
        return "ok"
    finally:
        tmp.unlink(missing_ok=True)


def estimate_funding(perp_close: pd.Series, spot_close: pd.Series, interest: float = 0.0001,
                     clamp: float = 0.0005, cap: float = 0.0075, hours: int = 8) -> pd.Series:
    """Funding Bybit stimato con la formula ufficiale, da prezzi Bybit perp e spot al minuto.

    F = P + clamp(I - P, -0.05%, +0.05%), P = media pesata linearmente (pesi 1..n) del premium index al minuto
    nelle `hours` ore precedenti il settlement (00/08/16 UTC). Il premium index Bybit usa impact bid/ask e un
    indice multi-exchange: qui premium = (perp - spot Bybit) / spot Bybit. Stima, non il dato ufficiale
    (l'API storica Bybit e' geo-bloccata e gli archivi pubblici non contengono il funding USDT).
    Indice = istante del settlement, valore = tasso (frazione) pagato dai long se positivo.
    """
    j = pd.concat([perp_close.rename("p"), spot_close.rename("s")], axis=1).dropna()
    prem = (j["p"] - j["s"]) / j["s"]
    if prem.empty:
        return pd.Series(dtype=float)
    first = prem.index[0].ceil(f"{hours}h")
    settle = pd.date_range(first, prem.index[-1], freq=f"{hours}h", tz="UTC")
    vals, idx = [], []
    for T in settle:
        w = prem.loc[(prem.index >= T - pd.Timedelta(hours=hours)) & (prem.index < T)]
        if len(w) < 60 * hours * 0.5:
            continue
        wt = np.arange(1, len(w) + 1, dtype=float)
        P = float(np.dot(w.to_numpy(), wt) / wt.sum())
        F = P + float(np.clip(interest - P, -clamp, clamp))
        vals.append(float(np.clip(F, -cap, cap)))
        idx.append(T)
    return pd.Series(vals, index=pd.DatetimeIndex(idx).as_unit("ns"), name="funding_rate")


# ----------------------------------------------------------------------------------------------- order book

def replay_orderbook_minutes(lines, levels: int = OB_LEVELS) -> pd.DataFrame:
    """Ricostruisce il libro da snapshot+delta e registra lo stato top-N a ogni confine di minuto.

    Il valore del minuto m e' lo stato dopo tutti i messaggi con ts < fine del minuto m. Gli aggiornamenti di un
    minuto vengono applicati in blocco (dict.update conserva l'ultimo per livello, nell'ordine dei messaggi).
    """
    try:
        import orjson
        loads = orjson.loads
    except ImportError:  # pragma: no cover
        import json
        loads = json.loads
    bids: dict = {}
    asks: dict = {}
    bl: list = []
    al: list = []
    rows = []
    boundary = None

    def _flush():
        nonlocal bl, al
        if bl:
            bids.update(bl)
            bl = []
        if al:
            asks.update(al)
            al = []

    def _snap(edge_ms):
        nonlocal bids, asks
        bids = {p: q for p, q in bids.items() if float(q) != 0.0}
        asks = {p: q for p, q in asks.items() if float(q) != 0.0}
        bb = sorted(bids, key=float, reverse=True)[:levels]
        aa = sorted(asks, key=float)[:levels]
        bv = float(sum(float(bids[p]) for p in bb))
        av = float(sum(float(asks[p]) for p in aa))
        tot = bv + av
        rows.append((edge_ms - 60_000, (bv - av) / tot if tot > 0 else 0.0, bv, av))

    for line in lines:
        m = loads(line)
        ts = int(m["ts"])
        if boundary is None:
            boundary = (ts // 60_000 + 1) * 60_000
        if ts >= boundary:
            _flush()
            while ts >= boundary:
                if bids or asks:
                    _snap(boundary)
                boundary += 60_000
        d = m["data"]
        if m.get("type") == "snapshot":
            bl, al = [], []
            bids = dict(d.get("b", []))
            asks = dict(d.get("a", []))
            continue
        bl.extend(d.get("b", []))
        al.extend(d.get("a", []))
    _flush()
    if boundary is not None and (bids or asks):
        _snap(boundary)
    if not rows:
        return pd.DataFrame(columns=["obi15", "bid15", "ask15"])
    out = pd.DataFrame(rows, columns=["t", "obi15", "bid15", "ask15"])
    out.index = pd.DatetimeIndex(pd.to_datetime(out.pop("t"), unit="ms", utc=True)).as_unit("ns")
    out.index.name = "ts"
    return out[~out.index.duplicated(keep="last")]


def _ob_day(sym: str, day: str) -> str:
    if _cache_file(OB_CACHE, sym, day).exists():
        return "cached"
    tmp = TMP_DIR / f"bybit_ob_{sym}_{day}.zip"
    try:
        if not any(_download(u.format(sym=sym, day=day), tmp) for u in OB_URLS):
            _write_day(OB_CACHE, sym, day, pd.DataFrame())
            return "missing"
        with zipfile.ZipFile(tmp) as z, z.open(z.namelist()[0]) as f:
            out = replay_orderbook_minutes(f)
        _write_day(OB_CACHE, sym, day, out)
        return "ok"
    finally:
        tmp.unlink(missing_ok=True)


# ----------------------------------------------------------------------------------------------- API

_ROOTS = {"trades": TRADES_CACHE, "ob": OB_CACHE, "spot": SPOT_CACHE}


def _days(start, end, every: int = 1) -> list[str]:
    days = pd.date_range(pd.Timestamp(start).normalize(), pd.Timestamp(end).normalize(), freq="D")
    return [d.strftime("%Y-%m-%d") for d in days[::max(1, int(every))]]


def _job(args):
    kind, sym, day = args
    try:
        fn = {"trades": _trades_day, "ob": _ob_day, "spot": _spot_day}[kind]
        return kind, sym, day, fn(sym, day)
    except Exception as e:  # noqa: BLE001  (rete: si riprova al prossimo lancio)
        return kind, sym, day, f"error: {e}"


def download(kind: str, symbols, start, end, workers: int = 4, progress_every: int = 50, every: int = 1) -> dict:
    """Scarica e riduce in cache i giorni mancanti (uno ogni `every`). Ritorna il conteggio degli esiti."""
    jobs = [(kind, s, d) for d in _days(start, end, every) for s in symbols
            if not _cache_file(_ROOTS[kind], s, d).exists()]
    counts: dict[str, int] = {}
    with ProcessPoolExecutor(max_workers=workers) as ex:
        for i, (_, sym, day, status) in enumerate(ex.map(_job, jobs), 1):
            key = status if not status.startswith("error") else "error"
            counts[key] = counts.get(key, 0) + 1
            if key == "error":
                log.warning("%s %s %s %s", kind, sym, day, status)
            if i % progress_every == 0 or i == len(jobs):
                print(f"[{kind}] {i}/{len(jobs)} {counts}", flush=True)
    return counts


def available_days(kind: str, symbol: str) -> list[str]:
    """Giorni in cache con dati (esclusi i marcatori di giorno mancante)."""
    root = _ROOTS[kind] / symbol
    if not root.exists():
        return []
    return sorted(p.name[:10] for p in root.glob("*.pkl.gz") if p.stat().st_size > 200)


def load(kind: str, symbol: str, start, end) -> pd.DataFrame:
    root = _ROOTS[kind]
    parts = []
    for d in _days(start, end):
        df = _read_day(root, symbol, d)
        if df is not None and len(df):
            parts.append(df)
    if not parts:
        return pd.DataFrame()
    out = pd.concat(parts).sort_index()
    out.index = pd.DatetimeIndex(out.index).as_unit("ns")  # stessa risoluzione dei dati Binance (asi8 in ns)
    return out[~out.index.duplicated(keep="last")]


def resample_bars(m1: pd.DataFrame, rule: str) -> pd.DataFrame:
    """Barre OHLCV (+taker) a intervallo `rule` dalle barre 1m Bybit."""
    agg = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum", "taker_buy_volume": "sum"}
    out = m1[list(agg)].resample(rule, label="left", closed="left").agg(agg)
    return out.dropna(subset=["close"])


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Scarica dati pubblici Bybit (trade -> 1m+CVD50, order book -> OBI15)")
    ap.add_argument("kind", choices=["trades", "ob", "spot"])
    ap.add_argument("--symbols", default="BTCUSDT,ETHUSDT,SOLUSDT,LINKUSDT,AVAXUSDT,XRPUSDT,ADAUSDT,SUIUSDT,NEARUSDT,DOGEUSDT")
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--every", type=int, default=1, help="un giorno ogni N (order book: file molto grandi)")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO)
    print(download(a.kind, a.symbols.split(","), a.start, a.end, workers=a.workers, every=a.every))
