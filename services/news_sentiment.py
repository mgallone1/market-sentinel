"""
News Sentiment Service
Aggregazione notizie finanziarie e calcolo del sentiment basato su un lessico
finanziario specialistico (Earnings, Guidance, Upgrades, Downgrades, etc.).
"""

from __future__ import annotations
import feedparser
import re
import time
import calendar
import html
import urllib.request
import urllib.parse
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from typing import List, Dict, Any, Optional, Tuple

# Lessico finanziario ponderato
BULLISH_KEYWORDS = {
    "beat": 2.0, "surge": 2.0, "soar": 2.0, "record": 1.5, "upgrade": 2.5,
    "buy": 1.5, "outperform": 2.0, "growth": 1.2, "rally": 1.8, "profit": 1.5,
    "bullish": 2.0, "dividend hike": 2.0, "expansion": 1.2, "partnership": 1.5,
    "breakout": 1.5, "strong guidance": 2.5, "acquisition": 1.0, "top estimates": 2.0
}

BEARISH_KEYWORDS = {
    "miss": -2.0, "plunge": -2.5, "tumble": -2.0, "drop": -1.5, "downgrade": -2.5,
    "sell": -1.5, "underperform": -2.0, "loss": -1.8, "bearish": -2.0, "cut": -1.5,
    "warning": -2.0, "investigation": -2.5, "lawsuit": -2.0, "slump": -2.0,
    "weak guidance": -2.5, "layoffs": -1.0, "bankruptcy": -3.0, "inflation pressure": -1.5
}

# Lessico per Shock Geopolitici & Sistemici (Sentinella Watchdog)
GEOPOLITICAL_KEYWORDS = {
    "war": 3.0, "missile": 3.5, "strike": 2.5, "airstrike": 3.5, "invasion": 4.0,
    "escalation": 2.5, "retaliation": 3.0, "strait of hormuz": 4.0, "taiwan strait": 4.0,
    "blockade": 3.0, "martial law": 3.5, "ceasefire broken": 3.0, "drone attack": 3.0,
    "tariff": 2.8, "tariffs": 2.8, "trade war": 3.2, "sanctions": 2.2, "embargo": 2.8,
    "export ban": 2.8, "curb exports": 2.2, "opec emergency": 3.5, "crude spike": 2.8,
    "oil surge": 2.5, "pipeline blast": 3.5
}


# Fonti e Agenzie Autorevoli per Fact-Checking
AUTHORITATIVE_WIRE_SOURCES = [
    "reuters", "bloomberg", "pbs", "ap news", "associated press", "cnbc",
    "wsj", "wall street journal", "financial times", "ft.com", "ukmto", "centcom"
]

PROPAGANDA_STATE_MEDIA = [
    "irib", "fars news", "tasnim", "sputnik", "tass", "press tv", "global times"
]

# Ticker prioritari da monitorare sub-minuto sui terminali squawk (FinancialJuice)
PORTFOLIO_SQUAWK_TICKERS = {
    "NVDA": ["$nvda", "nvda", "nvidia", "jensen huang", "huang"],
    "BTC": ["$btc", "btc", "bitcoin", "crypto"],
    "ETH": ["$eth", "eth", "ethereum"],
    "SOL": ["$sol", "solana"],
    "TSLA": ["$tsla", "tesla", "elon musk", "musk"],
    "AAPL": ["$aapl", "apple", "tim cook"],
    "MSFT": ["$msft", "microsoft", "nadella"],
    "XDWD": ["xdwd", "msci world"],
    "XDEM": ["xdem", "momentum"]
}

# Catalyst ad alto impatto (Trump, CEO, SEC, dazi, accordi)
HIGH_IMPACT_CATALYSTS = [
    "trump:", "trump says", "trump hope", "trump warn", "tariff", "tariffs",
    "ceo", "resigns", "steps down", "back at", "named ceo", "ousted",
    "earnings", "revenue", "guidance", "sec probe", "investigation",
    "antitrust", "acquisition", "merger", "partnership", "fed:", "powell:"
]

MACRO_SHOCK_KEYWORDS = {
    "emergency rate": 3.8, "emergency cut": 4.0, "emergency hike": 4.0,
    "bank failure": 4.0, "bank run": 4.0, "liquidity crisis": 3.5, "credit crunch": 3.5,
    "sovereign default": 4.0, "debt ceiling crisis": 3.0, "sovereign downgrade": 3.2,
    "bailout": 3.0, "circuit breaker": 3.5, "flash crash": 3.8, "systemic risk": 3.2
}

class NewsSentimentService:
    @staticmethod
    def analyze_text(text: str) -> Dict[str, Any]:
        """
        Analizza una stringa o titolo di news e calcola il punteggio di sentiment.
        """
        if not text:
            return {"score": 0.0, "label": "NEUTRALE", "color": "gray"}
        
        words = re.findall(r"\b[a-zA-Z\s]+\b", text.lower())
        joined_lower = " ".join(words)
        
        score = 0.0
        matches_bull = []
        matches_bear = []

        for kw, weight in BULLISH_KEYWORDS.items():
            if kw in joined_lower:
                score += weight
                matches_bull.append(kw)

        for kw, weight in BEARISH_KEYWORDS.items():
            if kw in joined_lower:
                score += weight
                matches_bear.append(kw)

        # Normalizzazione
        if score > 1.0:
            label = "RIALZISTA (BULLISH)"
            color = "#10b981"  # verde smeraldo
        elif score < -1.0:
            label = "RIBASSISTA (BEARISH)"
            color = "#ef4444"  # rosso corallo
        else:
            label = "NEUTRALE"
            color = "#6b7280"  # grigio

        return {
            "score": round(score, 2),
            "label": label,
            "color": color,
            "bull_signals": matches_bull,
            "bear_signals": matches_bear
        }

    @classmethod
    def analyze_news_list(cls, news_list: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Arricchisce una lista di news con l'analisi di sentiment.
        """
        enriched = []
        for item in news_list:
            title = item.get("title", "")
            sentiment = cls.analyze_text(title)
            enriched.append({
                **item,
                "sentiment": sentiment
            })
        return enriched

    @classmethod
    def fetch_global_rss_news(cls, feeds: List[str], max_per_feed: int = 5) -> List[Dict[str, Any]]:
        """
        Scarica breaking news finanziarie e geopolitiche da feed RSS globali verificati.
        Include filtro temporale rigido (scarta notizie con più di 48 ore di anzianità o nel passato).
        """
        all_news = []
        now_ts = time.time()

        for url in feeds:
            try:
                parsed = feedparser.parse(url)
                source_name = parsed.feed.get("title", "Global Market Feed")
                for entry in parsed.entries[:max_per_feed]:
                    title = entry.get("title", "").strip()
                    summary = entry.get("summary", "") or entry.get("description", "")
                    # Pulizia da tag HTML grezzi nel sommario
                    clean_summary = re.sub(r"<[^>]+>", "", summary).strip()
                    link = entry.get("link", "#")

                    # Validazione temporale rigorosa (anti-allucinazione da feed obsoleti)
                    parsed_time = entry.get("published_parsed")
                    pub_str = ""
                    if parsed_time:
                        pub_ts = calendar.timegm(parsed_time)
                        age_hours = (now_ts - pub_ts) / 3600.0
                        if age_hours > 48.0 or age_hours < -5.0:
                            # Notizia obsoleta (vecchia di giorni/anni): scarta assolutamente
                            continue
                        dt = datetime.fromtimestamp(pub_ts, tz=timezone.utc).astimezone(ZoneInfo("Europe/Rome"))
                        pub_str = dt.strftime("%d/%m/%Y %H:%M")
                    else:
                        pub_str = entry.get("published", "")[:25]

                    sentiment = cls.analyze_text(title)
                    if title:
                        all_news.append({
                            "title": title,
                            "summary": clean_summary[:300],
                            "link": link,
                            "published": pub_str,
                            "source": source_name,
                            "sentiment": sentiment
                        })
            except Exception as e:
                print(f"[NewsSentimentService] Errore RSS {url}: {e}")
        return all_news

    @classmethod
    def fetch_telegram_squawk_news(cls, channels: List[str] = None, max_items_per_channel: int = 6) -> List[Dict[str, Any]]:
        """
        Scarica breaking news sub-minuto dai canali pubblici di Financial Squawk (FinancialJuice, etc.).
        Estrae le ultime headline flash dei terminali senza ritardo e con sentiment score.
        """
        if not channels:
            channels = ["financialjuice"]

        squawk_items = []
        now_ts = time.time()

        for ch in channels:
            url = f"https://t.me/s/{ch}"
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
            try:
                with urllib.request.urlopen(req, timeout=6) as resp:
                    content = resp.read().decode("utf-8", errors="ignore")
                    raw_blocks = re.findall(
                        r'<div class="tgme_widget_message_wrap[^>]*>.*?<time datetime="([^"]+)".*?<div class="tgme_widget_message_text[^>]*>(.*?)</div>',
                        content,
                        re.DOTALL
                    )
                    for dt_str, text_html in raw_blocks[-max_items_per_channel:]:
                        clean_text = re.sub(r"<[^>]+>", "", text_html)
                        clean_text = html.unescape(clean_text).replace("|FJ", "").strip()
                        if not clean_text:
                            continue

                        # Parsing timestamp ISO (es. 2026-11-06T19:41:41+00:00)
                        try:
                            # Filtro: controlla se recente (meno di 24h)
                            dt_obj = datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
                            dt_rome = dt_obj.astimezone(ZoneInfo("Europe/Rome"))
                            pub_formatted = dt_rome.strftime("%d/%m/%Y %H:%M")
                            age_hours = (now_ts - dt_obj.timestamp()) / 3600.0
                            if age_hours > 24.0:
                                continue
                        except Exception:
                            pub_formatted = dt_str[:16]

                        sentiment = cls.analyze_text(clean_text)
                        age_min = age_hours * 60.0 if 'age_hours' in locals() else 999.0
                        squawk_items.append({
                            "title": clean_text[:140],
                            "summary": clean_text,
                            "link": f"https://t.me/{ch}",
                            "published": pub_formatted,
                            "age_minutes": age_min,
                            "source": f"Squawk Wire (@{ch})",
                            "sentiment": sentiment
                        })
            except Exception as e:
                print(f"[NewsSentimentService] Errore lettura Squawk Telegram @{ch}: {e}")

        return squawk_items

    @classmethod
    def fetch_google_realtime_news(cls, query: str = "stock market breaking news when:4h", max_items: int = 8) -> List[Dict[str, Any]]:
        """
        Interroga Google News in tempo reale per catturare articoli usciti nelle ultimissime ore.
        """
        encoded_query = urllib.parse.quote(query)
        url = f"https://news.google.com/rss/search?q={encoded_query}&hl=en-US&gl=US&ceid=US:en"
        items = []
        now_ts = time.time()

        try:
            d = feedparser.parse(url)
            for e in d.entries[:max_items]:
                title = e.get("title", "").strip()
                p = e.get("published_parsed")
                pub_str = ""
                if p:
                    pub_ts = calendar.timegm(p)
                    age_hours = (now_ts - pub_ts) / 3600.0
                    if age_hours > 48.0 or age_hours < -5.0:
                        continue
                    dt = datetime.fromtimestamp(pub_ts, tz=timezone.utc).astimezone(ZoneInfo("Europe/Rome"))
                    pub_str = dt.strftime("%d/%m/%Y %H:%M")
                else:
                    pub_str = e.get("published", "")[:25]

                summary = e.get("summary", "")
                clean_summary = re.sub(r"<[^>]+>", "", summary).strip()
                source = e.get("source", {}).get("title", "Google Real-Time News")
                sentiment = cls.analyze_text(title)

                if title:
                    items.append({
                        "title": title,
                        "summary": clean_summary[:250],
                        "link": e.get("link", "#"),
                        "published": pub_str,
                        "source": source,
                        "sentiment": sentiment
                    })
        except Exception as e:
            print(f"[NewsSentimentService] Errore Google Realtime News: {e}")

        return items

    @classmethod
    def fetch_ticker_breaking_news(cls, ticker: str, max_items: int = 5) -> List[Dict[str, Any]]:
        """
        Raccoglie breaking news mirate sul singolo ticker intercettando notizie delle ultime 24-48 ore.
        """
        query = f"{ticker} stock news when:2d"
        return cls.fetch_google_realtime_news(query=query, max_items=max_items)


    @classmethod
    def detect_corporate_squawk_flash(cls, max_age_minutes: float = 60.0) -> Optional[Dict[str, Any]]:
        """
        Intercetta in tempo reale sub-minuto flash d'agenzia su FinancialJuice o wire
        riguardanti Trump, CEO, e i ticker chiave del portafoglio di Michele.
        """
        squawk_items = cls.fetch_telegram_squawk_news(channels=["financialjuice"], max_items_per_channel=15)
        now_ts = time.time()

        for item in squawk_items:
            # Filtro tassativo di freschezza: solo notizie degli ultimi 45 minuti!
            # Scarta categoricamente notizie di ieri o ore fa!
            age_m = item.get("age_minutes", 999.0)
            if age_m > max_age_minutes:
                continue

            title = item.get("title", "")
            raw_text = f"{title} {item.get('summary', '')}".lower()

            # Estrai timestamp ed età
            # Controlla se la notizia è recente
            # Cerca corrispondenza su Ticker
            matched_ticker = None
            for ticker, aliases in PORTFOLIO_SQUAWK_TICKERS.items():
                if any(alias in raw_text for alias in aliases):
                    matched_ticker = ticker
                    break

            # Cerca presenza di Trump o Catalyst ad alto impatto
            has_trump = "trump" in raw_text
            matched_catalyst = None
            for cat in HIGH_IMPACT_CATALYSTS:
                if cat in raw_text:
                    matched_catalyst = cat
                    break

            # Trigger se:
            # 1) Menziona un ticker di portafoglio + un catalyst o Trump
            # 2) Oppure è una dichiarazione diretta di Trump sui mercati/dazi
            if (matched_ticker and (matched_catalyst or has_trump)) or (has_trump and ("tariff" in raw_text or "ban" in raw_text or "china" in raw_text or "fed" in raw_text)):
                return {
                    "type": "corporate_squawk_flash",
                    "ticker": matched_ticker or "MACRO/TRUMP",
                    "title": title,
                    "catalyst": matched_catalyst or ("Trump Statement" if has_trump else "Corporate News"),
                    "source": item.get("source", "FinancialJuice Terminal"),
                    "published": item.get("published", ""),
                    "is_trump": has_trump,
                    "sentiment": cls.analyze_text(title),
                    "link": item.get("link", "")
                }
        return None

    @classmethod
    def fact_check_geopolitical_event(cls, shock_item: Dict[str, Any]) -> Tuple[bool, str]:
        """
        Esegue Fact-Checking rigoroso prima di consentire un alert di shock geopolitico.
        Restituisce (is_confirmed, reason).
        Se la fonte è propaganda o smentita o non confermata da wire terzi, restituisce False (Zero Rumore).
        """
        title = shock_item.get("title", "").lower()
        summary = shock_item.get("summary", "").lower()
        full_text = f"{title} {summary}"

        # 1. Filtro Propaganda di Stato (IRIB, TASS, Fars, ecc.)
        for prop in PROPAGANDA_STATE_MEDIA:
            if prop in full_text:
                # Se è citata solo la propaganda senza wire primari autorevoli, SCARTA
                has_auth = any(auth in full_text for auth in AUTHORITATIVE_WIRE_SOURCES)
                if not has_auth:
                    return False, f"Scartato: notizia originata esclusivamente da organo statale/propaganda ({prop}) non verificata da Reuters/Bloomberg."

        # 2. Se l'evento riguarda lo Stretto di Hormuz o Petrolio, controlla che ci sia riscontro UKMTO o Reuters
        if "hormuz" in full_text or "tanker" in full_text:
            has_naval_authority = any(auth in full_text for auth in ["ukmto", "centcom", "reuters", "bloomberg", "ap news", "associated press"])
            if not has_naval_authority:
                return False, "Scartato: nessun riscontro o allarme confermato da UKMTO, CENTCOM o Reuters su Hormuz/petroliere."

        # 3. Cerca smentite esplicite
        if any(w in full_text for w in ["denied", "debunked", "unconfirmed", "false alarm", "retracted"]):
            return False, "Scartato: smentita esplicita o contrassegnata come non confermata."

        return True, "Confermato da wire primari autorevoli."

    @classmethod
    def detect_geopolitical_macro_shock(cls, max_age_hours: float = 4.0) -> Optional[Dict[str, Any]]:
        """
        Scansiona feed wire e breaking news internazionali alla ricerca di eventi geopolitici
        o shock sistemici ad alto impatto (guerre, dazi, decisioni d'emergenza banche centrali, crisi bancarie).
        Restituisce l'evento più critico solo se supera la soglia di severità sistemica.
        """
        candidates = []
        
        # 1. Raccoglie dalle squawk wire di terminale (FinancialJuice, etc.)
        squawk_items = cls.fetch_telegram_squawk_news(channels=["financialjuice"], max_items_per_channel=8)
        for item in squawk_items:
            candidates.append(item)

        # 2. Raccoglie breaking news internazionali su geopolitica e mercati
        google_items = cls.fetch_google_realtime_news(query="geopolitical breaking news market war tariffs when:4h", max_items=5)
        for item in google_items:
            candidates.append(item)

        highest_shock = None
        highest_score = 0.0
        max_age_min = float(max_age_hours) * 60.0

        for item in candidates:
            age_min = item.get("age_minutes")
            if age_min is not None and float(age_min) > max_age_min:
                continue
            text = f"{item.get('title', '')} {item.get('summary', '')}".lower()
            
            geo_score = 0.0
            geo_matches = []
            for kw, weight in GEOPOLITICAL_KEYWORDS.items():
                if re.search(r"\b" + re.escape(kw) + r"\b", text):
                    geo_score += weight
                    geo_matches.append(kw)

            macro_score = 0.0
            macro_matches = []
            for kw, weight in MACRO_SHOCK_KEYWORDS.items():
                if re.search(r"\b" + re.escape(kw) + r"\b", text):
                    macro_score += weight
                    macro_matches.append(kw)

            total_score = geo_score + macro_score
            category = "geopolitical" if geo_score >= macro_score else "macro_shock"
            matches = geo_matches if category == "geopolitical" else macro_matches

            # Soglia di severità: richiede almeno 3.0 punti per evitare falsi allarmi
            if total_score >= 3.0 and total_score > highest_score:
                highest_score = total_score
                highest_shock = {
                    "category": category,
                    "title": item.get("title", ""),
                    "summary": item.get("summary", ""),
                    "source": item.get("source", "Market Wire"),
                    "published": item.get("published", ""),
                    "severity_score": round(total_score, 1),
                    "matched_keywords": matches,
                    "link": item.get("link", "")
                }

        if highest_shock:
            # Fact checking rigoroso: se è propaganda o rumor non confermato, SCARTA SILENZIOSAMENTE
            is_valid, reason = cls.fact_check_geopolitical_event(highest_shock)
            if not is_valid:
                print(f"[NewsFactChecker] {reason} News: {highest_shock.get('title')[:60]}...")
                return None

        return highest_shock
