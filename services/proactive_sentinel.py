"""
Proactive Sentinel & Market Watchdog Service for Market Sentinel.
Monitors dynamic portfolio assets, Tier-1 global mega-caps, macro barometers,
geopolitical breaking shocks, and Congressional insider disclosures.
Delivers timely, forward-looking wealth-coaching alerts to Michele via Telegram
with early-detection thresholds (catch moves in time without noise).
"""

from __future__ import annotations
import os
import time
import logging
from datetime import datetime
from zoneinfo import ZoneInfo
from typing import Dict, Any, List, Set, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from services.market_data import MarketDataService
from services.technical_analysis import TechnicalAnalysisService
from services.supabase_service import SupabaseService
from services.ensemble_predictor import EnsemblePredictorEngine
from services.day_trader_service import DayTraderService
from services.news_sentiment import NewsSentimentService
import re as _re

CRYPTO_NEWS_NAMES = {
    "BTC": "Bitcoin", "ETH": "Ethereum", "SOL": "Solana", "XRP": "XRP Ripple", "ADA": "Cardano",
    "AVAX": "Avalanche AVAX", "LINK": "Chainlink", "DOGE": "Dogecoin", "SUI": "Sui crypto", "NEAR": "NEAR Protocol",
}
_NEWS_POS = ("upgrade", "beats", "record", "surge", "bull", "partnership", "all-time high", "breakthrough")
_NEWS_NEG = ("downgrade", "probe", "investigation", "miss", "lawsuit", "fall", "drop", "warns", "slump")


def news_headline_score(title: str) -> float:
    """Punteggio keyword di una headline (stesse parole e pesi di prima; match a parola intera)."""
    t = (title or "").lower()

    def _has(words):
        return any(_re.search(r"\b" + _re.escape(w) + r"(s|es|ed|ped|ing|ping|ish)?\b", t) for w in words)

    if _has(_NEWS_POS):
        return 0.25
    if _has(_NEWS_NEG):
        return -0.35
    return 0.0
from services.llm_reasoning import LLMReasoningService, clean_telegram_markdown

logger = logging.getLogger(__name__)

import json
import os

def _get_sentinel_state_file() -> str:
    if os.path.exists("/app/data"):
        return "/app/data/sentinel_state.json"
    data_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data")
    os.makedirs(data_dir, exist_ok=True)
    return os.path.join(data_dir, "sentinel_state.json")

SENTINEL_STATE_FILE = _get_sentinel_state_file()

def _load_sentinel_state() -> dict:
    try:
        if os.path.exists(SENTINEL_STATE_FILE):
            with open(SENTINEL_STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception as e:
        logger.warning(f"Errore lettura sentinel_state.json: {e}")
    return {}

def _save_sentinel_state(state: dict):
    try:
        os.makedirs(os.path.dirname(SENTINEL_STATE_FILE), exist_ok=True)
        with open(SENTINEL_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
    except Exception as e:
        logger.warning(f"Errore scrittura sentinel_state.json: {e}")


ROME_TZ = ZoneInfo("Europe/Rome")


class ProactiveSentinelService:
    def __init__(self):
        self.supabase_svc = SupabaseService()
        self.day_trader_svc = DayTraderService()
        self.llm_svc = LLMReasoningService()

        # Cooldown per ticker (timestamp dell'ultimo alert inviato)
        self.ticker_cooldowns: Dict[str, float] = {}
        # Cooldown standard: 4 ore (14400 secondi) per lo stesso ticker
        self.cooldown_seconds = 21600

        # Tracciamento alert geopolitici e macro shock
        self.last_geopolitical_title: Optional[str] = None
        self.last_squawk_flash_title: Optional[str] = None
        self.last_geopolitical_ts: float = 0.0
        self.geopolitical_cooldown_seconds = 10800  # 3 ore

        # Tracciamento giornaliero alert
        # Caricamento stato persistente anti-spam (sopravvive a riavvii di Railway e deploy)
        saved_state = _load_sentinel_state()
        self.today_date_str = saved_state.get("today_date_str", "")
        self.alerts_sent_today = saved_state.get("alerts_sent_today", 0)
        self.ticker_cooldowns = saved_state.get("ticker_cooldowns", {})
        self.max_alerts_per_day = 5  # Massimo 5 alert al giorno in totale  # Fino a 12 alert giornalieri per garantire che nessuna disclosure politica o shock venga bloccato

        # Ultimo doc_id Pelosi e Trump notificato
        self.last_pelosi_doc_id: Optional[str] = None
        self.last_trump_doc_id: Optional[str] = None
        self._init_last_political_disclosures()

    def _init_last_political_disclosures(self):
        """Memorizza i doc_id iniziali per non inviare alert su vecchi report già noti."""
        try:
            reports = self.day_trader_svc.get_congress_trades(member="pelosi", max_reports=1)
            if reports:
                self.last_pelosi_doc_id = reports[0].get("doc_id")
        except Exception as e:
            logger.warning(f"Inizializzazione Pelosi doc_id: {e}")

        try:
            trump_reports = self.day_trader_svc.get_trump_disclosures(max_reports=1)
            if trump_reports:
                self.last_trump_doc_id = trump_reports[0].get("doc_id")
        except Exception as e:
            logger.warning(f"Inizializzazione Trump doc_id: {e}")

    def _is_active_hours(self) -> bool:
        """Finestra attiva sentinella (07:00 - 23:00 CET per coprire disclosure serali USA)."""
        now = datetime.now(ROME_TZ)
        return 7 <= now.hour < 23

    def is_weekend(self) -> bool:
        """Verifica se oggi è sabato o domenica a Roma."""
        return datetime.now(ROME_TZ).weekday() >= 5

    def _save_current_state(self):
        """Salva lo stato corrente su disco per evitare ripetizioni dopo i riavvii."""
        _save_sentinel_state({
            "today_date_str": self.today_date_str,
            "alerts_sent_today": self.alerts_sent_today,
            "ticker_cooldowns": self.ticker_cooldowns,
            "last_pelosi_doc_id": self.last_pelosi_doc_id,
            "last_trump_doc_id": self.last_trump_doc_id
        })

    def _reset_daily_counter_if_needed(self):
        today_str = datetime.now(ROME_TZ).strftime("%Y-%m-%d")
        if self.today_date_str != today_str:
            self.today_date_str = today_str
            self.alerts_sent_today = 0
            self._save_current_state()

    async def run_sentinel_watchdog(self, app) -> Optional[str]:
        """
        Ciclo autonomo di sorveglianza eseguito periodicamente (ogni 15-20 minuti) in background.
        Scansiona:
        1. Disclosure insider Capitol Hill (Nancy Pelosi & STOCK Act)
        2. Shock geopolitici e macro sistemici critici dalle breaking news wire
        3. Portafoglio reale di Michele con soglie calibrate (ETF 1.2%, Azioni 2.2%, Crypto 3.5%)
        4. I Grandi Asset Mondiali Fuori Portafoglio (Tier-1 Mega-Cap 2.8%, Oro 1.5%, Brent 2.2%, VIX +8%)
        """
        if not self._is_active_hours():
            logger.info("[Sentinel] Fuori orario di mercato attivo (08:00 - 22:00 CET). Vigilanza silente.")
            return None

        self._reset_daily_counter_if_needed()
        if self.alerts_sent_today >= self.max_alerts_per_day:
            logger.info(f"[Sentinel] Raggiunto limite massimo giornaliero di alert ({self.max_alerts_per_day}). Silenzio anti-spam attivo.")
            return None

        chat_ids = self.supabase_svc.get_active_chat_ids()
        if not chat_ids:
            return None

        now_ts = time.time()
        primary_chat_id = list(chat_ids)[0]
        user_portfolio = self.supabase_svc.get_portfolio(primary_chat_id) or []
        user_profile = self.supabase_svc.get_user_profile(primary_chat_id) or {}
        memory_context = self.supabase_svc.get_long_term_summary(primary_chat_id) or ""

        # ---------------------------------------------------------
        # 1. VERIFICA NUOVE DISCLOSURE CONGRESSO USA (Nancy Pelosi)
        # ---------------------------------------------------------
        try:
            reports = self.day_trader_svc.get_congress_trades(member="pelosi", max_reports=1)
            if reports:
                top_report = reports[0]
                doc_id = top_report.get("doc_id")
                if doc_id and self.last_pelosi_doc_id and doc_id != self.last_pelosi_doc_id:
                    self.last_pelosi_doc_id = doc_id
                    txns = top_report.get("transactions", [])
                    txn_summary = ""
                    if txns:
                        txn_summary = f"{txns[0].get('type', 'operazione')} su {txns[0].get('ticker', 'titolo')} ({txns[0].get('amount', 'importo')})"

                    msg = (
                        "🏛️ *ALERT PROATTIVO CAPITOL HILL (STOCK ACT)*\n\n"
                        f"È appena stata depositata una *nuova disclosure ufficiale* da parte di **Hon. Nancy Pelosi** (Doc #{doc_id}).\n"
                        f"• *Dettaglio:* {txn_summary or 'Operazione registrata'}\n"
                        f"• *Data Deposito:* {top_report.get('filed', 'recente')}\n"
                        f"• *Documento Ufficiale:* [Visualizza PDF House Clerk]({top_report.get('url')})\n\n"
                        "I report PTR per legge possono essere comunicati fino a 30-45 giorni dopo l'operazione. Usa `/pelosi` per visualizzare la perizia completa."
                    )
                    await self._broadcast_alert(app, chat_ids, msg)
                    self.alerts_sent_today += 1
                    return "pelosi_alert_dispatched"
                elif not self.last_pelosi_doc_id and doc_id:
                    self.last_pelosi_doc_id = doc_id
        except Exception as e:
            logger.warning(f"[Sentinel] Errore verifica Congress trades: {e}")

        # ---------------------------------------------------------
        # 1B. VERIFICA DISCLOSURE & FORMS DONALD TRUMP & FAMIGLIA (DJT / SEC)
        # ---------------------------------------------------------
        try:
            trump_reports = self.day_trader_svc.get_trump_disclosures(max_reports=1)
            if trump_reports:
                top_tr = trump_reports[0]
                t_doc_id = top_tr.get("doc_id")
                if t_doc_id and self.last_trump_doc_id and t_doc_id != self.last_trump_doc_id:
                    self.last_trump_doc_id = t_doc_id
                    t_msg = (
                        "🏛️ *RADAR INSIDER: TRUMP & TRUMP FAMILY NETWORK*\n\n"
                        f"È stato appena registrato un nuovo filing ufficiale da parte del network di **Donald J. Trump / DJT**:\n"
                        f"• *Modulo:* `{top_tr.get('form', 'SEC')}`\n"
                        f"• *Oggetto:* {top_tr.get('description')}\n"
                        f"• *Data Deposito:* {top_tr.get('filed', 'recente')}\n"
                        f"• *Documento Ufficiale SEC:* [Visualizza Filing EDGAR]({top_tr.get('url')})\n\n"
                        "Le movimentazioni societarie su Trump Media generano frequenti ondate di volatilità sistemica e flussi di speculazione."
                    )
                    await self._broadcast_alert(app, chat_ids, t_msg)
                    self.alerts_sent_today += 1
                    return "trump_disclosure_alert_dispatched"
                elif not self.last_trump_doc_id and t_doc_id:
                    self.last_trump_doc_id = t_doc_id
        except Exception as e_tr:
            logger.warning(f"[Sentinel] Errore verifica Trump disclosures: {e_tr}")

        # ---------------------------------------------------------
        # 1.5. FLASH SQUAWK AD ALTA FREQUENZA: TRUMP & TITOLI PRIORITARI (NVDA, TSLA, BTC)
        # ---------------------------------------------------------
        try:
            squawk_flash = NewsSentimentService.detect_corporate_squawk_flash(max_age_minutes=60.0)
            if squawk_flash and squawk_flash.get("title") != self.last_squawk_flash_title:
                self.last_squawk_flash_title = squawk_flash.get("title")
                
                alert_text = self.llm_svc.generate_sentinel_alert(
                    alert_type="corporate_squawk_flash",
                    payload=squawk_flash,
                    user_portfolio=user_portfolio,
                    user_profile=user_profile,
                    memory_context=memory_context
                )
                if not alert_text:
                    ticker = squawk_flash.get("ticker", "MARKET")
                    alert_text = (
                        f"⚡ *RADAR SENTINELLA: FLASH SQUAWK ({ticker})*\n\n"
                        f"• *Dichiarazione / Notizia:* {squawk_flash.get('title')}\n"
                        f"• *Catalyst:* {squawk_flash.get('catalyst')} | Fonte: {squawk_flash.get('source')}\n"
                        f"• *Impatto Portafoglio:* Rilevamento istantaneo su asset di riferimento."
                    )
                
                await self._broadcast_alert(app, chat_ids, alert_text)
                self.alerts_sent_today += 1
                logger.info(f"[Sentinel] Flash squawk notificato: {squawk_flash.get('title')}")
                return "squawk_flash_alert_dispatched"
        except Exception as e_squawk:
            logger.warning(f"[Sentinel] Errore verifica flash squawk: {e_squawk}")

        # ---------------------------------------------------------
        # 2. VERIFICA SHOCK GEOPOLITICI & MACRO-SISTEMICI (CON FACT-CHECKING)
        # ---------------------------------------------------------
        if (now_ts - self.last_geopolitical_ts) > self.geopolitical_cooldown_seconds:
            try:
                shock = NewsSentimentService.detect_geopolitical_macro_shock(max_age_hours=4.0)
                if shock and shock.get("title") != self.last_geopolitical_title:
                    self.last_geopolitical_title = shock.get("title")
                    self.last_geopolitical_ts = now_ts

                    alert_text = self.llm_svc.generate_sentinel_alert(
                        alert_type="geopolitical_macro_shock",
                        payload=shock,
                        user_portfolio=user_portfolio,
                        user_profile=user_profile,
                        memory_context=memory_context
                    )
                    if not alert_text:
                        alert_text = (
                            f"🚨 *RADAR SENTINELLA: SHOCK GEOPOLITICO / MACRO*\n\n"
                            f"• *Evento Rilevato:* {shock.get('title')}\n"
                            f"• *Fonte:* {shock.get('source')} ({shock.get('published')})\n"
                            f"• *Intensità:* Severità {shock.get('severity_score')}/10"
                        )

                    await self._broadcast_alert(app, chat_ids, alert_text)
                    self.alerts_sent_today += 1
                    logger.info(f"[Sentinel] Shock geopolitico notificato: {shock.get('title')}")
                    return "geopolitical_alert_dispatched"
            except Exception as e_geo:
                logger.warning(f"[Sentinel] Errore verifica shock geopolitico: {e_geo}")

        # ---------------------------------------------------------
        # 3. VERIFICA PORTAFOGLIO REALE DI MICHELE (Soglie Anticipate)
        # ---------------------------------------------------------
        # Nel weekend, i mercati azionari tradizionali sono chiusi. Scansioniamo SOLO le Crypto (24/7).
        weekend_mode = self.is_weekend()

        portfolio_items = user_portfolio if user_portfolio else [
            {"ticker": "XDWD.DE", "name": "MSCI World Core", "asset_type": "etf"},
            {"ticker": "XDEM.DE", "name": "MSCI World Momentum", "asset_type": "etf"},
            {"ticker": "BYDDF", "name": "BYD Co.", "asset_type": "stock"},
            {"ticker": "BTC-EUR", "name": "Bitcoin", "asset_type": "crypto"},
            {"ticker": "ADA-EUR", "name": "Cardano", "asset_type": "crypto"}
        ]

        for item in portfolio_items:
            ticker = item.get("ticker")
            if not ticker:
                continue

            raw_type = (item.get("asset_type") or "").lower()
            is_crypto = "crypto" in raw_type or any(c in ticker.upper() for c in ["BTC", "ADA", "ETH", "XRP", "SOL", "LINK", "DOGE"])

            # Se è weekend e NON è una crypto, saltiamo per evitare falsi allarmi a borse chiuse
            if weekend_mode and not is_crypto:
                continue

            # Se è un titolo azionario/ETF tradizionale, NON scansionarlo prima dell'apertura reale dei mercati
            # Borse Europee (.DE, .MI): aperte dalle 09:00 alle 17:35 CET
            # Borse USA e OTC (BYDDF, NVDA, AAPL, ecc.): aperte dalle 15:30 alle 22:00 CET
            # Prima dell'apertura, i dati mostrano solo la chiusura di ieri (falso alert su variazione vecchia)
            now_rome = datetime.now(ROME_TZ)
            current_hour = now_rome.hour
            current_minute = now_rome.minute
            
            if not is_crypto:
                is_us_or_otc = any(ticker.endswith(sfx) for sfx in [".US", "DF", "Y"]) or "." not in ticker
                if is_us_or_otc:
                    # Mercati USA: attivi solo tra le 15:30 e le 22:00 CET
                    if current_hour < 15 or (current_hour == 15 and current_minute < 30) or current_hour >= 22:
                        continue
                else:
                    # Mercati Europei: attivi tra le 09:00 e le 17:35 CET
                    if current_hour < 9 or (current_hour >= 18):
                        continue

            # Cooldown per asset
            last_alert = self.ticker_cooldowns.get(ticker, 0.0)
            if now_ts - last_alert < self.cooldown_seconds:
                continue

            try:
                quote = MarketDataService.get_realtime_quote(ticker)
                last_price = quote.get("last_price", 0.0)
                change_pct = quote.get("change_pct", 0.0)

                if last_price <= 0:
                    continue

                # Calibrazione soglie anticipate per asset class
                is_etf = "etf" in raw_type or ticker in ["XDWD.DE", "XDEM.DE", "SWDA.MI", "CSSPX.MI", "SXR8.DE", "VWCE.DE"]

                if is_etf:
                    threshold = 1.2  # Soglia reattiva ETF: 1.2%
                elif is_crypto:
                    threshold = 3.5  # Soglia reattiva Crypto: 3.5%
                else:
                    threshold = 2.2  # Soglia reattiva Azioni: 2.2%

                if abs(change_pct) >= threshold:
                    forecast = EnsemblePredictorEngine.generate_ensemble_forecast(ticker)
                    asset_name = item.get("name") or forecast.get("asset_name", ticker)

                    payload = {
                        "ticker": ticker,
                        "asset_name": asset_name,
                        "price_eur": last_price,
                        "change_pct": change_pct,
                        "threshold_triggered": threshold,
                        "user_pmc_eur": item.get("average_buy_price"),
                        "user_shares": item.get("shares"),
                        "ensemble": forecast
                    }

                    alert_msg = self.llm_svc.generate_sentinel_alert(
                        alert_type="portfolio_movement",
                        payload=payload,
                        user_portfolio=user_portfolio,
                        user_profile=user_profile,
                        memory_context=memory_context
                    )

                    if not alert_msg:
                        direction_sym = "🟢" if change_pct < 0 else "🚀"
                        action_txt = "Finestra favorevole di accumulo per abbassare il PMC" if change_pct < 0 else "Spinta decisa al rialzo: lascia correre i profitti con ordine limite"
                        alert_msg = (
                            f"⚡ *ALERT SENTINELLA PORTAFOGLIO: {asset_name.upper()}* (`{ticker}`)\n\n"
                            f"{direction_sym} *Movimento Anticipato Rilevato:* Variazione intraday del *{change_pct:+.2f}%* a quota *{last_price:.2f} €* (soglia: {threshold}%).\n\n"
                            f"🧭 *Scenario Quantitativo:*\n"
                            f"• *Bias Modello:* {forecast.get('bias_direction', 'In consolidamento')}\n"
                            f"• *Target Primario (TP1):* `{forecast.get('target_tp1_eur', 0.0):.2f} €`\n"
                            f"• *Stop Loss Strutturale:* `{forecast.get('stop_loss_eur', 0.0):.2f} €`"
                        )

                    keyboard = [
                        [
                            InlineKeyboardButton("💎 Simula Piano Ingresso", callback_data=f"sim_{ticker}"),
                            InlineKeyboardButton("🔄 Cicli & Elliott", callback_data=f"quant_{ticker}")
                        ],
                        [
                            InlineKeyboardButton("⚡ Saldo Alpaca", callback_data="alpaca_refresh")
                        ]
                    ]
                    markup = InlineKeyboardMarkup(keyboard)
                    await self._broadcast_alert(app, chat_ids, alert_msg, reply_markup=markup)
                    self.ticker_cooldowns[ticker] = now_ts
                    self.alerts_sent_today += 1
                    self._save_current_state()
                    logger.info(f"[Sentinel] Alert portafoglio inviato per {ticker} ({change_pct:+.2f}%)!")
                    return f"portfolio_alert_{ticker}"

            except Exception as e_port:
                logger.warning(f"[Sentinel] Errore verifica portafoglio {ticker}: {e_port}")

        # ---------------------------------------------------------
        # 4. VERIFICA GRANDI ASSET MONDIALI (Mega-Cap & Macro Barometers)
        # ---------------------------------------------------------
        # Nel weekend, le borse azionarie tradizionali e i benchmark sono chiusi: saltiamo per evitare falsi allarmi
        if weekend_mode:
            logger.info("[Sentinel] Modalità Weekend attiva: controllo grandi asset azionari tradizionali sospeso.")
            return "weekend_crypto_only"
        # Verifica orario di mercato per titoli azionari USA
        # Prima delle 10:00 CET le azioni USA sono ferme e mostrano la variazione di IERI:
        # non inviare alert su dati non aggiornati di ieri mattina!
        current_hour_rome = datetime.now(ROME_TZ).hour
        is_us_equities_trading_hours = (current_hour_rome >= 10 and current_hour_rome < 23)

        # Solo i Grandi della Terra, Zero Spazzatura
        major_assets = [
            # 1. Mega-Cap Tech & AI Leaders
            {"ticker": "NVDA", "name": "NVIDIA Corp.", "threshold": 2.8, "type": "megacap"},
            {"ticker": "TSLA", "name": "Tesla Inc.", "threshold": 2.8, "type": "megacap"},
            {"ticker": "AAPL", "name": "Apple Inc.", "threshold": 2.5, "type": "megacap"},
            {"ticker": "MSFT", "name": "Microsoft Corp.", "threshold": 2.5, "type": "megacap"},
            {"ticker": "AMZN", "name": "Amazon.com Inc.", "threshold": 2.5, "type": "megacap"},
            {"ticker": "GOOGL", "name": "Alphabet Inc.", "threshold": 2.5, "type": "megacap"},
            {"ticker": "META", "name": "Meta Platforms", "threshold": 2.8, "type": "megacap"},
            {"ticker": "PLTR", "name": "Palantir Technologies", "threshold": 3.0, "type": "growth_leader"},
            {"ticker": "AVGO", "name": "Broadcom Inc.", "threshold": 2.8, "type": "growth_leader"},
            {"ticker": "AMD", "name": "Advanced Micro Devices", "threshold": 3.0, "type": "growth_leader"},
            {"ticker": "ASML", "name": "ASML Holding", "threshold": 2.8, "type": "growth_leader"},
            {"ticker": "ARM", "name": "ARM Holdings", "threshold": 3.2, "type": "growth_leader"},
            {"ticker": "COIN", "name": "Coinbase Global", "threshold": 3.5, "type": "crypto_proxy"},
            {"ticker": "MSTR", "name": "MicroStrategy Inc.", "threshold": 4.0, "type": "crypto_proxy"},

            # 2. Difesa, Aerospazio & Cyber-Security
            {"ticker": "LMT", "name": "Lockheed Martin", "threshold": 2.0, "type": "defense"},
            {"ticker": "RTX", "name": "RTX Corp (Raytheon)", "threshold": 2.0, "type": "defense"},
            {"ticker": "NOC", "name": "Northrop Grumman", "threshold": 2.0, "type": "defense"},
            {"ticker": "GD", "name": "General Dynamics", "threshold": 2.0, "type": "defense"},
            {"ticker": "PANW", "name": "Palo Alto Networks", "threshold": 3.0, "type": "defense"},
            {"ticker": "CRWD", "name": "CrowdStrike Holdings", "threshold": 3.2, "type": "defense"},

            # 3. Energia, Uranio, Nucleare & Utilities AI
            {"ticker": "VST", "name": "Vistra Corp (AI Power)", "threshold": 3.0, "type": "growth_leader"},
            {"ticker": "CEG", "name": "Constellation Energy", "threshold": 3.0, "type": "growth_leader"},
            {"ticker": "CCJ", "name": "Cameco Corp (Uranio)", "threshold": 3.0, "type": "commodity"},
            {"ticker": "SMR", "name": "NuScale Power (SMR)", "threshold": 4.0, "type": "growth_leader"},
            {"ticker": "XOM", "name": "ExxonMobil Corp", "threshold": 2.2, "type": "energy"},
            {"ticker": "CVX", "name": "Chevron Corp", "threshold": 2.2, "type": "energy"},

            # 4. Sanità, Pharma & GLP-1
            {"ticker": "LLY", "name": "Eli Lilly (Pharma GLP-1)", "threshold": 2.5, "type": "pharma"},
            {"ticker": "NVO", "name": "Novo Nordisk", "threshold": 2.5, "type": "pharma"},
            {"ticker": "ISRG", "name": "Intuitive Surgical (Robotics)", "threshold": 2.8, "type": "pharma"},
            {"ticker": "ABBV", "name": "AbbVie Inc", "threshold": 2.2, "type": "pharma"},

            # 5. Finanza Globale, Banche d'Affari & Carte
            {"ticker": "JPM", "name": "JPMorgan Chase", "threshold": 2.0, "type": "finance"},
            {"ticker": "GS", "name": "Goldman Sachs Group", "threshold": 2.2, "type": "finance"},
            {"ticker": "V", "name": "Visa Inc.", "threshold": 1.8, "type": "finance"},

            # 6. Industria, Consumi Resilienti & Campioni Europei
            {"ticker": "CAT", "name": "Caterpillar Inc.", "threshold": 2.2, "type": "industry"},
            {"ticker": "GE", "name": "GE Aerospace", "threshold": 2.5, "type": "industry"},
            {"ticker": "COST", "name": "Costco Wholesale", "threshold": 2.0, "type": "consumer"},
            {"ticker": "RACE.MI", "name": "Ferrari N.V. (Milano)", "threshold": 2.0, "type": "luxury"},
            {"ticker": "UCG.MI", "name": "UniCredit S.p.A.", "threshold": 2.2, "type": "europe"},
            {"ticker": "SAP.DE", "name": "SAP SE (Xetra)", "threshold": 2.0, "type": "europe"},

            # 7. Termometri Macroeconomici & Materie Prime (Anticipatori Sistemici)
            {"ticker": "GC=F", "name": "Oro Spot / Gold", "threshold": 1.5, "type": "commodity"},
            {"ticker": "SI=F", "name": "Argento Spot / Silver", "threshold": 2.2, "type": "commodity"},
            {"ticker": "BZ=F", "name": "Petrolio Brent", "threshold": 2.2, "type": "commodity"},
            {"ticker": "CL=F", "name": "Petrolio WTI", "threshold": 2.2, "type": "commodity"},
            {"ticker": "HG=F", "name": "Rame / High Grade Copper", "threshold": 2.0, "type": "commodity"},
            {"ticker": "^VIX", "name": "Indice Volatilità VIX", "threshold": 8.0, "type": "vix_spike"},
            {"ticker": "^TNX", "name": "Rendimento US 10Y Treasury (Tassi)", "threshold": 2.0, "type": "yield_spike"},
            {"ticker": "DX-Y.NYB", "name": "Indice Dollaro USA (DXY)", "threshold": 0.6, "type": "dollar_spike"},
            {"ticker": "^GSPC", "name": "Indice S&P 500", "threshold": 1.2, "type": "benchmark"},
            {"ticker": "^IXIC", "name": "Indice Nasdaq Composite", "threshold": 1.2, "type": "benchmark"}
        ]

        for ma in major_assets:
            ticker = ma["ticker"]
            asset_type = ma.get("type", "")

            # Se è un titolo azionario USA (megacap, growth_leader, crypto_proxy, chip, defense, pharma, finance, industry)
            # e siamo prima delle 10:00 CET, salta il controllo: le borse USA sono chiuse e il dato è la chiusura di ieri!
            if asset_type in ["megacap", "growth_leader", "crypto_proxy", "chip", "defense", "pharma", "finance", "industry", "luxury", "commodity", "energy"]:
                if not is_us_equities_trading_hours:
                    continue

            last_alert = self.ticker_cooldowns.get(ticker, 0.0)
            if now_ts - last_alert < self.cooldown_seconds:
                continue

            try:
                quote = MarketDataService.get_realtime_quote(ticker)
                last_price = quote.get("last_price", 0.0)
                change_pct = quote.get("change_pct", 0.0)

                if last_price <= 0:
                    continue

                threshold = ma["threshold"]
                is_trigger = False

                if ma.get("type") in ["vix_spike", "yield_spike", "dollar_spike"]:
                    # Termometri macro: scattano su balzo rialzista che drena liquidità azionaria
                    is_trigger = change_pct >= threshold
                else:
                    is_trigger = abs(change_pct) >= threshold

                if is_trigger:
                    payload = {
                        "ticker": ticker,
                        "asset_name": ma["name"],
                        "price_eur": last_price,
                        "change_pct": change_pct,
                        "threshold_triggered": threshold,
                        "asset_type": ma["type"],
                        "note": "Movimento significativo sui grandi asset globali con potenziale contagio su liquidità e portafoglio."
                    }

                    alert_msg = self.llm_svc.generate_sentinel_alert(
                        alert_type="major_asset_outlier",
                        payload=payload,
                        user_portfolio=user_portfolio,
                        user_profile=user_profile,
                        memory_context=memory_context
                    )

                    if not alert_msg:
                        dir_icon = "📈" if change_pct > 0 else "📉"
                        alert_msg = (
                            f"🌍 *RADAR SENTINELLA MACRO: {ma['name'].upper()}* (`{ticker}`)\n\n"
                            f"{dir_icon} *Anomalia Rilevata:* Movimento del *{change_pct:+.2f}%* a quota *{last_price:.2f}* (soglia: {threshold}%)."
                        )

                    keyboard = [
                        [
                            InlineKeyboardButton("💎 Simula Piano Ingresso", callback_data=f"sim_{ticker}"),
                            InlineKeyboardButton("🔄 Cicli & Elliott", callback_data=f"quant_{ticker}")
                        ],
                        [
                            InlineKeyboardButton("⚡ Saldo Alpaca", callback_data="alpaca_refresh")
                        ]
                    ]
                    markup = InlineKeyboardMarkup(keyboard)
                    await self._broadcast_alert(app, chat_ids, alert_msg, reply_markup=markup)
                    self.ticker_cooldowns[ticker] = now_ts
                    self.alerts_sent_today += 1
                    self._save_current_state()
                    logger.info(f"[Sentinel] Alert grande asset inviato per {ticker} ({change_pct:+.2f}%)!")
                    return f"major_asset_alert_{ticker}"

            except Exception as e_ma:
                logger.warning(f"[Sentinel] Errore verifica grande asset {ticker}: {e_ma}")

        # ---------------------------------------------------------
        # 5. RADAR PREDITTIVO: SQUEEZE IMMINENTI & DIVERGENZE SMART MONEY
        # ---------------------------------------------------------
        # Scansiona i leader di mercato alla ricerca di compressione di volatilità (pre-esplosione)
        predictive_candidates = [
            "NVDA", "TSLA", "PLTR", "VST", "AAPL", "AMD", "AVGO", "COIN",
            "LMT", "LLY", "CCJ", "XOM", "GC=F", "CL=F", "BTC-EUR", "SOL-EUR"
        ]
        for cand in predictive_candidates:
            cand_last_alert = self.ticker_cooldowns.get(f"pred_{cand}", 0.0)
            if now_ts - cand_last_alert < (self.cooldown_seconds * 2):  # Cooldown 8 ore per alert predittivi
                continue

            try:
                df_c = MarketDataService.get_ticker_history(cand, period="3mo", interval="1d")
                if df_c.empty or len(df_c) < 30:
                    continue

                df_ind = TechnicalAnalysisService.calculate_indicators(df_c)
                tech_summ = TechnicalAnalysisService.get_latest_technical_summary(df_ind)
                
                # Squeeze Alert (Bande dentro Keltner Channels: compressione prima dell'esplosione direzionale)
                if tech_summ.get("in_squeeze"):
                    curr_p = tech_summ.get("current_price", 0.0)
                    atr = tech_summ.get("atr_14", 0.0)
                    bias = tech_summ.get("smart_money_bias", "NEUTRALE")
                    upper_trigger = round(curr_p + (atr * 1.2), 2)
                    lower_trigger = round(curr_p - (atr * 1.2), 2)

                    pred_msg = (
                        f"🔮 *RADAR SENTINELLA PREDITTIVO: VOLATILITY SQUEEZE*\n"
                        f"────────────────────────\n"
                        f"• *Asset Sotto Compressione:* `{cand}`\n"
                        f"• *Prezzo Attuale:* `${curr_p:.2f}` (Bande compresse al minimo)\n"
                        f"• *Flusso Smart Money (OBV):* *{bias}*\n"
                        f"• *Escursione Statistica Attesa (ATR):* `±${atr:.2f}`\n\n"
                        f"⚡ *ANALISI ANTICIPATORIA:*\n"
                        f"Il titolo ha terminato lo scarico di volatilità ed è in accumulo di energia compressa. Rottura esplosiva imminente.\n"
                        f"• *Trigger Breakout Long:* Superamento confermato di `${upper_trigger}`\n"
                        f"• *Trigger Breakdown Short:* Rottura al ribasso di `${lower_trigger}`"
                    )

                    keyboard = [
                        [InlineKeyboardButton(f"⚡ Simula Piano {cand}", callback_data=f"sim_{cand}")],
                        [InlineKeyboardButton("🔄 Cicli Hurst & Elliott", callback_data=f"quant_{cand}")]
                    ]
                    markup = InlineKeyboardMarkup(keyboard)
                    await self._broadcast_alert(app, chat_ids, pred_msg, reply_markup=markup)
                    self.ticker_cooldowns[f"pred_{cand}"] = now_ts
                    self.alerts_sent_today += 1
                    self._save_current_state()
                    logger.info(f"[Sentinel] Predictive Squeeze alert inviato per {cand}!")
                    return f"predictive_squeeze_{cand}"

            except Exception as e_pred:
                logger.warning(f"[Sentinel] Errore radar predittivo per {cand}: {e_pred}")

        return "no_triggers"

    async def _broadcast_alert(self, app, chat_ids: Set[int], message_text: str, reply_markup=None):
        """Invia in modo sicuro il messaggio formattato a tutti gli utenti attivi con fallback testuale e salvataggio DB."""
        cleaned_text = clean_telegram_markdown(message_text)
        for chat_id in chat_ids:
            try:
                await app.bot.send_message(chat_id=chat_id, text=cleaned_text, parse_mode="Markdown", reply_markup=reply_markup)
                try:
                    self.supabase_svc.log_message(chat_id, "assistant", cleaned_text)
                except Exception:
                    pass
            except Exception as e:
                logger.warning(f"[Sentinel] Errore invio alert formattato a {chat_id} ({e}): fallback plain text")
                try:
                    await app.bot.send_message(chat_id=chat_id, text=message_text, reply_markup=reply_markup)
                    try:
                        self.supabase_svc.log_message(chat_id, "assistant", message_text)
                    except Exception:
                        pass
                except Exception as e2:
                    logger.error(f"[Sentinel] Errore critico invio alert a {chat_id}: {e2}")

    def get_sentinel_dashboard(self) -> Dict[str, Any]:
        """Restituisce lo stato operativo completo e dettagliato della sentinella per il comando /sentinel."""
        now = datetime.now(ROME_TZ)
        return {
            "status": "Vigilante e Operativo 24/7",
            "active_hours": "08:00 - 22:00 CET",
            "current_time_cet": now.strftime("%H:%M:%S"),
            "alerts_sent_today": f"{self.alerts_sent_today}/{self.max_alerts_per_day}",
            "cooldown_period": "4 ore per singolo asset | 3 ore geopolitica",
            "monitored_assets": [
                "MSCI World Core (XDWD)", "MSCI World Momentum (XDEM)",
                "BYD Co. (BYDDF)", "Bitcoin (BTC)", "Cardano (ADA)",
                "NVIDIA (NVDA)", "Tesla (TSLA)", "Apple (AAPL)", "Microsoft (MSFT)",
                "Amazon (AMZN)", "Alphabet (GOOGL)", "Meta (META)", "Palantir (PLTR)",
                "Oro Spot (GC=F / SGLD)", "Petrolio Brent (BZ=F)", "Indice VIX (^VIX)", "US 10Y Yield (^TNX)"
            ],
            "active_triggers": [
                "Variazione ETF Core anticipata (|Δ| >= 1.2%)",
                "Variazione Azioni portafoglio (|Δ| >= 2.2%)",
                "Variazione Crypto portafoglio (|Δ| >= 3.5%)",
                "Mega-Cap Tech & AI Leader (|Δ| >= 2.8%)",
                "Materie Prime & Macro (Oro 1.5%, Brent 2.2%, VIX Spike >= +8.0%)",
                "Detector Geopolitico & Macro Shock (Wire terminal FinancialJuice & Breaking)",
                "Capitol Hill STOCK Act Disclosures (Nancy Pelosi PTR)"
            ],
            "detection_pillars": [
                {
                    "name": "💼 Portafoglio Dinamico (Supabase)",
                    "rule": "ETF Core: |Δ| >= 1.2% | Azioni: |Δ| >= 2.2% | Crypto: |Δ| >= 3.5%"
                },
                {
                    "name": "🌍 Grandi della Terra (Mega-Cap & AI Leaders)",
                    "rule": "NVDA, TSLA, AAPL, MSFT, AMZN, GOOGL, META, PLTR (|Δ| >= 2.8%)"
                },
                {
                    "name": "⚖️ Termometri Macro & Materie Prime",
                    "rule": "Oro: |Δ| >= 1.5% | Brent: |Δ| >= 2.2% | VIX: Spike >= +8.0% | US 10Y: |Δ| >= 2.5%"
                },
                {
                    "name": "🚨 Detector Geopolitico & Macro Shock",
                    "rule": "Scansione continua wire terminal (FinancialJuice) & breaking news su guerre, dazi, tassi e banche"
                },
                {
                    "name": "🏛️ Capitol Hill & Trump Disclosure Tracker",
                    "rule": "Intercettazione tempestiva report STOCK Act (Hon. Nancy Pelosi, Congresso USA) e Form 4 SEC EDGAR (Donald J. Trump & DJT Network)"
                }
            ]
        }

    _PELOSI_TTL_S = 3600.0
    _NEWS_TTL_S = 900.0

    def _cached_pelosi_reports(self) -> List[Dict[str, Any]]:
        """PTR Pelosi con cache di 1h: prima si scaricava l'indice a ogni candidato."""
        now = time.time()
        cache = getattr(self, "_pelosi_cache", None)
        if cache and now - cache[0] < self._PELOSI_TTL_S:
            return cache[1]
        try:
            reports = self.day_trader_svc.get_congress_trades(member="pelosi", max_reports=3) or []
        except Exception as e:
            logger.warning(f"Sentinel: lettura PTR Pelosi fallita: {e}")
            reports = cache[1] if cache else []
        self._pelosi_cache = (now, reports)
        return reports

    def _cached_asset_news(self, clean_sym: str, raw_symbol: str) -> List[Dict[str, Any]]:
        """Headline recenti per l'asset (cache 15 min per simbolo)."""
        now = time.time()
        cache = getattr(self, "_news_cache", None)
        if cache is None:
            cache = self._news_cache = {}
        hit = cache.get(clean_sym)
        if hit and now - hit[0] < self._NEWS_TTL_S:
            return hit[1]
        is_crypto = raw_symbol.upper().endswith(("USDT", "-USD"))
        if is_crypto:
            name = CRYPTO_NEWS_NAMES.get(clean_sym, clean_sym)
            query = f"{name} crypto when:1d"
        else:
            query = f"{clean_sym} stock when:1d"
        try:
            items = NewsSentimentService.fetch_google_realtime_news(query=query, max_items=3) or []
        except Exception as e:
            logger.warning(f"Sentinel: news per {clean_sym} non disponibili: {e}")
            items = hit[1] if hit else []
        cache[clean_sym] = (now, items)
        return items

    def get_asset_fundamental_sentiment(self, symbol: str) -> Dict[str, Any]:
        """
        Valuta il sentiment fondamentale e informativo per un dato asset (Crypto o Wall Street).
        Interroga:
        1. Disclosure politiche recenti (es. Nancy Pelosi / Congress su NVDA, MSFT, AAPL)
        2. Squawk wire / Breaking News aziendali recenti (sentiment positivo vs warning/downgrade)
        3. Livello di allarme VIX o macro
        Restituisce un dizionario con sentiment ('BULLISH', 'BEARISH', 'NEUTRAL'), score (-1.0 a +1.0) e boost flag.
        """
        clean_sym = symbol.replace("USDT", "").replace("-USD", "").upper()
        res = {
            "symbol": clean_sym,
            "sentiment": "NEUTRAL",
            "score": 0.0,
            "has_political_interest": False,
            "has_breaking_catalyst": False,
            "reasons": []
        }
        try:
            # 1. Trade politici recenti (Nancy Pelosi / Congress). get_congress_trades restituisce le righe
            #    sotto "transactions" con il campo "type" (Purchase / Sale ...). Prima si leggeva "trades"/"side"
            #    e il match non avveniva mai. Match esatto sul ticker (niente "SOL" dentro "SOLV").
            for rep in self._cached_pelosi_reports():
                for tr in rep.get("transactions", []) or []:
                    t_sym = str(tr.get("ticker") or "").upper().strip()
                    if not t_sym or t_sym != clean_sym:
                        continue
                    side = str(tr.get("type") or tr.get("side") or "").upper()
                    res["has_political_interest"] = True
                    if "PURCHASE" in side or "BUY" in side:
                        res["score"] += 0.45
                        res["reasons"].append("Acquisto istituzionale Capitol Hill (Nancy Pelosi PTR)")
                    elif "SALE" in side or "SELL" in side:
                        res["score"] -= 0.45
                        res["reasons"].append("Vendita istituzionale Capitol Hill (Nancy Pelosi PTR)")

            # 2. Breaking news sull'asset (Google News RSS, ultime 24h). Prima si importavano funzioni
            #    inesistenti (ImportError silenziato): le news non contavano mai.
            for item in self._cached_asset_news(clean_sym, symbol):
                delta = news_headline_score(item.get("title", ""))
                if delta > 0:
                    res["score"] += delta
                    res["reasons"].append("News flow positivo / upgrade")
                elif delta < 0:
                    res["score"] += delta
                    res["reasons"].append("News flow avverso / downgrade")

            # Sintesi sentiment finale
            if res["score"] >= 0.25:
                res["sentiment"] = "BULLISH"
                res["has_breaking_catalyst"] = True
            elif res["score"] <= -0.25:
                res["sentiment"] = "BEARISH"
            else:
                res["sentiment"] = "NEUTRAL"

        except Exception as e_f:
            logger.warning(f"Errore calcolo fundamental sentiment per {clean_sym}: {e_f}")

        return res
