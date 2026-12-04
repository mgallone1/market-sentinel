# Audit di profittabilità — Market Sentinel

Data: 2026-12-03 · Ruleset motori: `2026-12-03.1` · Branch: `claude/relaxed-thompson-9f8voc`

## Verdetto in una riga

**NO-GO per soldi veri.** Dopo la correzione dei bug, il bot con le regole attuali **perde anche prima delle
commissioni**. Nel backtest fedele alle regole live (gen 2024 → nov 2026, 10 perpetual, 17.291 trade) la
probabilità che l'expectancy sia positiva è **0%**, e lo stesso vale per la probabilità di chiudere 12 mesi in
utile (bootstrap a blocchi). I bug corretti rendevano il bot **pericoloso**, ma non sono loro la causa delle perdite:
la causa è l'assenza di un vantaggio statistico (edge) nei segnali e nella struttura delle uscite.

---

## Aggiornamento: replica con dati Bybit e tutti i filtri attivati

Questa sezione sostituisce i numeri Binance della replica precedente. Il calcolo usa solo dati Bybit, stesso
periodo (gen 2024 → nov 2026, 10 perpetual). I file sono in `reports/live_replica_v2/`
(riepilogo: `results.json`; i file intermedi restano fuori da git).

**Verdetto: NO-GO confermato.** Con dati Bybit e tutti i filtri attivi il bot perde, e nessuna variante supera
la soglia di profitto. Il MetaGate **non viene attivato**: non soddisfa il criterio pre-registrato.

### Cosa è stato aggiunto alla replica
- **CVD esatto** (ultimi 50 trade Bybit al momento del poll, come il live).
- **Order book reale** (top 15 livelli, OBI come il live). Disponibile solo per giugno–nov 2026, un giorno su due.
- **Time Machine** (stessa funzione del bot, 1200 replay, orizzonte 24 barre da 15 minuti).
- **Allocatore** che impara solo da dati già noti al momento della decisione (point-in-time).
- **MetaGate** addestrato a finestre scorrevoli: 240 giorni di training, 60 di test, 2 giorni di embargo. Ogni
  decisione usa solo il passato.
- **Poll del bot ogni 2 minuti** invece di 5.

### Risultati (netti di commissioni e funding)
| Variante | Trade | Rendimento medio per trade | In R | Profit factor | Prob. rendimento > 0 | Ritorno mediano a 12 mesi |
|---|---|---|---|---|---|---|
| base | 19.178 | −0,184% | −0,160 R | 0,60 | 0% | −70% |
| obi_cvd (order book reale) | 23.329 | −0,182% | −0,169 R | 0,60 | 0% | −77% |
| tm (Time Machine) | 22.408 | −0,176% | −0,163 R | 0,61 | 0% | −74% |
| alloc (allocatore) | 19.011 | −0,169% | −0,154 R | 0,63 | 0% | −67% |
| **full (tutti i filtri + MetaGate)** | 7.442 | −0,217% | −0,159 R | 0,59 | 0% | −43% |

Riferimento: comprare e tenere BTC nello stesso periodo ha reso **+40,7%**.

### Cosa dicono i numeri
- Ogni filtro **migliora poco** il risultato in percentuale, ma **nessuno cambia il segno**. Il bot perde anche
  prima delle commissioni (rendimento lordo −0,10% per trade).
- Il **MetaGate** riduce i trade da ~19.000 a ~7.400 e riduce la perdita totale (−74% contro −97%), ma il
  rendimento medio per trade **peggiora** (−0,217% contro −0,184%). Non aggiunge un vantaggio reale: taglia solo
  l'esposizione. Nel test a finestre, la quota di segnali accettati varia molto da una finestra all'altra
  (da 0% a 59%), a segno che il modello non riconosce un pattern stabile.
- Il **criterio pre-registrato** per attivare il MetaGate in live (rendimento netto positivo con probabilità ≥ 95%
  e DSR > 0,95) **non è soddisfatto**: la probabilità è 0%. Il MetaGate resta spento. `QUANT_META_GATE_PATH` non va
  impostata.

### Limiti di questa replica
- **Notizie storiche**: non esiste un archivio storico di notizie. Il controllo Pelosi/SEC del bot non ha potuto
  scaricare dati dal container (siti bloccati), quindi nella replica **non è stato applicato in modo affidabile**.
  Questo è un limite della simulazione, non una verifica del bot: il componente news resta da valutare.
- **Funding**: l'archivio storico Bybit non è raggiungibile dal container. Il funding è **stimato** con la formula
  Bybit a partire dal premio perpetual/spot. È una stima, non un dato reale.
- **Order book**: reale solo da giugno 2026. Il periodo precedente usa il proxy (CVD dai volumi, OBI neutro).
- **Bootstrap**: i risultati sono ben lontani dalla soglia. Non serve precisione sui singoli intervalli per
  concludere.

### Esperimenti sulle uscite e sui motori (pre-registrati, 5 prove)

Regole fissate prima di guardare i risultati. Selezione: gen 2024 → giu 2025. Verifica: lug 2025 → nov 2026,
da aprire solo per la prova che fosse risultata positiva con probabilità ≥ 95% nella selezione.

| Prova | Trade | Rendimento medio | In R | Vittorie | Profit factor | Prob. > 0 |
|---|---|---|---|---|---|---|
| base (riferimento) | 10.466 | −0,214% | −0,179 | 48,8% | 0,56 | 0% |
| senza Macro Shield | 11.468 | −0,211% | −0,172 | 56,2% | 0,60 | 0% |
| trailing più largo | 8.234 | −0,209% | −0,164 | 36,7% | 0,64 | 0% |
| senza Macro Shield + trailing largo | 8.698 | −0,209% | −0,162 | 42,3% | 0,68 | 0% |
| senza Liquidity Sweep | 5.675 | −0,235% | −0,134 | 60,9% | 0,60 | 0% |
| tutte e tre | 4.256 | −0,262% | −0,141 | 45,9% | 0,65 | 0% |

**Esito: nessuna prova è positiva, quindi il periodo di verifica non è stato aperto.** Cambiare uscite e motori
sposta di pochissimo il risultato (da −0,21% a −0,26% per trade). Il problema non sta nelle uscite: sta nei
segnali di ingresso, che non anticipano la direzione del prezzo meglio del caso.

---

### Segnali su timeframe lunghi (pre-registrati, 4 prove)

Stesso metodo: regole fissate prima, selezione gen 2024 → giu 2025, verifica aperta solo per le prove positive con
probabilità ≥ 95%. Codice: `quant/research/long_tf_experiments.py`. Costi: commissioni, slippage e funding stimato.
Nello stesso periodo comprare e tenere BTC ha reso **+142%**.

| Prova | Trade | Rendimento medio netto | Lordo | In R | Vittorie | Profit factor | Prob. > 0 |
|---|---|---|---|---|---|---|---|
| Trend 4h, 10 coin (breakout 20 barre) | 704 | +0,050% | +0,232% | +0,088 | 33% | 1,02 | 53% |
| Trend 1d, 10 coin (breakout 20 giorni) | 127 | −1,070% | −0,156% | −0,009 | 28% | 0,87 | 40% |
| Momentum 7 giorni, BTC+ETH | 199 | −0,213% | −0,031% | −0,005 | 32% | 0,91 | 41% |
| Trend 1d, solo BTC+ETH | 33 | −0,058% | +0,572% | +0,140 | 36% | 0,99 | 65% |

**Esito: nessuna prova passa la selezione, la verifica non è stata aperta.** Il trend a 4h è l'unico leggermente
positivo (+0,05% per trade), ma con probabilità del 53%, cioè indistinguibile dal caso, e con un profit factor di 1,02.
Il trend a 4h con breakout lungo era indicato come candidato in `docs/LAB.md` (+0,46% per trade): questo test
indipendente su dati Bybit **non lo conferma**. Le prove giornaliere hanno pochissimi trade (33–127): anche un buon
risultato non sarebbe stato dimostrabile. Il funding stimato pesa molto sulle posizioni long tenute per settimane
(la differenza fra lordo e netto della prova 2).

---

### Lettore di direzione: LONG, SHORT o niente (pre-registrato, 1 prova)

Un modello legge ogni setup del bot e sceglie la direzione, usando prezzo (barre 15m), ciclo Hurst/Migliorino
(distanza dal FLD, tempo, vincolo), esito del Time Machine e contesto BTC. Addestrato su finestre mobili (240 giorni di
addestramento, 60 di test, 2 di embargo) e valutato solo su dati successivi all'addestramento. Codice:
`quant/research/direction_reader.py`. 82.915 setup, 24.415 fuori campione nel periodo di selezione (gen 2024 → giu 2025).
Notizie e onde di Elliott non sono incluse: non esiste uno storico riproducibile.

| Decisione (stessi setup, stessi costi) | Trade | Rendimento medio netto | Vittorie | Prob. > 0 |
|---|---|---|---|---|
| **Modello** (entra solo se previsto ≥ +0,10%) | 2.943 | −0,109% | 36% | 0,5% |
| Modello senza soglia | 5.248 | −0,131% | 35% | 0% |
| Direzione originale del bot | 5.248 | −0,158% | 35% | 0% |
| Direzione sempre opposta | 5.248 | −0,178% | 35% | 0% |
| Direzione casuale | 5.248 | −0,121% | 36% | 0% |

Il segno della previsione (long meglio di short o viceversa) coincide con quello reale nel **50,2%** dei casi.

**Esito: il modello non supera la selezione, la verifica non è stata aperta.** Con ciclo, Monte Carlo e contesto di mercato
la direzione non è prevedibile meglio che a caso. Quasi tutto il rendimento negativo è il costo di operare:
direzione originale (−0,158%) e direzione opposta (−0,178%) perdono quasi lo stesso, quindi il bot non sbaglia la direzione
in modo sistematico, semplicemente dopo questi setup il prezzo va in un verso o nell'altro con uguale probabilità e
commissioni più slippage (circa 0,16% per trade a mercato) fanno il resto. Invertire i trade non risolve nulla.

---

### Prossimo passo tecnico
Il bot non va attivato su soldi veri con queste regole. Per cambiare il verdetto serve prima un vantaggio
statistico nei segnali o nella gestione delle uscite. La replica è pronta per testarlo.

---

## 1. Bug trovati e corretti

Tutti i fix hanno un test in `tests/test_profitability_fixes.py` (18 test). La suite completa ha 478 test, tutti verdi.

### Sicurezza (azione richiesta a te)
| Problema | Fix | Cosa devi fare tu |
|---|---|---|
| Chiavi API Bybit reali scritte come default nel codice (`bybit_execution_service.py`) | Ora si leggono solo dalle variabili d'ambiente | **Ruota subito le chiavi su Bybit**: restano nella storia git |
| Chiave del trigger in chiaro nella URL di `keep_alive.yml`; i cron 06:00/14:00 non scattavano mai | Header `X-Trigger-Key` letto dal secret, cron aggiunti | Crea il secret GitHub `TRIGGER_SECRET` con lo stesso valore della variabile `TRIGGER_SECRET` del server (il server legge già l'header) |

### Critici (potevano far perdere soldi veri)
1. **Errore API letto come "nessuna posizione"**: un timeout di Bybit faceva aprire una seconda posizione e cancellava lo stato del trailing. Ora il ciclo viene saltato (`get_open_positions(strict=True)`).
2. **Equity inventata** (160k Bybit / 100k Alpaca) quando la lettura del wallet falliva, con size e limiti di rischio calcolati su un capitale inesistente. Ora il ciclo di ingresso viene saltato.
3. **Trailing stop oltre il prezzo**: lo stop finiva dal lato sbagliato, l'exchange lo rifiutava e il bot ritentava all'infinito mentre il profitto bloccato svaniva. Ora chiude a mercato (`PEAK_TRAIL_STOP`).
4. **Bracket Alpaca `day`**: gli stop sparivano a fine seduta, quindi le posizioni overnight restavano senza stop. Ora `gtc`; l'auto-flatten controlla l'esito e ti avvisa se fallisce.
5. **Ordini limit pendenti non contati**: il bot poteva rientrare sullo stesso simbolo e superare i limiti di esposizione. Ora gli ordini pendenti entrano nel race guard e nei simboli attivi, il journal registra OPEN solo al fill e gli ordini Alpaca hanno un `client_order_id` idempotente.
6. **Risk gate fail-open**: un'eccezione nel controllo del rischio lasciava passare l'ordine. Ora lo blocca (fail-closed).
7. **Ordini manuali da Telegram senza risk gate**:
   - prezzo di fallback 100.0;
   - "compra 3 ETH" diventava un ordine da circa 45.000 $;
   - R:R negativo dopo le fee;
   - "vendi" apriva uno short invece di chiudere il long.

   Ora passano dal gate, con SL 1.2% e TP 3%.

### Alti (distorcevano uscite, PnL e apprendimento)
8. SL/TP del bot ricalcolati a ogni ciclo dall'ATR corrente → ora si usano quelli fissati all'ingresso.
9. Il journal Bybit registrava il prezzo di uscita uguale a quello di ingresso → ora usa `mark_price`.
10. I fill parziali Alpaca erano contati in parte → ora le slice vengono aggregate per ordine.
11. Lo stop Alpaca nel monitor era sempre 0 → ora si legge dalla gamba stop.
12. L'early BE bloccava +0.20%, cioè circa +0.07% netto dopo le fee → ora +0.30%.
13. Race condition tra il job crypto e quello Alpaca sullo stato condiviso → lock e salvataggio atomico.
14. L'open risk contava il profitto bloccato come rischio; il gate non controllava il lato dello stop; R:R al lordo delle fee → corretti tutti e tre.
15. Minori:
    - qty arrotondata al `qtyStep` reale dell'exchange;
    - soglia RSI anti-chase allineata tra live e replay;
    - filtro di struttura 4H che ammetteva entrambe le direzioni;
    - RSI = 0 in mercato piatto;
    - valutazione shadow con la barra ancora in formazione e un orizzonte variabile;
    - allocatore che mescolava shadow non comparabili.

---

## 2. Come è stato misurato: la replica live

`quant/research/live_replica.py` **chiama le funzioni di produzione**: regime router, i tre motori crypto,
`select_best_signal`, bias macro BTC e il gestore uscite `_apply_dynamic_ratchet_and_exits` di `telegram_bot.py`.
Non è quindi una riscrittura approssimata.

- **Dati**: Binance Vision 5m/15m/1h/4h con funding, ott 2023 → nov 2026. Il periodo di test va da gen 2024 a nov 2026 (35 mesi). Simboli: BTC, ETH, SOL, LINK, AVAX, XRP, ADA, SUI, NEAR, DOGE.
- **Esecuzione**:
  - SL/TP sull'exchange controllati dentro la barra 5m, con lo SL considerato per primo (scelta prudente);
  - il bot decide a fine barra e chiude a mercato all'apertura successiva;
  - gli ordini limit sono eseguiti come maker e cancellati dopo 2h.
- **Costi**: taker 0.055%, maker 0.02%, slippage 2 bps (3 bps sugli stop), funding reale.
- **Limiti di portafoglio** come in `risk_limits`:
  - 10% di nozionale per trade;
  - massimo 6 posizioni;
  - stop giornaliero al 2%;
  - pausa di 4h dopo 4 perdite consecutive.
- **Non modellati**:
  - filtro news Sentinel, MetaGate, allocatore, veto Time Machine (possono solo **togliere** trade, non trasformare un'expectancy negativa in positiva se non per selezione, che andrebbe dimostrata);
  - OBI: l'order book storico non esiste, quindi è neutro;
  - CVD: approssimato dal volume taker;
  - poll ogni 5 minuti invece di 2.
- **Due varianti**: `fixed` (regole attuali) e `pre_fix` (BE a 0.20%, SL/TP ricalcolati dall'ATR, nessuna chiusura per trail oltre il prezzo).

Comando per riprodurre i risultati (circa 40 minuti; il primo download dei dati richiede accesso a data.binance.vision):

```bash
python -m quant.research.live_replica --start 2024-01-01 --end 2026-11-30 --out reports/live_replica
```

Output: `reports/live_replica/results.json`, `trades_*.csv.gz`, `equity_*.csv` e `signals.csv.gz` (36.980 segnali).

---

## 3. Risultati

### Totale

| Metrica | fixed (attuale) | pre_fix | BTC buy & hold |
|---|---|---|---|
| Trade | 17.291 (~495/mese) | 17.447 | – |
| Win rate | 55.4% | 53.7% | – |
| Vincita media / perdita media | +0.62% / −0.99% | +0.62% / −0.92% | – |
| Payoff | 0.63 | 0.68 | – |
| **Expectancy lorda/trade** | **−0.019%** | −0.011% | – |
| Costi/trade (fee+slippage) | 0.080% | 0.080% | – |
| **Expectancy netta/trade** | **−0.099% (−0.089 R)** | −0.091% (−0.082 R) | – |
| Profit factor | 0.78 | 0.79 | – |
| Rendimento totale 35 mesi | **−82%** | −80% | **+41%** |
| CAGR | −45% | −42% | – |
| Sharpe giornaliero annualizzato | −5.05 | −5.03 | – |
| Max drawdown | −83% | −81% | – |
| Tenuta media | 2.1 h | 2.0 h | – |

### Per motore (fixed)
| Motore | Trade | Win rate | Exp. netta | R | PF |
|---|---|---|---|---|---|
| TREND_PULLBACK_4H | 6.757 | 65.8% | −0.101% | −0.054 | 0.80 |
| LIQUIDITY_SWEEP_MR | 7.915 | 46.0% | −0.093% | −0.110 | 0.75 |
| INTRADAY_MOMENTUM | 2.619 | 56.6% | −0.114% | −0.113 | 0.76 |

Per lato: LONG −0.104% (PF 0.78), SHORT −0.096% (PF 0.77). **Tutti i motori e tutti e due i lati sono negativi.**

### Per motivo di uscita (fixed)
| Uscita | Trade | Esito medio |
|---|---|---|
| EXCHANGE_TRAIL_STOP (trail/BE) | 9.097 | +0.57% |
| EXCHANGE_SL | 5.089 | −1.29% |
| MACRO_SHIELD | 1.825 | −0.37% |
| TIME_STOP_6H | 902 | −0.45% |
| EXCHANGE_TP | 294 | +2.39% |
| PEAK_TRAIL_STOP (nuovo fix) | 69 | +0.71% |

### Stabilità per trimestre (expectancy netta, fixed)
11 trimestri su 12 sono negativi: tra −0.16% e −0.03% per trade. L'unico positivo è 2026Q4, ancora parziale (+0.046%, PF 1.13, 820 trade): un singolo trimestre incompleto non è evidenza.

### Probabilità di profitto (bootstrap a blocchi, fixed)
| | Valore |
|---|---|
| P(expectancy > 0) | **0.0%** |
| IC 95% expectancy/trade | [−0.121%, −0.077%] |
| P(rendimento 12 mesi > 0) | **0.0%** |
| Rendimento 12 mesi: mediana [5°–95° pct] | −45% [−54%, −34%] |
| Max drawdown 12 mesi: mediana [5° pct] | −46% [−55%] |

Il DSR non serve: con lo Sharpe osservato negativo è 0 a prescindere dal numero di prove. Il conteggio cumulato delle
prove nel repo supera già le 50 configurazioni (`reports/HORIZON_SUMMARY.md`, `SETUPS_SUMMARY.md`), quindi anche un
risultato positivo avrebbe richiesto uno Sharpe molto alto per essere credibile.

---

## 4. Perché perde: la diagnosi

1. **Nessun edge lordo.** L'expectancy prima dei costi è già negativa (−0.02%). Fee più basse, ad esempio con un tier VIP o con ordini solo maker, non bastano: azzerandole del tutto il bot perderebbe comunque.
2. **La struttura delle uscite è asimmetrica nel verso sbagliato.**
   - I vincenti escono quasi tutti da trailing o breakeven a circa +0.57%, mentre i perdenti arrivano allo SL pieno a −1.29%.
   - Il payoff è 0.63, quindi servirebbe un win rate del 61% per andare in pari; il win rate reale è il 55%.
   - Il TP si raggiunge raramente: 294 volte su 17.291. Il trailing con gap fisso (0.45%) taglia i trend prima che paghino, e i tier del ratchet ATR in pratica non si raggiungono mai.
3. **Troppi trade, troppo brevi.** Circa 500 trade al mese con tenuta di 2 ore: i costi pesano circa 0.08% per trade, cioè **4 volte l'edge lordo assoluto**.
4. **Il macro shield e il time stop tagliano in perdita** (−0.37% e −0.45% medi) senza salvare abbastanza dagli SL pieni.
5. **I fix non cambiano il quadro.** `fixed` e `pre_fix` differiscono di −0.008% per trade, dentro il rumore statistico.
   - Usare gli SL dell'ingresso invece di quelli ricalcolati sposta una parte dei BOT_SL (−1.16%) su EXCHANGE_SL (−1.29%) e su TIME_STOP.
   - Questo è il comportamento *corretto* (lo stop deciso all'ingresso), ma non aiuta il PnL: conferma che il problema è il segnale, non l'esecuzione.

Nota importante: i fix servono a non perdere soldi per **ragioni tecniche**, come ordini doppi, stop spariti, equity inventata o ordini manuali da 45k $. Sono necessari prima di qualunque uso reale, ma non creano edge.

---

## 5. Alpaca (azioni)
- I dati 5m di Yahoo coprono solo circa 60 giorni, quindi la replica di 3 anni non è possibile qui.
- La ricerca precedente nel repo dà: ORB 5m **negativo** (`reports/setups_orb_5m.json`); `alpaca_in_play_momentum` su 40 sedute **non valutabile** (`docs/LAB.md`).
- Il test decisivo sono 2 anni di barre Alpaca sul server (`docs/ANTIGRAVITY_PROMPT_AUTONOMO.md`, Fase 7). Finché quel test non dà un risultato positivo, Alpaca va trattato come senza edge.

---

## 6. Criteri pre-registrati (`docs/LAB.md`) per passare a soldi veri

| Criterio | Stato |
|---|---|
| 1. Almeno 6 mesi di paper | Non verificabile dal repo: il journal è sul server |
| 2. Sharpe live non significativamente sotto l'atteso (z > −1) | L'atteso dal backtest è **negativo**: anche se il live lo eguagliasse, perderebbe |
| 3. Costi misurati ≤ costi assunti | Da misurare sul journal |
| 4. Approvazione esplicita | – |

**Il criterio 0 implicito, cioè un'expectancy attesa positiva, non è soddisfatto.**

### Verifica sul tuo journal reale
Il repo non contiene trade reali. Sul server lancia:

```bash
python -m quant.analyze_existing_journal --db /app/data/market_sentinel.db --out reports/JOURNAL_AUTOPSY.md
```

Se il journal demo mostra un'expectancy netta positiva su più di 300 trade, la differenza col backtest va spiegata
(i filtri Sentinel/MetaGate selezionano davvero? fill migliori?) prima di crederci. Se è negativa, conferma questo report.

---

## 7. Cosa servirebbe per avere una possibilità reale

Queste non sono parametrizzazioni da ottimizzare sui dati: ogni variante provata è una prova in più per il DSR.

1. **Ripensare le uscite, non le soglie.** Il bot vince spesso ma vince poco. Un trailing proporzionale all'ATR e un TP raggiungibile (oppure nessun BE precoce) vanno pre-registrati e testati **una volta** sul periodo out-of-sample.
2. **Molti meno trade.** Un segnale che non batte lo 0.08% di costi su 2 ore non è tradabile. Orizzonti più lunghi (giorni) riducono il peso dei costi; la ricerca `crypto_tsmom_1d` nel repo è il punto di partenza.
3. **Isolare un motore alla volta.** Nessuno dei tre è positivo da solo; mescolarli non crea edge.
4. **Paper prolungato solo dopo un backtest positivo** con DSR > 0.95 sul numero cumulato di prove.

Fino ad allora: **bot solo in demo/paper**, con i fix applicati (che riducono i rischi tecnici) e il kill switch attivo.

---

## 8. Limiti di questo report
- Sono assenti dalla replica i filtri news/MetaGate/allocatore/Time Machine, l'OBI reale e il poll a 2 minuti.
- Con 10 simboli il periodo è sufficiente (17k trade), ma i regimi futuri possono differire.
- La replica usa dati Binance: prezzi e funding di Bybit sono molto simili ma non identici.
- Il SL viene controllato prima del TP dentro la barra. È una scelta prudente, ma il TP si raggiunge solo 294 volte, quindi l'effetto è trascurabile.

Il report va rigenerato a ogni cambio di regole (`STRATEGY_RULESET_VERSION`).

## Aggiornamento: funding carry (short perp + long spot, senza indovinare la direzione)
Regola già esistente, nessun fit: BTC/ETH/SOL/XRP/DOGE, entra se funding medio 9 print > 10% annuo, esce < 3%, nessuna leva. Dati Bybit; **funding stimato** con la formula Bybit (l'API storica è bloccata). 2 prove (taker, maker). Selezione prima del 2025-07-01, conferma dopo.

| | Selezione (ott 2023 – giu 2025) | Conferma (lug 2025 – nov 2026) |
|---|---|---|
| Taker, rendimento | +14,3% (≈ +8% annuo), P(>0) 100% | −0,01%, P(>0) 46% |
| Maker, rendimento | +15,1%, P(>0) 100% | +0,35%, P(>0) 90% (sotto la soglia 95%) |
| Tempo in posizione | 45% | 13% |

Verdetto: **non confermato**. Il carry guadagnava quando il funding era alto (mercato rialzista 2023-24); dopo luglio 2025 il funding è sceso sotto la soglia quasi sempre e le commissioni d'ingresso/uscita si mangiano il poco incassato. Limiti: funding stimato, non ufficiale; nessuna leva, nessun rischio di liquidazione modellato. File: `quant/research/funding_carry_check.py`, `reports/funding_carry/`.

## Aggiornamento: ricerca notturna (8 prove pre-registrate)
Nessuna prova passa tutti i cancelli. Migliore candidata: trend giornaliero BTC/ETH SMA50 (holdout 2020-2026 +55% annuo, DD −53%
a piena dimensione; confermata su 8 monete mai usate). In paper nel lab come `crypto_trend_daily` al 35% del capitale.
Dettagli: `reports/OVERNIGHT_RESULT.md`.
