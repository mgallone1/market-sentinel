# Prova della skill day-trader, da sola (fuori dal bot)

**Verdetto: NON FUNZIONA, nei dati che abbiamo.** La regola perde soldi anche senza costi.

## Cosa fa la skill
Day trading solo long su azioni USA: entra quando una barra da 5 minuti chiude sopra il massimo dei primi 15 minuti, stop a metà del range, target 1R o 2R, esce alle 15:55. Il "Time Machine" simula 10.000 giornate per dire le probabilità.

## 1. Il codice fa quello che dichiara? SÌ
- I test della skill passano.
- Ho rifatto l'esempio TSLA del README con le sue funzioni: stessi numeri (ingresso 364,18, stop 358,32, target 370,04; Time Machine 29,4 / 25,5 / 45,1 %; storico 33 segnali, 13 target, 15 stop, 5 niente). File: `reports/day_trader_check/readme_check.json`.

## 2. La regola guadagna? NO
148 titoli USA liquidi, ultimi 58 giorni di borsa (Yahoo dà solo 60 giorni di barre a 5 minuti), 4.689 segnali. Ingresso all'apertura della barra dopo il segnale, costi 3 bps per lato, stop che vince sul target nella stessa barra.

| | Target 1R | Target 2R |
|---|---|---|
| Rendimento medio per trade | **−0,12 R** (−0,10 %) | **−0,12 R** (−0,10 %) |
| Vittorie | 46,6 % | 39,5 % |
| Profit factor | 0,76 | 0,78 |
| Probabilità che il vero valore sia > 0 | 0,02 % | 0,3 % |
| Senza costi | −0,04 R | −0,04 R |
| Costi doppi | −0,20 R | −0,20 R |
| Prima metà / seconda metà | −0,12 / −0,11 | −0,10 / −0,13 |
| Ingressi a orario casuale (stessi stop e target) | −0,005 R | +0,02 R |

Anche gratis la regola è negativa; i costi peggiorano. Perde in modo stabile in entrambe le metà. Il breakout non fa meglio di entrare a caso. Nel periodo SPY ha fatto −3,4 %.

## 3. Il Time Machine serve? POCO / NO
Calcolato usando solo i giorni precedenti a ogni segnale.
- Target 1R: segnali "favorevoli" −0,03 R, "coin flip" −0,11 R, "sfavorevoli" −0,13 R. Ordine giusto, ma nessuna classe guadagna.
- Target 2R: nessun ordine coerente (coin flip −0,19 R, sfavorevoli −0,08 R).
- Le probabilità previste sono solo vagamente vicine alla realtà. Non trasformano una regola perdente in una vincente.

## Limiti
Solo 58 sedute, una sola fase di mercato (SPY in calo), trade dello stesso giorno correlati (per questo il bootstrap è per giorno). Un test serio vuole ~2 anni di barre intraday (Alpaca, Fase 7 di `docs/ANTIGRAVITY_PROMPT_AUTONOMO.md`). Il segno negativo anche a costo zero rende però improbabile un esito rovesciato.

Numeri: `reports/day_trader_check/results.json`. Codice: `quant/research/day_trader_check.py`.
