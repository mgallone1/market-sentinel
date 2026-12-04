"""CryptoTrendDaily: trend giornaliero long/flat su BTC ed ETH, volatilita' gestita (paper). Candidata della ricerca notturna.

Regola (quant/research/overnight/h5_crypto_trend.py, SMA50, fissata prima dei risultati): a ogni chiusura giornaliera (00:00 UTC),
per ogni moneta, se close > media 50 giorni -> peso = min(1, 60% / vol annualizzata 30g), altrimenti 0; portafoglio = media
delle monete. Dimensionamento: ALLOC = 0.35 del capitale (il resto resta in liquidita'), scelto per tenere il drawdown
dell'holdout 2020-2026 entro ~-22% (a piena dimensione era -53%).
Expected (holdout 2020-2026, a dimensione 0.35, costi 13 bps per lato): CAGR ~18%, Sharpe ~1.37 (giorni da 365).
Conferma su 8 monete mai usate: Sharpe sopra il buy & hold, P(media>0) 99%. Report: reports/OVERNIGHT_RESULT.md.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from quant.core import CostModel
from quant.lab.base import Decision, Expected, Instrument, Target
from quant.lab.strategies._util import closed_bars, utc
from quant.research.overnight.h5_crypto_trend import VOL_TGT

COINS = ["BTC-USD", "ETH-USD"]
SMA_N, ALLOC = 50, 0.35


def trend_weights(px: pd.DataFrame, n: int = SMA_N) -> pd.Series:
    """Pesi dell'ultima barra chiusa (stessa formula di h5_crypto_trend.weights), prima del dimensionamento ALLOC."""
    r = px.pct_change(fill_method=None)
    vol = r.rolling(30).std().iloc[-1] * np.sqrt(365)
    sma = px.rolling(n).mean().iloc[-1]
    last = px.iloc[-1]
    on = (last > sma) & sma.notna()
    w = (on.astype(float) * (VOL_TGT / vol).clip(upper=1.0)).fillna(0.0)
    avail = int(sma.notna().sum())
    return w / avail if avail else w * 0.0


class CryptoTrendDaily:
    name = "crypto_trend_daily"
    version = "1.0"
    schedule = "10 0 * * *"
    capital = 100_000.0
    expected = Expected(sharpe=1.37, mean_period_return=(1.18 ** (1 / 365) - 1), std_period_return=0.35 * 0.022,
                        period="day", source_report="reports/OVERNIGHT_RESULT.md")
    lookback_days = 200

    def __init__(self):
        self.instruments = {c: Instrument(f"YAHOO:{c}", "yahoo", c, CostModel(taker_fee=0.001, slippage_bps=3.0)) for c in COINS}

    def decide(self, now_utc, data) -> Decision:
        now = utc(now_utc)
        px = {}
        for c in COINS:
            try:
                b = closed_bars(data.bars("yahoo", c, "1d", self.lookback_days, now), now, 24)
            except Exception:  # noqa: BLE001
                continue
            if len(b) > SMA_N + 30:
                s = b["close"].copy()
                s.index = s.index.tz_localize(None).normalize()
                px[c] = s[~s.index.duplicated()]
        if not px:
            return Decision(self.name, self.version, now.isoformat(), [], note="dati insufficienti")
        df = pd.DataFrame(px).sort_index()
        w = trend_weights(df)
        targets = []
        for c in df.columns:
            sma = float(df[c].rolling(SMA_N).mean().iloc[-1])
            on = float(df[c].iloc[-1]) > sma
            targets.append(Target(self.instruments[c], float(w[c]) * ALLOC,
                                  f"close {df[c].iloc[-1]:.2f} {'>' if on else '<='} SMA{SMA_N} {sma:.2f} -> peso {w[c] * ALLOC:.3f}",
                                  {"sma": sma, "trend_on": bool(on), "weight_pre_alloc": float(w[c]), "alloc": ALLOC}))
        return Decision(self.name, self.version, now.isoformat(), targets,
                        note=f"esposizione totale {float(w.sum()) * ALLOC:.2f} del capitale")
