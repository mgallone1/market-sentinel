# Ricerca notturna: risultato

**In breve:** delle 8 prove fissate in anticipo nessuna ha passato TUTTI i cancelli scritti prima di iniziare. La migliore
candidata è il **trend giornaliero su BTC/ETH (media 50 giorni, volatilità gestita, long o liquidità)**. Ha superato tutti i
controlli statistici, è stata confermata su 8 monete mai usate e fallisce solo il limite di drawdown a piena dimensione
(si risolve mettendoci il 35% del capitale). Non è una garanzia: il prossimo passo è provarla in paper (senza soldi veri).

## Le 8 prove (registro: `reports/nightly/trials.json`; codice: `quant/research/nightly/`)
| Prova | Idea | Esito | Perché |
|---|---|---|---|
| H1 | `tsmom_monthly` su 1991-2005 (dati mai usati) | quasi | +16% annuo, Sharpe in eccesso 1,23, DSR 0,99; drawdown −25,9% (limite −25%) con leva 1,8x |
| H1b | stessa regola senza leva | no | ok 1991-2005; 2006-2026 Sharpe 0,64 (DSR 0,57); 1986-1990 leggermente negativa |
| H2 | filtro trend 10 mesi su S&P 500 | no | Sharpe 0,55 vs 0,50 del buy & hold: troppo poco (DSR 0,37) |
| H3 | S&P 500 a volatilità gestita | no | selezione non migliore del buy & hold; drawdown −43% |
| H4a/H4b | funding carry con funding VERO Binance | no | dal 2025-07 il funding è sceso (BTC 4%, SOL 0%): commissioni ≈ incasso, rende meno del T-bill |
| **H5a** | **trend BTC/ETH, SMA50** | **migliore** | tutti i cancelli statistici sì; drawdown −53% a piena dimensione (buy & hold −76%) |
| H5b | trend BTC/ETH, SMA200 | no | DSR 0,81 e drawdown −38% |

## La candidata: trend giornaliero BTC/ETH (SMA50)
Regola: ogni giorno alle 00:00 UTC, per BTC ed ETH: se il prezzo è sopra la media degli ultimi 50 giorni → comprato, con peso
= min(1, 60% / volatilità degli ultimi 30 giorni); altrimenti liquidità. Costi 0,13% per lato inclusi (≈40 operazioni l'anno).

Holdout 2020 → dic 2026 (mai usato per scegliere), selezione 2015-2019:
| | Strategia (piena) | Buy & hold BTC/ETH |
|---|---|---|
| Rendimento annuo | +55% | +40% |
| Drawdown massimo | −53% | −76% |
| 2022 (anno nero) | −38% | −65% |
| 2025 | +35% | −6% |
| 2026 | +19% | −47% |
| P(guadagno medio > 0) | 100% | |

Positiva in tutti e 3 i sotto-periodi, positiva anche con costi doppi.
**Conferma su 8 monete mai usate** (LTC, XRP, ADA, DOGE, BNB, LINK, BCH, XLM, stessa regola): Sharpe 0,89 contro 0,74 del
buy & hold, drawdown −45% contro −83%, P 99%. Debole nel 2022-2023 (−3% annuo).

Dimensionamento: con il **35% del capitale** (il resto fermo) nel 2020-2026 avrebbe fatto circa **+18% annuo con drawdown ~−22%**.

## Avvertenze oneste
- Il limite di drawdown fissato prima NON è stato rispettato a piena dimensione: il 35% l'ho scelto dopo aver visto i dati.
- Il DSR (correzione per le tante prove) è 0,956 con le ipotesi del repo, ma scende molto se si stima la variabilità tra
  prove in modo diverso: il risultato è promettente, non dimostrato al 100%.
- Gran parte del guadagno viene dal 2020-2021 (mercato rialzista forte). Nel 2022-23 la regola ha soprattutto perso meno.
- Funziona sullo spot (niente leva, niente funding). Sui perpetual servirebbe ricalcolare con il funding.

## Cosa fare (per Antigravity)
1. È già nel laboratorio come strategia paper `crypto_trend_daily` (`quant/lab/strategies/crypto_trend_daily.py`, con
   `LAB_ENABLED=true` e `crypto_trend_daily` in `LAB_STRATEGIES`). Lasciarla girare in paper almeno 3 mesi, confrontando con
   l'attesa (`/lab`).
2. Solo se in paper si comporta come atteso: soldi veri, piccoli, spot Bybit, massimo il 35% del capitale dedicato.
3. Il bot a 2 minuti resta NO-GO: non riattivarlo con soldi veri.
