import json
import math
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

import requests

import config
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import CallbackQueryHandler, CommandHandler, Updater
from tradingview_ta import Interval, TA_Handler, get_multiple_analysis

INTERVAL_MAP = {
    "1m": Interval.INTERVAL_1_MINUTE,
    "5m": Interval.INTERVAL_5_MINUTES,
    "15m": Interval.INTERVAL_15_MINUTES,
    "30m": Interval.INTERVAL_30_MINUTES,
    "1h": Interval.INTERVAL_1_HOUR,
    "2h": Interval.INTERVAL_2_HOURS,
    "4h": Interval.INTERVAL_4_HOURS,
    "1d": Interval.INTERVAL_1_DAY,
}

# Только выделенные 15 валютных пар (реальный форекс)
PAIRS = [
    "EURUSD", "GBPUSD", "USDJPY",
    "AUDUSD", "USDCAD", "USDCHF",
    "EURGBP", "EURJPY", "GBPJPY",
    "AUDJPY", "EURCHF", "EURAUD",
    "EURCAD", "GBPAUD", "GBPCAD",
]

WATCHLIST = PAIRS[:]
TF_BUTTONS = ["5m", "15m", "1h", "4h"]

HORIZON_MAP = {
    "1m": "5–20 минут",
    "5m": "20–60 минут",
    "15m": "1–4 часа",
    "30m": "2–6 часов",
    "1h": "4–12 часов",
    "2h": "8–24 часа",
    "4h": "1–3 дня",
    "1d": "3–10 дней",
}

CHECK_DELAY_MIN = {
    "1m": 15,
    "5m": 30,
    "15m": 60,
    "30m": 120,
    "1h": 240,
    "2h": 360,
    "4h": 720,
    "1d": 1440,
}

LOG_FILE = "signals_log.json"
DEFAULT_TF = "15m"

# Если хочешь свой стикер — вставь file_id от @idstickerbot
CUSTOM_STICKER_ID = ""

REAL_FOREX_EXCHANGES = ("FX_IDC", "OANDA", "FOREXCOM")
REAL_CRYPTO_EXCHANGES = ("BINANCE",)

# Кэш внешних запросов (увеличен, чтобы не ловить 429)
_CACHE = {}
_CACHE_TTL = {
    "calendar": 1200,
    "news": 900,
    "strength": 900,
    "cot": 3600,
    "oi": 300,
    "corr": 900,
    "tv": 240,          # 4 минуты
}

# Троттлинг запросов к TradingView
_TV_LOCK = threading.Lock()
_LAST_TV_CALL = [0.0]
MIN_TV_INTERVAL = 1.2   # сек между запросами

CURRENCY_SYMBOLS = ["EUR", "GBP", "USD", "JPY", "AUD", "CAD", "CHF", "NZD"]

CFTC_MAP = {
    "EUR": "EURO FX",
    "GBP": "BRITISH POUND",
    "JPY": "JAPANESE YEN",
    "CHF": "SWISS FRANC",
    "CAD": "CANADIAN DOLLAR",
    "AUD": "AUSTRALIAN DOLLAR",
    "NZD": "NEW ZEALAND DOLLAR",
    "USD": "U.S. DOLLAR INDEX",
    "XAU": "GOLD",
    "XAG": "SILVER",
    "BTC": "BITCOIN",
}

NEWS_POS_WORDS = [
    "beat", "beats", "surge", "surges", "rally", "rallies", "gain", "gains",
    "rise", "rises", "strong", "stronger", "bullish", "optimism", "growth",
    "upgrade", "record", "profit", "profits", "jump", "jumps", "boost",
    "positive", "recovery", "demand", "hawkish", "hike", "tightening",
    "resilient", "outperform", "upside",
]
NEWS_NEG_WORDS = [
    "miss", "misses", "drop", "drops", "fall", "falls", "weak", "weaker",
    "bearish", "recession", "fear", "fears", "loss", "losses", "plunge",
    "crash", "cut", "cuts", "downgrade", "negative", "risk", "selloff",
    "pressure", "slump", "tumble", "dovish", "easing", "slowdown",
    "contraction", "downside", "layoffs",
]
HAWKISH_WORDS = [
    "rate hike", "hike rates", "tightening", "hawkish", "higher for longer",
    "sticky inflation", "inflation risks", "restrictive", "raise rates",
]
DOVISH_WORDS = [
    "rate cut", "cut rates", "easing", "dovish", "pivot", "recession risk",
    "disinflation", "slowdown", "lower rates", "pause",
]
INVERTED_METRICS = [
    "unemployment", "jobless", "claims", "trade balance", "budget", "deficit",
]


# ------------------ Кэш, троттлинг и хелперы ------------------

def cache_get(key, ttl_key):
    item = _CACHE.get(key)
    if not item:
        return None
    ts, val = item
    if time.time() - ts > _CACHE_TTL.get(ttl_key, 600):
        return None
    return val


def cache_get_any(key):
    """Вернуть кэш даже если он устарел (спасение при 429)."""
    item = _CACHE.get(key)
    if not item:
        return None
    return item[1]


def cache_set(key, val):
    _CACHE[key] = (time.time(), val)
    return val


def throttle_tv():
    with _TV_LOCK:
        now = time.time()
        wait = MIN_TV_INTERVAL - (now - _LAST_TV_CALL[0])
        if wait > 0:
            time.sleep(wait)
        _LAST_TV_CALL[0] = time.time()


def sanitize_symbol(symbol):
    return (
        symbol.upper()
        .replace("/", "")
        .replace("-", "")
        .replace("_", "")
        .replace(" ", "")
        .strip()
    )


def is_otc_symbol(symbol):
    return "OTC" in symbol.upper()


def format_pair(symbol):
    s = symbol.upper().strip()
    for quote in ("USDT", "USDC", "BUSD"):
        if s.endswith(quote) and len(s) > len(quote):
            return f"{s[:-len(quote)]}/{quote}"
    if len(s) == 6:
        return f"{s[:3]}/{s[3:]}"
    return s


def is_crypto(symbol):
    s = symbol.upper()
    return "USDT" in s or "USDC" in s or s in ("BTC", "ETH", "SOL")


def split_pair_currencies(symbol):
    s = sanitize_symbol(symbol)
    if s.startswith("XAU") or s.startswith("XAG"):
        return s[:3], s[3:6]
    if s.endswith("USDT"):
        return s[:-4], "USDT"
    if len(s) == 6:
        return s[:3], s[3:]
    return s, "USD"


def send_fun_animation(context, chat_id):
    try:
        if CUSTOM_STICKER_ID:
            context.bot.send_sticker(chat_id=chat_id, sticker=CUSTOM_STICKER_ID)
        else:
            context.bot.send_dice(chat_id=chat_id, emoji="🎯")
    except Exception as e:
        print("[!] fun animation error:", e)


def is_weekend_utc():
    return datetime.now(timezone.utc).weekday() >= 5


def get_session_note():
    hour = datetime.now(timezone.utc).hour
    wd = datetime.now(timezone.utc).weekday()
    if wd >= 5:
        return "Выходные 🛌 (форекс закрыт, котировки могут быть неактуальны)"
    if 0 <= hour < 7:
        return "Азия 🌙 (по мажорам часто тихо)"
    if 7 <= hour < 12:
        return "Лондон ☕ (активная сессия)"
    if 12 <= hour < 16:
        return "Лондон + Нью-Йорк ⚡ (пересечение, волатильно)"
    if 16 <= hour < 21:
        return "Нью-Йорк 🗽 (активная сессия)"
    return "Поздняя Америка / Азия 🛌 (затишье)"


# ------------------ Реальные данные TradingView (без OTC) ------------------

def _extract_exchange_from_key(key):
    if ":" in key:
        return key.split(":", 1)[0]
    return "FX_IDC"


def fetch_tv_analysis(symbol, timeframe, force=False):
    sym = sanitize_symbol(symbol)
    if is_otc_symbol(sym):
        raise ValueError("OTC-пары отключены: бот работает только с реальными рынками")

    cache_key = f"tv_{sym}_{timeframe}"
    if not force:
        cached = cache_get(cache_key, "tv")
        if cached is not None:
            return cached

    candidates = []
    if is_crypto(sym):
        for ex in REAL_CRYPTO_EXCHANGES:
            candidates.append(("crypto", ex))
    elif sym in ("XAUUSD", "XAGUSD"):
        candidates = [
            ("cfd", "OANDA"),
            ("cfd", "FX_IDC"),
            ("forex", "FX_IDC"),
            ("forex", "OANDA"),
        ]
    else:
        for ex in REAL_FOREX_EXCHANGES:
            candidates.append(("forex", ex))

    last_err = None
    for attempt in range(2):
        for screener, exchange in candidates:
            if "OTC" in exchange.upper():
                continue
            try:
                throttle_tv()
                h = TA_Handler(
                    symbol=sym,
                    screener=screener,
                    exchange=exchange,
                    interval=INTERVAL_MAP[timeframe],
                )
                analysis = h.get_analysis()
                ex_name = str(getattr(analysis, "exchange", exchange) or exchange)
                sym_name = str(getattr(analysis, "symbol", sym) or sym)
                if "OTC" in ex_name.upper() or "OTC" in sym_name.upper():
                    continue
                meta = {
                    "exchange": ex_name,
                    "screener": str(getattr(analysis, "screener", screener) or screener),
                    "symbol": sym_name,
                    "is_otc": False,
                }
                return cache_set(cache_key, (analysis, meta))
            except Exception as e:
                last_err = e
                msg = str(e)
                if "429" in msg:
                    # Ждём и пробуем ещё раз
                    time.sleep(4)
                    break
                continue
        else:
            break

    # Если 429 или сбой — отдаём устаревший кэш, если он есть
    stale = cache_get_any(cache_key)
    if stale is not None:
        return stale

    raise ValueError(
        f"Нет реальных данных по {format_pair(sym)} ({timeframe}). Причина: {last_err}"
    )


def fetch_multiple_tv(symbols, timeframe):
    """Пакетный запрос сразу по нескольким парам (сильно снижает риск 429)."""
    if timeframe not in INTERVAL_MAP:
        raise ValueError(f"Неверный таймфрейм: {timeframe}")

    result = {}
    to_fetch = []
    for raw in symbols:
        s = sanitize_symbol(raw)
        if is_otc_symbol(s):
            continue
        cached = cache_get(f"tv_{s}_{timeframe}", "tv")
        if cached is not None:
            result[s] = cached
        else:
            to_fetch.append(s)

    if not to_fetch:
        return result

    # Пакетно запрашиваем форекс через FX_IDC
    forex_syms = [s for s in to_fetch if not is_crypto(s) and s not in ("XAUUSD", "XAGUSD")]
    if forex_syms:
        try:
            throttle_tv()
            tv_symbols = [f"FX_IDC:{s}" for s in forex_syms]
            data = get_multiple_analysis(
                screener="forex",
                interval=INTERVAL_MAP[timeframe],
                symbols=tv_symbols,
            )
            for s in list(forex_syms):
                key = f"FX_IDC:{s}"
                analysis = data.get(key)
                if analysis is not None:
                    ex = _extract_exchange_from_key(key)
                    meta = {
                        "exchange": ex,
                        "screener": "forex",
                        "symbol": s,
                        "is_otc": False,
                    }
                    cache_set(f"tv_{s}_{timeframe}", (analysis, meta))
                    result[s] = (analysis, meta)
                    to_fetch.remove(s)
        except Exception as e:
            print("[!] batch TV error:", e)

    # Оставшиеся (крипта/металлы или не ответившие) — по одному с паузой
    for s in list(to_fetch):
        try:
            result[s] = fetch_tv_analysis(s, timeframe)
        except Exception as e:
            print(f"[!] individual TV error {s}: {e}")

    return result


def get_higher_tfs(tf):
    if tf in ("1m", "5m"):
        return ["15m", "1h"]
    if tf in ("15m", "30m"):
        return ["1h", "4h"]
    if tf in ("1h", "2h"):
        return ["4h", "1d"]
    if tf == "4h":
        return ["1d"]
    return []


# ------------------ Экономический календарь ------------------

def parse_econ_number(val):
    if val is None:
        return None
    s = str(val).strip().replace("%", "").replace(",", "")
    if not s or s.lower() in ("n/a", "-", "—"):
        return None
    mult = 1.0
    if s.endswith("K") or s.endswith("k"):
        mult = 1e3
        s = s[:-1]
    elif s.endswith("M") or s.endswith("m"):
        mult = 1e6
        s = s[:-1]
    elif s.endswith("B") or s.endswith("b"):
        mult = 1e9
        s = s[:-1]
    try:
        return float(s) * mult
    except Exception:
        return None


def fetch_calendar_events():
    cached = cache_get("calendar_all", "calendar")
    if cached is not None:
        return cached
    events = []
    urls = [
        "https://nfs.faireconomy.media/ff_calendar_thisweek.json",
        "https://nfs.faireconomy.media/ff_calendar_nextweek.json",
    ]
    raw_all = []
    for url in urls:
        try:
            r = requests.get(url, timeout=4, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code == 200:
                raw_all.extend(r.json())
        except Exception as e:
            print("[!] calendar fetch error:", e)

    for ev in raw_all:
        impact = str(ev.get("impact", "")).lower()
        if impact not in ("high", "medium"):
            continue
        date_str = ev.get("date", "")
        try:
            dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        except Exception:
            continue
        events.append({
            "title": ev.get("title", "Event"),
            "country": str(ev.get("country", "")).upper(),
            "impact": impact,
            "datetime": dt,
            "forecast": ev.get("forecast", ""),
            "previous": ev.get("previous", ""),
            "actual": ev.get("actual", ""),
        })

    events.sort(key=lambda x: x["datetime"])
    return cache_set("calendar_all", events)


def evaluate_events_for_pair(symbol, hours_ahead=24):
    events = fetch_calendar_events()
    if not events:
        return {"upcoming": [], "surprises": [], "bias_score": 0, "lines": []}

    base, quote = split_pair_currencies(symbol)
    relevant = {base, quote}
    if "USD" in relevant or base in ("XAU", "XAG"):
        relevant.add("USD")

    now = datetime.now(timezone.utc)
    upcoming = []
    surprises = []
    bias_score = 0
    lines = []

    for ev in events:
        diff_min = (ev["datetime"] - now).total_seconds() / 60.0
        country = ev["country"]
        if country not in relevant and country not in ("ALL", "USD"):
            continue

        if 0 <= diff_min <= hours_ahead * 60 and ev["impact"] == "high":
            upcoming.append(ev)

        actual_num = parse_econ_number(ev.get("actual"))
        forecast_num = parse_econ_number(ev.get("forecast"))
        if -180 <= diff_min <= 10 and actual_num is not None and forecast_num is not None:
            title_low = ev["title"].lower()
            inverted = any(k in title_low for k in INVERTED_METRICS)
            diff = actual_num - forecast_num
            better = (diff < 0) if inverted else (diff > 0)
            worse = (diff > 0) if inverted else (diff < 0)

            if better or worse:
                sign = 1 if better else -1
                impact_weight = 2 if ev["impact"] == "high" else 1
                if country == base:
                    bias_score += sign * impact_weight
                elif country == quote:
                    bias_score -= sign * impact_weight
                elif country == "USD" and base in ("XAU", "XAG"):
                    bias_score -= sign * impact_weight

                verdict_word = "лучше прогноза 🟢" if better else "хуже прогноза 🔴"
                when_min = abs(int(diff_min))
                when_txt = f"{when_min} мин назад" if diff_min <= 0 else f"через {when_min} мин"
                lines.append(
                    f"{country} {ev['title']}: факт {ev['actual']} vs прогноз {ev['forecast']} "
                    f"({verdict_word}, {when_txt})"
                )
                surprises.append({
                    "country": country,
                    "title": ev["title"],
                    "actual": ev["actual"],
                    "forecast": ev["forecast"],
                    "better": better,
                })

    upcoming.sort(key=lambda x: x["datetime"])
    upcoming_out = []
    for ev in upcoming[:3]:
        diff_min = int((ev["datetime"] - now).total_seconds() / 60.0)
        when = f"через {diff_min // 60}ч {diff_min % 60}м" if diff_min >= 60 else f"через {diff_min} мин"
        upcoming_out.append({**ev, "when": when})

    return {
        "upcoming": upcoming_out,
        "surprises": surprises,
        "bias_score": bias_score,
        "lines": lines,
    }


# ------------------ Новостной сентимент ------------------

def analyze_news_sentiment(symbol):
    sym = sanitize_symbol(symbol)
    cache_key = f"news_{sym}"
    cached = cache_get(cache_key, "news")
    if cached is not None:
        return cached

    base, quote = split_pair_currencies(sym)
    headlines = []

    if is_crypto(sym):
        query = f"{base} {quote} crypto"
        urls = [
            f"https://news.google.com/rss/search?q={requests.utils.quote(query)}&hl=en-US&gl=US&ceid=US:en"
        ]
    else:
        q = f"{base} {quote} forex"
        if sym in ("XAUUSD", "XAGUSD"):
            q = "gold price" if sym == "XAUUSD" else "silver price"
        urls = [
            f"https://news.google.com/rss/search?q={requests.utils.quote(q)}&hl=en-US&gl=US&ceid=US:en",
            f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={base}{quote}=X&region=US&lang=en-US",
        ]

    for url in urls:
        try:
            r = requests.get(url, timeout=3, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code == 200 and r.text:
                root = ET.fromstring(r.text)
                for item in root.findall(".//item")[:10]:
                    title = item.findtext("title") or ""
                    if title.strip():
                        headlines.append(title.strip())
        except Exception as e:
            print("[!] news fetch error:", e)
        if len(headlines) >= 8:
            break

    seen = set()
    uniq = []
    for h in headlines:
        if h.lower() not in seen:
            seen.add(h.lower())
            uniq.append(h)
    headlines = uniq[:12]

    if not headlines:
        res = {
            "score": 0,
            "hawkish_dovish": "нет свежих заголовков",
            "label": "нет данных",
            "count": 0,
            "samples": [],
        }
        return cache_set(cache_key, res)

    score = 0
    hawk_score = 0
    dov_score = 0
    for h in headlines:
        low = h.lower()
        for w in NEWS_POS_WORDS:
            if re.search(rf"\b{re.escape(w)}\b", low):
                score += 1
        for w in NEWS_NEG_WORDS:
            if re.search(rf"\b{re.escape(w)}\b", low):
                score -= 1
        for w in HAWKISH_WORDS:
            if w in low:
                hawk_score += 1
        for w in DOVISH_WORDS:
            if w in low:
                dov_score += 1

    if score >= 3:
        label = "позитивный 🟢"
    elif score <= -3:
        label = "негативный 🔴"
    elif score > 0:
        label = "слегка позитивный 🟡"
    elif score < 0:
        label = "слегка негативный 🟡"
    else:
        label = "нейтральный ⚪"

    if hawk_score > dov_score:
        hd = f"hawkish (жёсткая риторика ЦБ: {hawk_score} vs {dov_score})"
    elif dov_score > hawk_score:
        hd = f"dovish (мягкая риторика ЦБ: {dov_score} vs {hawk_score})"
    else:
        hd = "нейтральная риторика ЦБ"

    res = {
        "score": score,
        "hawkish_dovish": hd,
        "label": label,
        "count": len(headlines),
        "samples": headlines[:2],
    }
    return cache_set(cache_key, res)


# ------------------ Сила валют (через пакетный запрос) ------------------

def compute_currency_strength(timeframe="1h"):
    cached = cache_get(f"strength_{timeframe}", "strength")
    if cached is not None:
        return cached

    scores = {c: 0.0 for c in CURRENCY_SYMBOLS}
    counts = {c: 0 for c in CURRENCY_SYMBOLS}
    pairs_for_strength = PAIRS[:]  # используем только наши 15 пар

    batch = fetch_multiple_tv(pairs_for_strength, timeframe)
    for p in pairs_for_strength:
        base, quote = split_pair_currencies(p)
        if base not in scores or quote not in scores:
            continue
        item = batch.get(p)
        if not item:
            continue
        analysis, _meta = item
        s = analysis.summary
        buy_c = s.get("BUY", 0)
        sell_c = s.get("SELL", 0)
        neut_c = s.get("NEUTRAL", 0)
        total = max(buy_c + sell_c + neut_c, 1)
        rec = s.get("RECOMMENDATION", "NEUTRAL")
        val = (buy_c - sell_c) / total * 100.0
        if "STRONG" in rec:
            val *= 1.2
        scores[base] += val
        scores[quote] -= val
        counts[base] += 1
        counts[quote] += 1

    result = []
    for c in CURRENCY_SYMBOLS:
        avg = scores[c] / counts[c] if counts[c] else 0.0
        result.append((c, round(avg, 1)))
    result.sort(key=lambda x: x[1], reverse=True)
    return cache_set(f"strength_{timeframe}", result)


# ------------------ Корреляция ------------------

def pearson_corr(xs, ys):
    n = min(len(xs), len(ys))
    if n < 3:
        return 0.0
    xs, ys = xs[:n], ys[:n]
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    denx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    deny = math.sqrt(sum((y - my) ** 2 for y in ys))
    if denx == 0 or deny == 0:
        return 0.0
    return num / (denx * deny)


def estimate_correlation(symbol1, symbol2):
    key = f"corr_{symbol1}_{symbol2}"
    cached = cache_get(key, "corr")
    if cached is not None:
        return cached

    tfs = ["15m", "1h", "4h", "1d"]
    changes1 = []
    changes2 = []
    for tf in tfs:
        batch = fetch_multiple_tv([symbol1, symbol2], tf)
        for sym, arr in ((symbol1, changes1), (symbol2, changes2)):
            item = batch.get(sym)
            if item:
                ch = item[0].indicators.get("change")
                arr.append(float(ch) if ch is not None else 0.0)
            else:
                arr.append(0.0)

    r = round(pearson_corr(changes1, changes2), 2)
    return cache_set(key, r)


# ------------------ OI + Funding (для крипты, если добавишь вручную) ------------------

def fetch_crypto_oi_funding(symbol):
    sym = sanitize_symbol(symbol).upper()
    if not is_crypto(sym):
        return None
    if not sym.endswith("USDT"):
        sym = sym.replace("USD", "USDT")
    key = f"oi_{sym}"
    cached = cache_get(key, "oi")
    if cached is not None:
        return cached

    try:
        url = f"https://api.bybit.com/v5/market/tickers?category=linear&symbol={sym}"
        r = requests.get(url, timeout=3)
        if r.status_code == 200:
            items = r.json().get("result", {}).get("list", [])
            if items:
                it = items[0]
                oi = float(it.get("openInterest", 0) or 0)
                fr = float(it.get("fundingRate", 0) or 0)
                price = float(it.get("lastPrice", 0) or 0)
                oi_usd = oi * price if price else oi
                res = {"symbol": sym, "oi": oi, "oi_usd": oi_usd, "funding": fr, "source": "Bybit"}
                return cache_set(key, res)
    except Exception as e:
        print("[!] Bybit OI error:", e)

    try:
        url = f"https://fapi.binance.com/fapi/v1/openInterest?symbol={sym}"
        r = requests.get(url, timeout=3)
        if r.status_code == 200:
            oi = float(r.json().get("openInterest", 0))
            res = {"symbol": sym, "oi": oi, "oi_usd": None, "funding": None, "source": "Binance"}
            return cache_set(key, res)
    except Exception as e:
        print("[!] Binance OI error:", e)

    return cache_set(key, {"error": True})


# ------------------ COT (CFTC) ------------------

def fetch_cot_data():
    cached = cache_get("cot_all", "cot")
    if cached is not None:
        return cached
    out = {}
    try:
        url = (
            "https://publicreporting.cftc.gov/resource/6dca-aqww.json"
            "?$limit=200&$order=report_date_as_yyyy_mm_dd%20DESC"
        )
        r = requests.get(url, timeout=4, headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code == 200:
            for row in r.json():
                market = str(row.get("market_and_exchange_names", "")).upper()
                for cur, needle in CFTC_MAP.items():
                    if needle in market and cur not in out:
                        long_pos = (
                            row.get("noncomm_positions_long_all")
                            or row.get("m_money_positions_long_all")
                            or 0
                        )
                        short_pos = (
                            row.get("noncomm_positions_short_all")
                            or row.get("m_money_positions_short_all")
                            or 0
                        )
                        try:
                            long_pos = float(long_pos)
                            short_pos = float(short_pos)
                        except Exception:
                            long_pos = short_pos = 0.0
                        out[cur] = {
                            "market": row.get("market_and_exchange_names", ""),
                            "date": row.get("report_date_as_yyyy_mm_dd", ""),
                            "long": long_pos,
                            "short": short_pos,
                            "net": long_pos - short_pos,
                        }
                        break
    except Exception as e:
        print("[!] CFTC COT error:", e)
    return cache_set("cot_all", out)


def get_pair_cot(symbol):
    base, quote = split_pair_currencies(symbol)
    cot = fetch_cot_data()
    if not cot:
        return None
    parts = []
    for cur in (base, quote):
        if cur == "USDT":
            cur = "USD"
        if cur in cot:
            net = cot[cur]["net"]
            label = "нетто-лонг 🟢" if net > 0 else ("нетто-шорт 🔴" if net < 0 else "нейтрально")
            parts.append(f"{cur}: {label} ({int(net):+d})")
    return parts


# ------------------ Журнал и калибровка ------------------

def load_log():
    if not os.path.exists(LOG_FILE):
        return []
    try:
        with open(LOG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def save_log(data):
    try:
        with open(LOG_FILE, "w", encoding="utf-8") as f:
            json.dump(data[-500:], f, ensure_ascii=False, indent=2)
    except Exception as e:
        print("[X] log save error:", e)


def add_signal_to_log(
    pair, tf, verdict, price, tp, sl, raw_confidence, calibrated_confidence
):
    if verdict not in ("BUY", "SELL") or price is None:
        return
    data = load_log()
    data.append({
        "time": time.time(),
        "pair": pair,
        "tf": tf,
        "verdict": verdict,
        "entry": float(price),
        "tp": float(tp) if tp is not None else None,
        "sl": float(sl) if sl is not None else None,
        "raw_confidence": int(raw_confidence),
        "calibrated_confidence": int(calibrated_confidence),
        "checked": False,
        "outcome": None,
        "exit_price": None,
        "checked_at": None,
    })
    save_log(data)


def compute_calibration():
    log = load_log()
    checked = [
        x for x in log
        if x.get("checked") and x.get("outcome") in ("WIN", "LOSS")
    ]
    total = len(checked)
    if total == 0:
        return {
            "total": 0,
            "wins": 0,
            "losses": 0,
            "winrate": None,
            "brier": None,
            "bins": [],
            "global_wr": 0.5,
        }

    wins = sum(1 for x in checked if x["outcome"] == "WIN")
    losses = total - wins
    global_wr = wins / total

    brier_sum = 0.0
    for x in checked:
        p = x.get("raw_confidence", x.get("confidence", 50)) / 100.0
        y = 1.0 if x["outcome"] == "WIN" else 0.0
        brier_sum += (p - y) ** 2
    brier = brier_sum / total

    bins_def = [(20, 44), (45, 59), (60, 74), (75, 95)]
    bins = []
    for lo, hi in bins_def:
        items = [
            x for x in checked
            if lo <= x.get("raw_confidence", x.get("confidence", 50)) <= hi
        ]
        n = len(items)
        if n > 0:
            w = sum(1 for x in items if x["outcome"] == "WIN")
            emp = w / n
            avg_pred = sum(
                x.get("raw_confidence", x.get("confidence", 50)) for x in items
            ) / n / 100.0
            alpha = 3.0
            adj = (w + alpha * global_wr) / (n + alpha)
        else:
            w = 0
            emp = None
            avg_pred = None
            adj = global_wr
        bins.append({
            "lo": lo,
            "hi": hi,
            "n": n,
            "wins": w,
            "emp": emp,
            "avg_pred": avg_pred,
            "adj": adj,
        })

    return {
        "total": total,
        "wins": wins,
        "losses": losses,
        "winrate": round(global_wr * 100, 1),
        "brier": round(brier, 3),
        "bins": bins,
        "global_wr": global_wr,
    }


def apply_calibration(raw_conf, cal):
    total = cal["total"]
    if total < 8:
        adjusted = raw_conf * 0.92 if raw_conf > 65 else raw_conf
        adjusted = int(max(5, min(95, round(adjusted))))
        return adjusted, f"сырая (мало истории: {total}/8)"

    chosen = None
    for b in cal["bins"]:
        if b["lo"] <= raw_conf <= b["hi"]:
            chosen = b
            break

    if chosen and chosen["n"] >= 5:
        target = chosen["adj"] * 100.0
        adjusted = raw_conf * 0.45 + target * 0.55
        note = f"калибр. по корзине {chosen['lo']}-{chosen['hi']}% (n={chosen['n']})"
    else:
        target = cal["global_wr"] * 100.0
        adjusted = raw_conf * 0.65 + target * 0.35
        note = f"калибр. по общей истории (n={total})"

    adjusted = int(max(5, min(92, round(adjusted))))
    return adjusted, note


# ------------------ Режим рынка и техническая оценка ------------------

def detect_market_regime(adx, atr_pct, bb_width_pct, vol_d):
    if adx is None:
        return "неопределённый"
    if bb_width_pct is not None and bb_width_pct < 1.0 and adx < 20:
        return "СЖАТИЕ / SQUEEZE (скоро возможен пробой)"
    if vol_d is not None and vol_d > 2.5:
        return "ВЫСОКАЯ ВОЛАТИЛЬНОСТЬ / РАСШИРЕНИЕ"
    if adx >= 25:
        return "ТРЕНД (направленное движение)"
    if adx < 18:
        return "БОКОВИК / ФЛЭТ (пила)"
    return "УМЕРЕННЫЙ РЫНОК / переходный режим"


def market_mood_phrase(score, verdict):
    if verdict in ("BUY", "SELL") and score >= 70:
        return "🔥 ОГОНЬ! Сочный сетап, глаз радуется!"
    if verdict in ("BUY", "SELL") and score >= 45:
        return "👌 Вроде рабочий вариант, но без фанатизма."
    return "😴 Рынок сейчас вялый (боковик/затишье). Лучше подождать."


def evaluate_pair(
    symbol,
    timeframe=DEFAULT_TF,
    include_mtf=True,
    include_macro=True,
    light_mtf=False,
):
    symbol = sanitize_symbol(symbol)
    if is_otc_symbol(symbol):
        raise ValueError("OTC-пары не анализируются: выбери реальную пару")
    if timeframe not in INTERVAL_MAP:
        raise ValueError(f"Неверный таймфрейм. Доступно: {', '.join(INTERVAL_MAP.keys())}")

    analysis, meta = fetch_tv_analysis(symbol, timeframe)
    summary = analysis.summary
    ind = analysis.indicators

    rec = summary.get("RECOMMENDATION", "NEUTRAL")
    buy_cnt = summary.get("BUY", 0)
    sell_cnt = summary.get("SELL", 0)
    neutral_cnt = summary.get("NEUTRAL", 0)
    total_votes = max(buy_cnt + sell_cnt + neutral_cnt, 1)

    price = ind.get("close")
    open_p = ind.get("open")
    high_p = ind.get("high")
    low_p = ind.get("low")
    volume = ind.get("volume")
    change_pct = ind.get("change")

    rsi = ind.get("RSI")
    adx = ind.get("ADX")
    atr = ind.get("ATR")
    stoch_rsi_k = ind.get("Stoch.RSI.K")
    stoch_k = ind.get("Stoch.K")
    stoch_d = ind.get("Stoch.D")
    cci20 = ind.get("CCI20")
    will_r = ind.get("W.R")
    mom = ind.get("Mom")
    mfi = ind.get("Money Flow") or ind.get("MFI")

    ema20 = ind.get("EMA20")
    ema50 = ind.get("EMA50")
    ema100 = ind.get("EMA100")
    ema200 = ind.get("EMA200")
    sma100 = ind.get("SMA100")
    sma200 = ind.get("SMA200")
    vwma = ind.get("VWMA")
    ichimoku = ind.get("Ichimoku.BLine")

    bb_upper = ind.get("BB.upper")
    bb_lower = ind.get("BB.lower")
    bb_basis = ind.get("BB.basis")
    vol_d = ind.get("Volatility.D")

    atr_pct = (atr / price * 100.0) if (atr is not None and price) else None
    bb_width_pct = (
        (bb_upper - bb_lower) / price * 100.0
        if (bb_upper is not None and bb_lower is not None and price)
        else None
    )

    regime = detect_market_regime(adx, atr_pct, bb_width_pct, vol_d)

    # Старшие ТФ
    mtf_parts = []
    mtf_score = 0
    mtf_conflict = False
    if include_mtf:
        higher = get_higher_tfs(timeframe)
        if light_mtf:
            higher = higher[:1]
        for htf in higher:
            if htf not in INTERVAL_MAP:
                continue
            try:
                h_analysis, _h_meta = fetch_tv_analysis(symbol, htf)
                h_rec = h_analysis.summary.get("RECOMMENDATION", "NEUTRAL")
                mtf_parts.append(f"{htf.upper()} {h_rec}")
                if "BUY" in rec and "BUY" in h_rec:
                    mtf_score += 12
                elif "SELL" in rec and "SELL" in h_rec:
                    mtf_score += 12
                elif ("BUY" in rec and "SELL" in h_rec) or ("SELL" in rec and "BUY" in h_rec):
                    mtf_score -= 25
                    mtf_conflict = True
            except Exception:
                mtf_parts.append(f"{htf.upper()} н/д")

    consensus = (buy_cnt - sell_cnt) / total_votes * 100.0
    raw_confidence = abs(consensus) * 0.72 + (15 if "STRONG" in rec else 5) + mtf_score

    warnings = []
    confirmations = []

    if adx is not None:
        if adx < 18:
            raw_confidence -= 15
            warnings.append(f"ADX {round(adx, 1)} — слабый тренд / флэт")
        elif adx >= 25 and ("BUY" in rec or "SELL" in rec):
            raw_confidence += 8
            confirmations.append("ADX подтверждает тренд")

    if rsi is not None:
        if "BUY" in rec and rsi > 70:
            raw_confidence -= 10
            warnings.append(f"RSI {round(rsi, 1)} — перекупленность")
        elif "BUY" in rec and 45 <= rsi <= 68:
            raw_confidence += 4
        if "SELL" in rec and rsi < 30:
            raw_confidence -= 10
            warnings.append(f"RSI {round(rsi, 1)} — перепроданность")
        elif "SELL" in rec and 32 <= rsi <= 55:
            raw_confidence += 4

    if stoch_rsi_k is not None:
        if "BUY" in rec and stoch_rsi_k > 85:
            raw_confidence -= 7
            warnings.append(f"Stoch RSI {round(stoch_rsi_k, 1)} — перегрев")
        elif "SELL" in rec and stoch_rsi_k < 15:
            raw_confidence -= 7
            warnings.append(f"Stoch RSI {round(stoch_rsi_k, 1)} — перепроданность")
    if stoch_k is not None and stoch_d is not None:
        if "BUY" in rec and stoch_k > stoch_d and stoch_k < 80:
            raw_confidence += 3
        if "SELL" in rec and stoch_k < stoch_d and stoch_k > 20:
            raw_confidence += 3

    if cci20 is not None:
        if "BUY" in rec and cci20 > 100:
            raw_confidence += 4
        elif "BUY" in rec and cci20 < -100:
            raw_confidence -= 8
            warnings.append(f"CCI20 {round(cci20, 1)} против BUY")
        if "SELL" in rec and cci20 < -100:
            raw_confidence += 4
        elif "SELL" in rec and cci20 > 100:
            raw_confidence -= 8
            warnings.append(f"CCI20 {round(cci20, 1)} против SELL")

    if will_r is not None:
        if "BUY" in rec and will_r < -85:
            raw_confidence -= 5
        if "SELL" in rec and will_r > -15:
            raw_confidence -= 5

    if mom is not None:
        if "BUY" in rec and mom > 0:
            raw_confidence += 3
        elif "BUY" in rec and mom < 0:
            raw_confidence -= 4
        if "SELL" in rec and mom < 0:
            raw_confidence += 3
        elif "SELL" in rec and mom > 0:
            raw_confidence -= 4

    if mfi is not None:
        if "BUY" in rec and mfi > 80:
            raw_confidence -= 5
            warnings.append(f"MFI {round(mfi, 1)} — перекупленность")
        if "SELL" in rec and mfi < 20:
            raw_confidence -= 5
            warnings.append(f"MFI {round(mfi, 1)} — перепроданность")

    long_ma_checks = []
    if price is not None:
        if ema200 is not None:
            long_ma_checks.append(("EMA200", price > ema200))
        if sma200 is not None:
            long_ma_checks.append(("SMA200", price > sma200))
        if vwma is not None:
            long_ma_checks.append(("VWMA", price > vwma))
        if ichimoku is not None:
            long_ma_checks.append(("Ichimoku", price > ichimoku))
        if long_ma_checks:
            above = sum(1 for _, flag in long_ma_checks if flag)
            total_ma = len(long_ma_checks)
            if "BUY" in rec and above >= total_ma - 1:
                raw_confidence += 5
                confirmations.append("Цена выше долгосрочных средних")
            elif "SELL" in rec and above <= 1:
                raw_confidence += 5
                confirmations.append("Цена ниже долгосрочных средних")
            elif "BUY" in rec and above <= 1:
                raw_confidence -= 8
                warnings.append("Цена ниже долгосрочных средних (контртренд)")
            elif "SELL" in rec and above >= total_ma - 1:
                raw_confidence -= 8
                warnings.append("Цена выше долгосрочных средних (контртренд)")

    raw_confidence = int(max(5, min(95, round(raw_confidence))))

    cal = compute_calibration()
    calibrated_confidence, calibration_note = apply_calibration(raw_confidence, cal)

    if "BUY" in rec and calibrated_confidence >= 25:
        verdict = "BUY"
        conf_label = (
            "Сильный" if calibrated_confidence >= 65
            else ("Умеренный" if calibrated_confidence >= 45 else "Спекулятивный")
        )
        direction_text = f"🚀 Ожидается движение ВВЕРХ (BUY, {conf_label.lower()})"
    elif "SELL" in rec and calibrated_confidence >= 25:
        verdict = "SELL"
        conf_label = (
            "Сильный" if calibrated_confidence >= 65
            else ("Умеренный" if calibrated_confidence >= 45 else "Спекулятивный")
        )
        direction_text = f"📉 Ожидается движение ВНИЗ (SELL, {conf_label.lower()})"
    else:
        verdict = "NEUTRAL"
        calibrated_confidence = min(calibrated_confidence, 35)
        direction_text = "😴 Неопределённость / боковик (Ждать)"

    pivots = {}
    for prefix, label_prefix in (
        ("Pivot.M.Classic", "C"),
        ("Pivot.M.Fibonacci", "F"),
        ("Pivot.M.Camarilla", "Cam"),
        ("Pivot.M.Woodie", "W"),
    ):
        for suffix, name in (
            ("Middle", "P"),
            ("R1", "R1"),
            ("R2", "R2"),
            ("S1", "S1"),
            ("S2", "S2"),
        ):
            key = f"{prefix}.{suffix}"
            val = ind.get(key)
            if val is not None:
                pivots[f"{label_prefix}.{name}"] = val

    resistance = support = None
    resistance_src = support_src = None
    if price is not None:
        res_candidates = [(k, v) for k, v in pivots.items() if v > price]
        sup_candidates = [(k, v) for k, v in pivots.items() if v < price]
        if res_candidates:
            resistance_src, resistance = min(res_candidates, key=lambda x: x[1])
        if sup_candidates:
            support_src, support = max(sup_candidates, key=lambda x: x[1])

    poc_proxy = vwma if vwma is not None else (bb_basis if bb_basis is not None else ema20)
    va_low = bb_lower
    va_high = bb_upper

    tp = sl = None
    if price is not None and atr is not None and verdict in ("BUY", "SELL"):
        if verdict == "BUY":
            tp = price + 1.5 * atr
            sl = price - 1.0 * atr
        else:
            tp = price - 1.5 * atr
            sl = price + 1.0 * atr

    score = calibrated_confidence
    if verdict == "NEUTRAL":
        score -= 30
    if mtf_conflict:
        score -= 20
    if adx is not None and adx < 18:
        score -= 15
    if adx is not None and adx >= 25:
        score += 10
    if regime.startswith("СЖАТИЕ") or regime.startswith("ВЫСОКАЯ"):
        score -= 5
    if verdict == "BUY" and resistance is not None and tp is not None:
        if resistance < price + 0.7 * (tp - price):
            score -= 12
            warnings.append("Ближайшее сопротивление близко к цели")
    if verdict == "SELL" and support is not None and tp is not None:
        if support > price - 0.7 * (price - tp):
            score -= 12
            warnings.append("Ближайшая поддержка близко к цели")

    macro_lines = []
    news_info = None
    events_info = None
    corr_info = None
    oi_funding = None
    cot_parts = None
    strength_info = None

    if include_macro:
        try:
            events_info = evaluate_events_for_pair(symbol, hours_ahead=24)
        except Exception as e:
            print("[!] events eval error:", e)
            events_info = None

        try:
            news_info = analyze_news_sentiment(symbol)
        except Exception as e:
            print("[!] news error:", e)

        try:
            ref = "EURUSD" if symbol != "EURUSD" else "GBPUSD"
            corr_info = (ref, estimate_correlation(symbol, ref))
        except Exception as e:
            print("[!] corr error:", e)

        try:
            oi_funding = fetch_crypto_oi_funding(symbol)
        except Exception as e:
            print("[!] oi error:", e)

        try:
            cot_parts = get_pair_cot(symbol)
        except Exception as e:
            print("[!] cot error:", e)

        if events_info and events_info.get("bias_score"):
            bias = events_info["bias_score"]
            if verdict == "BUY" and bias > 0:
                score += min(8, bias * 3)
                confirmations.append("Свежие макро-данные в пользу роста пары")
            elif verdict == "SELL" and bias < 0:
                score += min(8, abs(bias) * 3)
                confirmations.append("Свежие макро-данные в пользу снижения пары")
            elif verdict == "BUY" and bias < 0:
                score -= min(8, abs(bias) * 3)
                warnings.append("Свежие макро-данные против BUY")
            elif verdict == "SELL" and bias > 0:
                score -= min(8, bias * 3)
                warnings.append("Свежие макро-данные против SELL")

        if events_info and events_info.get("upcoming"):
            next_ev = events_info["upcoming"][0]
            warnings.append(
                f"Скоро важное событие: {next_ev['country']} {next_ev['title']} ({next_ev['when']})"
            )

        if news_info and news_info.get("count", 0) > 0:
            n_score = news_info.get("score", 0)
            if verdict == "BUY" and n_score >= 3:
                confirmations.append("Новостной фон позитивный")
            elif verdict == "SELL" and n_score <= -3:
                confirmations.append("Новостной фон негативный")
            elif verdict == "BUY" and n_score <= -3:
                warnings.append("Новостной фон негативный против BUY")
            elif verdict == "SELL" and n_score >= 3:
                warnings.append("Новостной фон позитивный против SELL")

        try:
            base, quote = split_pair_currencies(symbol)
            if base in CURRENCY_SYMBOLS and quote in CURRENCY_SYMBOLS:
                st = compute_currency_strength(timeframe)
                st_map = {c: v for c, v in st}
                b_str = st_map.get(base, 0)
                q_str = st_map.get(quote, 0)
                strength_info = f"{base} {b_str:+} vs {quote} {q_str:+}"
                diff_str = b_str - q_str
                if verdict == "BUY" and diff_str > 15:
                    confirmations.append("Сила валют на стороне BUY")
                    score += 5
                elif verdict == "SELL" and diff_str < -15:
                    confirmations.append("Сила валют на стороне SELL")
                    score += 5
                elif verdict == "BUY" and diff_str < -15:
                    warnings.append("Сила валют против BUY")
                    score -= 5
                elif verdict == "SELL" and diff_str > 15:
                    warnings.append("Сила валют против SELL")
                    score -= 5
        except Exception as e:
            print("[!] strength integration error:", e)

        if events_info and events_info.get("lines"):
            macro_lines.append("📰 Свежие данные: " + "; ".join(events_info["lines"][:2]))
        if events_info and events_info.get("upcoming"):
            ev_strs = [
                f"{ev['country']} {ev['title']} ({ev['when']})"
                for ev in events_info["upcoming"][:2]
            ]
            macro_lines.append("📅 Скоро: " + "; ".join(ev_strs))
        if news_info and news_info.get("count", 0) > 0:
            macro_lines.append(
                f"🗞 Новости: {news_info['label']} | Риторика ЦБ: {news_info['hawkish_dovish']} (заголовков: {news_info['count']})"
            )
        if corr_info:
            ref, r = corr_info
            note = "высокая" if abs(r) >= 0.7 else ("средняя" if abs(r) >= 0.4 else "слабая")
            sign = "прямая" if r >= 0 else "обратная"
            macro_lines.append(f"🔗 Корреляция с {format_pair(ref)}: {r} ({sign}, {note})")
        if oi_funding and not oi_funding.get("error"):
            oi_txt = (
                f"OI ~{int(oi_funding['oi_usd']):,}$"
                if oi_funding.get("oi_usd")
                else f"OI {int(oi_funding['oi'])}"
            )
            fr = oi_funding.get("funding")
            fr_txt = f", funding {round(fr * 100, 3)}%" if fr is not None else ""
            macro_lines.append(f"🏦 {oi_funding['source']}: {oi_txt}{fr_txt}")
        if cot_parts:
            macro_lines.append("🏛 COT: " + "; ".join(cot_parts))

    if is_weekend_utc() and not is_crypto(symbol):
        warnings.append("Выходные: форекс закрыт, котировки могут быть неактуальны")

    microstructure = []
    if price and atr:
        spread_proxy_pct = (atr / price) * 100.0 * 0.08
        microstructure.append(f"прокси-спред ~{round(spread_proxy_pct, 3)}%")
    if vol_d is not None:
        microstructure.append(f"Volatility.D {round(vol_d, 2)}")

    score = int(max(0, min(100, round(score))))

    return {
        "symbol": symbol,
        "tf": timeframe,
        "meta": meta,
        "rec": rec,
        "verdict": verdict,
        "raw_confidence": raw_confidence,
        "confidence": calibrated_confidence,
        "calibration_note": calibration_note,
        "score": score,
        "direction_text": direction_text,
        "price": price,
        "open": open_p,
        "high": high_p,
        "low": low_p,
        "volume": volume,
        "change_pct": change_pct,
        "rsi": rsi,
        "adx": adx,
        "atr": atr,
        "atr_pct": atr_pct,
        "stoch_rsi_k": stoch_rsi_k,
        "stoch_k": stoch_k,
        "stoch_d": stoch_d,
        "cci20": cci20,
        "will_r": will_r,
        "mom": mom,
        "mfi": mfi,
        "bb_width_pct": bb_width_pct,
        "vol_d": vol_d,
        "ema20": ema20,
        "ema50": ema50,
        "ema100": ema100,
        "ema200": ema200,
        "sma100": sma100,
        "sma200": sma200,
        "vwma": vwma,
        "ichimoku": ichimoku,
        "poc_proxy": poc_proxy,
        "va_low": va_low,
        "va_high": va_high,
        "buy_cnt": buy_cnt,
        "sell_cnt": sell_cnt,
        "neutral_cnt": neutral_cnt,
        "mtf_parts": mtf_parts,
        "resistance": resistance,
        "resistance_src": resistance_src,
        "support": support,
        "support_src": support_src,
        "pivots": pivots,
        "tp": tp,
        "sl": sl,
        "regime": regime,
        "microstructure": microstructure,
        "macro_lines": macro_lines,
        "confirmations": confirmations,
        "warnings": warnings,
        "strength_info": strength_info,
    }


def format_analysis(res):
    pair_str = format_pair(res["symbol"])
    tf = res["tf"]
    meta = res["meta"]
    source_txt = f"{meta.get('exchange', '?')} ({meta.get('screener', '?')})"

    lines = [
        f"🎯 {pair_str} | {tf} | ✅ Реальный рынок: {source_txt}",
        "━━━━━━━━━━━━━━━━━━━━",
        f"🧭 ГЛАВНЫЙ ВЫВОД: {res['verdict']}",
        f"🔥 Уверенность: {res['confidence']}% (калиброванная; сырая {res['raw_confidence']}%)",
        f"   ↳ {res['direction_text']}",
    ]
    if res["price"] is not None:
        lines.append(f"💰 Цена сейчас: {round(res['price'], 5)}")
    if res["tp"] is not None and res["sl"] is not None:
        lines.append(f"🎯 Цель (TP): ~{round(res['tp'], 5)}")
        lines.append(f"🛑 Стоп (SL): ~{round(res['sl'], 5)}")
    lines.append(f"🕒 Горизонт: {HORIZON_MAP.get(tf, '1–4 часа')}")
    if res["resistance"] is not None or res["support"] is not None:
        res_str = (
            f"{round(res['resistance'], 5)} ({res['resistance_src']})"
            if res["resistance"] is not None else "н/д"
        )
        sup_str = (
            f"{round(res['support'], 5)} ({res['support_src']})"
            if res["support"] is not None else "н/д"
        )
        lines.append(f"🚧 Ближ. сопротивление: {res_str} | поддержка: {sup_str}")

    lines.append("\n📌 КОНТЕКСТ РЫНКА:")
    lines.append(f"• Режим: {res['regime']}")
    lines.append(
        f"• Старшие ТФ: {', '.join(res['mtf_parts']) if res['mtf_parts'] else 'н/д'}"
    )
    if res["strength_info"]:
        lines.append(f"• Сила валют: {res['strength_info']}")
    lines.append(f"• Сессия (UTC): {get_session_note()}")
    if res["calibration_note"]:
        lines.append(f"• Калибровка: {res['calibration_note']}")

    if res["confirmations"]:
        lines.append("\n✅ ПОДТВЕРЖДЕНИЯ:")
        for c in res["confirmations"][:5]:
            lines.append(f"• {c}")

    if res["warnings"]:
        lines.append("\n⚠️ РИСКИ / ВНИМАНИЕ:")
        for w in res["warnings"][:6]:
            lines.append(f"• {w}")

    if res["macro_lines"]:
        lines.append("\n🌍 МАКРО И НОВОСТИ:")
        for ml in res["macro_lines"]:
            lines.append(ml)

    lines.append("\n🔍 ВТОРОСТЕПЕННЫЕ ДЕТАЛИ:")
    lines.append(
        f"• Голоса индикаторов {tf}: Buy {res['buy_cnt']} | Sell {res['sell_cnt']} | Neutral {res['neutral_cnt']}"
    )

    osc1 = []
    if res["adx"] is not None:
        osc1.append(f"ADX {round(res['adx'], 1)}")
    if res["rsi"] is not None:
        osc1.append(f"RSI {round(res['rsi'], 1)}")
    if res["stoch_rsi_k"] is not None:
        osc1.append(f"StochRSI {round(res['stoch_rsi_k'], 1)}")
    if osc1:
        lines.append("• " + " | ".join(osc1))

    osc2 = []
    if res["stoch_k"] is not None and res["stoch_d"] is not None:
        osc2.append(f"Stoch {round(res['stoch_k'], 1)}/{round(res['stoch_d'], 1)}")
    if res["cci20"] is not None:
        osc2.append(f"CCI20 {round(res['cci20'], 1)}")
    if res["will_r"] is not None:
        osc2.append(f"%R {round(res['will_r'], 1)}")
    if res["mom"] is not None:
        osc2.append(f"Mom {round(res['mom'], 3)}")
    if res["mfi"] is not None:
        osc2.append(f"MFI {round(res['mfi'], 1)}")
    if osc2:
        lines.append("• " + " | ".join(osc2))

    vol_line = []
    if res["atr"] is not None:
        atr_txt = f"ATR {round(res['atr'], 5)}"
        if res["atr_pct"] is not None:
            atr_txt += f" ({round(res['atr_pct'], 2)}%)"
        vol_line.append(atr_txt)
    if res["bb_width_pct"] is not None:
        vol_line.append(f"BB ширина {round(res['bb_width_pct'], 2)}%")
    if res["vol_d"] is not None:
        vol_line.append(f"Vol.D {round(res['vol_d'], 2)}")
    if vol_line:
        lines.append("• Волатильность: " + " | ".join(vol_line))

    ma_parts = []
    for label, key in (
        ("EMA20", "ema20"), ("EMA50", "ema50"), ("EMA100", "ema100"), ("EMA200", "ema200"),
        ("SMA100", "sma100"), ("SMA200", "sma200"), ("VWMA", "vwma"), ("Ichimoku", "ichimoku"),
    ):
        val = res.get(key)
        if val is not None:
            ma_parts.append(f"{label} {round(val, 5)}")
    if ma_parts:
        lines.append("• Средние: " + " | ".join(ma_parts[:4]))
        if len(ma_parts) > 4:
            lines.append("• Средние (продолж.): " + " | ".join(ma_parts[4:]))

    vp_parts = []
    if res["poc_proxy"] is not None:
        vp_parts.append(f"POC-прокси {round(res['poc_proxy'], 5)}")
    if res["va_low"] is not None and res["va_high"] is not None:
        vp_parts.append(f"VA {round(res['va_low'], 5)}–{round(res['va_high'], 5)}")
    if vp_parts:
        lines.append("• Объёмный профиль (прокси): " + " | ".join(vp_parts))

    if res["microstructure"]:
        lines.append("• Микроструктура: " + "; ".join(res["microstructure"]))

    ohlcv = []
    if res["open"] is not None and res["high"] is not None and res["low"] is not None:
        ohlcv.append(
            f"O/H/L {round(res['open'], 5)}/{round(res['high'], 5)}/{round(res['low'], 5)}"
        )
    if res["change_pct"] is not None:
        ohlcv.append(f"Δ {round(res['change_pct'], 3)}%")
    if res["volume"] is not None:
        ohlcv.append(f"Vol {res['volume']}")
    if ohlcv:
        lines.append("• OHLCV: " + " | ".join(ohlcv))

    lines.append("\n🐱 Это технический анализ, а не финансовая рекомендация.")
    return "\n".join(lines)


def analyze_pair(symbol, timeframe=DEFAULT_TF):
    try:
        res = evaluate_pair(symbol, timeframe, include_mtf=True, include_macro=True)
    except Exception as e:
        return f"🙈 Не удалось получить анализ по {format_pair(sanitize_symbol(symbol))}: {e}"
    add_signal_to_log(
        res["symbol"],
        res["tf"],
        res["verdict"],
        res["price"],
        res["tp"],
        res["sl"],
        res["raw_confidence"],
        res["confidence"],
    )
    return format_analysis(res)


# ------------------ Фоновая проверка исходов ------------------

def journal_worker():
    while True:
        try:
            time.sleep(300)
            data = load_log()
            changed = False
            now = time.time()
            for item in data:
                if item.get("checked"):
                    continue
                delay_sec = CHECK_DELAY_MIN.get(item["tf"], 60) * 60
                if now - item["time"] < delay_sec:
                    continue
                try:
                    analysis, _meta = fetch_tv_analysis(item["pair"], item["tf"])
                    cur = analysis.indicators.get("close")
                    if cur is None:
                        continue
                    entry = item["entry"]
                    verdict = item["verdict"]
                    tp, sl = item.get("tp"), item.get("sl")
                    item["exit_price"] = cur
                    item["checked"] = True
                    item["checked_at"] = now
                    changed = True
                    if verdict == "BUY":
                        if tp and cur >= tp:
                            item["outcome"] = "WIN"
                        elif sl and cur <= sl:
                            item["outcome"] = "LOSS"
                        else:
                            item["outcome"] = "WIN" if cur > entry else "LOSS"
                    else:
                        if tp and cur <= tp:
                            item["outcome"] = "WIN"
                        elif sl and cur >= sl:
                            item["outcome"] = "LOSS"
                        else:
                            item["outcome"] = "WIN" if cur < entry else "LOSS"
                except Exception as e:
                    print("[X] journal check error:", e)
            if changed:
                save_log(data)
        except Exception as e:
            print("[X] journal loop error:", e)


# ------------------ Клавиатура ------------------

def main_keyboard():
    rows = []
    pair_buttons = [
        InlineKeyboardButton(format_pair(p), callback_data=f"pair|{p}")
        for p in PAIRS
    ]
    for i in range(0, len(pair_buttons), 3):
        rows.append(pair_buttons[i:i + 3])
    tf_row = [InlineKeyboardButton(tf, callback_data=f"tf|{tf}") for tf in TF_BUTTONS]
    rows.append(tf_row)
    rows.append([
        InlineKeyboardButton("🏆 Лучшая пара", callback_data="scan"),
        InlineKeyboardButton("📈 Статистика", callback_data="stats"),
    ])
    rows.append([
        InlineKeyboardButton("📰 Календарь", callback_data="calendar"),
        InlineKeyboardButton("💪 Сила валют", callback_data="strength"),
    ])
    rows.append([
        InlineKeyboardButton("🏦 OI/COT", callback_data="macro"),
    ])
    return InlineKeyboardMarkup(rows)


# ------------------ Команды ------------------

def news_command(update, context):
    events = fetch_calendar_events()
    if not events:
        update.effective_message.reply_text(
            "📰 Не удалось загрузить экономический календарь сейчас.",
            reply_markup=main_keyboard(),
        )
        return
    now = datetime.now(timezone.utc)
    lines = ["📰 Важные события (High / Medium impact):"]
    count = 0
    for ev in events:
        diff_min = int((ev["datetime"] - now).total_seconds() / 60)
        if diff_min < -180:
            continue
        if diff_min >= 0:
            when = f"через {diff_min // 60}ч {diff_min % 60}м" if diff_min >= 60 else f"через {diff_min} мин"
        else:
            when = f"{abs(diff_min)} мин назад"
        fc = ev.get("forecast", "")
        ac = ev.get("actual", "")
        pv = ev.get("previous", "")
        extra_parts = []
        if ac:
            extra_parts.append(f"факт {ac}")
        if fc:
            extra_parts.append(f"прогноз {fc}")
        if pv:
            extra_parts.append(f"пред. {pv}")
        extra = f" ({', '.join(extra_parts)})" if extra_parts else ""
        lines.append(f"• {ev['country']} [{ev['impact']}] — {ev['title']} [{when}]{extra}")
        count += 1
        if count >= 12:
            break
    update.effective_message.reply_text("\n".join(lines), reply_markup=main_keyboard())


def strength_command(update, context):
    tf = context.chat_data.get("tf", "1h")
    update.effective_message.reply_text(f"💪 Считаю индекс силы валют на {tf}...")
    res = compute_currency_strength(tf)
    if not res:
        update.effective_message.reply_text("🙈 Не удалось посчитать силу валют.")
        return
    lines = [f"💪 Сила валют ({tf}):"]
    for cur, val in res:
        bar = "🟢" if val > 10 else ("🔴" if val < -10 else "⚪")
        lines.append(f"{bar} {cur}: {val:+} баллов")
    strongest = res[0]
    weakest = res[-1]
    lines.append(
        f"\n🔥 Сильнейшая: {strongest[0]} ({strongest[1]:+}) | Слабейшая: {weakest[0]} ({weakest[1]:+})"
    )
    lines.append("💡 Идея: искать BUY по паре сильная/слабая и SELL — слабая/сильная.")
    update.effective_message.reply_text("\n".join(lines), reply_markup=main_keyboard())


def macro_command(update, context):
    cot = fetch_cot_data()
    oi_lines = []
    for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
        info = fetch_crypto_oi_funding(sym)
        if info and not info.get("error"):
            oi_txt = (
                f"OI ~{int(info['oi_usd']):,}$"
                if info.get("oi_usd")
                else f"OI {int(info['oi'])}"
            )
            fr = info.get("funding")
            fr_txt = f", funding {round(fr * 100, 3)}%" if fr is not None else ""
            oi_lines.append(f"• {format_pair(sym)}: {oi_txt}{fr_txt} ({info['source']})")

    lines = ["🏦 Позиционирование рынка:"]
    if oi_lines:
        lines.append("\n📊 Крипта (Open Interest / Funding):")
        lines.extend(oi_lines)
    else:
        lines.append("\n📊 Крипта: OI/funding сейчас недоступны.")

    if cot:
        lines.append("\n🏛 COT (CFTC, нетто некоммерческих позиций):")
        for cur in ("USD", "EUR", "GBP", "JPY", "AUD", "CAD", "CHF", "NZD"):
            if cur in cot:
                net = cot[cur]["net"]
                label = "лонг 🟢" if net > 0 else ("шорт 🔴" if net < 0 else "нейтр ⚪")
                lines.append(f"• {cur}: {label} ({int(net):+d})")
    else:
        lines.append("\n🏛 COT (CFTC): данные временно недоступны.")
    update.effective_message.reply_text("\n".join(lines), reply_markup=main_keyboard())


def start_command(update, context):
    context.chat_data["tf"] = DEFAULT_TF
    text = (
        "Привет-привет! 👋 Я твой карманный теханалитик 🐾\n\n"
        "Работаю только с реальными рынками (без OTC) и только с 15 валютными парами:\n"
        "EUR/USD, GBP/USD, USD/JPY, AUD/USD, USD/CAD, USD/CHF, EUR/GBP, EUR/JPY, GBP/JPY, "
        "AUD/JPY, EUR/CHF, EUR/AUD, EUR/CAD, GBP/AUD, GBP/CAD.\n\n"
        "Что умею:\n"
        "• /menu — кнопки с парами\n"
        "• /signal EUR/USD 15m — разбор пары с калиброванной уверенностью\n"
        "• /scan — выбрать лучшую пару среди всех 15\n"
        "• /stats — статистика, винрейт, Brier Score и калибровка\n"
        "• /news — экономический календарь (факт vs прогноз)\n"
        "• /strength — сила валют\n"
        "• /macro — COT и OI\n\n"
        "Таймфреймы: 1m, 5m, 15m, 30m, 1h, 2h, 4h, 1d\n"
        "Выбирай пару и погнали! 🚀"
    )
    update.effective_message.reply_text(text, reply_markup=main_keyboard())


def menu_command(update, context):
    update.effective_message.reply_text(
        "Так-так, что смотрим? 🔮\n"
        "Выбери таймфрейм, потом пару — или жми «🏆 Лучшая пара»:",
        reply_markup=main_keyboard(),
    )


def signal_command(update, context):
    if not context.args:
        update.effective_message.reply_text(
            "Напиши пару, например: /signal EUR/USD 15m\n"
            "Можно и слитно: /signal EURUSD 15m",
            reply_markup=main_keyboard(),
        )
        return
    symbol = sanitize_symbol(context.args[0])
    if is_otc_symbol(symbol):
        update.effective_message.reply_text(
            "🚫 OTC-пары отключены. Используй реальные: EUR/USD, GBP/USD и т.д."
        )
        return
    if symbol not in PAIRS:
        update.effective_message.reply_text(
            f"⚠️ {format_pair(symbol)} не входит в список 15 отслеживаемых пар. "
            "Выбери из меню ниже.",
            reply_markup=main_keyboard(),
        )
        return
    tf = context.args[1].lower() if len(context.args) > 1 else context.chat_data.get("tf", DEFAULT_TF)
    update.effective_message.reply_text(f"🔮 Шаманю по {format_pair(symbol)} ({tf}) на реальных данных...")
    msg = analyze_pair(symbol, tf)
    update.effective_message.reply_text(msg)


def scan_command(update, context):
    tf = context.chat_data.get("tf", DEFAULT_TF)
    update.effective_message.reply_text(
        f"🎲 Кидаю кубик удачи и сканирую {len(WATCHLIST)} пар на {tf} (1 пакетный запрос)..."
    )
    send_fun_animation(context, update.effective_chat.id)

    # 1 пакетный запрос вместо 15 отдельных
    batch = fetch_multiple_tv(WATCHLIST, tf)

    prelim = []
    for p in WATCHLIST:
        item = batch.get(p)
        if not item:
            continue
        analysis, _meta = item
        try:
            s = analysis.summary
            buy_c, sell_c = s.get("BUY", 0), s.get("SELL", 0)
            neut_c = s.get("NEUTRAL", 0)
            rec = s.get("RECOMMENDATION", "NEUTRAL")
            total = max(buy_c + sell_c + neut_c, 1)
            conf = int(abs((buy_c - sell_c) / total * 100))
            if "STRONG" in rec:
                conf += 10
            prelim.append((p, conf, rec))
        except Exception:
            continue

    if not prelim:
        update.effective_message.reply_text(
            "🙈 Не удалось получить котировки (возможно, временное ограничение TradingView 429). "
            "Попробуй через минуту."
        )
        return

    prelim.sort(key=lambda x: x[1], reverse=True)
    candidates = [x[0] for x in prelim[:3]]  # только ТОП-3 для глубокого разбора

    results = []
    for p in candidates:
        try:
            # лёгкий MTF (1 старший ТФ) и без макро, чтобы не спамить запросами
            res = evaluate_pair(p, tf, include_mtf=True, include_macro=False, light_mtf=True)
            results.append(res)
        except Exception:
            continue

    if not results:
        update.effective_message.reply_text("🙈 Не удалось завершить глубокий анализ. Попробуйте позже.")
        return

    results.sort(key=lambda r: r["score"], reverse=True)
    best = results[0]

    # Макро-блок считаем только для лучшей пары
    try:
        best_full = evaluate_pair(
            best["symbol"], tf, include_mtf=False, include_macro=True, light_mtf=False
        )
        if not best_full["mtf_parts"]:
            best_full["mtf_parts"] = best["mtf_parts"]
        best = best_full
    except Exception as e:
        print("[!] best macro enrich error:", e)

    if best["verdict"] in ("BUY", "SELL") and best["score"] >= 45:
        add_signal_to_log(
            best["symbol"],
            best["tf"],
            best["verdict"],
            best["price"],
            best["tp"],
            best["sl"],
            best["raw_confidence"],
            best["confidence"],
        )

    lines = [
        "🏆 ЛУЧШАЯ ПАРА СЕЙЧАС:",
        market_mood_phrase(best["score"], best["verdict"]),
        "",
        format_analysis(best),
        f"\n⭐ Оценка качества сетапа: {best['score']}/100",
    ]
    if len(results) > 1:
        lines.append("\n📋 Ближайшие альтернативы:")
        for r in results[1:4]:
            lines.append(
                f"• {format_pair(r['symbol'])} ({r['verdict']}, увер. {r['confidence']}%, качество {r['score']}/100)"
            )
    lines.append("\n💡 Для подробностей жми /menu и выбери пару.")
    update.effective_message.reply_text("\n".join(lines))


def stats_command(update, context):
    log = load_log()
    cal = compute_calibration()
    checked_count = cal["total"]
    unchecked = [x for x in log if not x.get("checked")]

    lines = ["📈 Статистика и калибровка сигналов:"]
    if checked_count == 0:
        lines.append("Пока нет завершённых сигналов для оценки точности.")
        lines.append(
            f"В журнале ожидают проверки: {len(unchecked)} сигнал(ов). "
            "Исход проверяется автоматически по истечении горизонта / TP / SL."
        )
        update.effective_message.reply_text("\n".join(lines))
        return

    lines.append(
        f"• Проверено: {checked_count} | WIN: {cal['wins']} | LOSS: {cal['losses']} | Винрейт: {cal['winrate']}%"
    )
    brier = cal["brier"]
    if brier < 0.20:
        b_interp = "отлично (прогнозы лучше случайных и хорошо откалиброваны)"
    elif brier <= 0.25:
        b_interp = "нормально (около базового уровня 50/50 с уклоном)"
    else:
        b_interp = "много шума / уверенность завышается (Brier > 0.25)"
    lines.append(f"• Brier Score: {brier} — {b_interp}")

    lines.append("\n🎯 Калибровка по корзинам уверенности:")
    lines.append("(сырая уверенность → фактический винрейт)")
    for b in cal["bins"]:
        if b["n"] == 0:
            lines.append(f"• {b['lo']}-{b['hi']}%: нет данных")
        else:
            emp_txt = f"{round(b['emp'] * 100, 1)}%"
            pred_txt = f"{round(b['avg_pred'] * 100, 1)}%"
            lines.append(
                f"• {b['lo']}-{b['hi']}%: n={b['n']} | предсказано ~{pred_txt} | факт {emp_txt} "
                f"(WIN {b['wins']}/{b['n']})"
            )

    checked = [x for x in log if x.get("checked") and x.get("outcome") in ("WIN", "LOSS")]
    by_pair = {}
    for x in checked:
        p = x["pair"]
        by_pair.setdefault(p, [0, 0])
        if x["outcome"] == "WIN":
            by_pair[p][0] += 1
        else:
            by_pair[p][1] += 1
    if by_pair:
        lines.append("\n📊 По парам:")
        for p, (w, l) in sorted(by_pair.items(), key=lambda i: -(i[1][0] + i[1][1]))[:8]:
            lines.append(f"• {format_pair(p)}: {w} WIN / {l} LOSS")

    update.effective_message.reply_text("\n".join(lines))


def button_callback(update, context):
    query = update.callback_query
    query.answer()
    data = query.data or ""

    if data.startswith("tf|"):
        tf = data.split("|", 1)[1]
        context.chat_data["tf"] = tf
        query.edit_message_text(
            f"Таймфрейм выбран: {tf} ✨\nТеперь жми пару для анализа:",
            reply_markup=main_keyboard(),
        )
        return

    if data.startswith("pair|"):
        pair = data.split("|", 1)[1]
        tf = context.chat_data.get("tf", DEFAULT_TF)
        pair_str = format_pair(pair)
        query.message.reply_text(f"⏳ Считаю {pair_str} ({tf}) на реальных данных...")
        send_fun_animation(context, query.message.chat_id)
        try:
            msg = analyze_pair(pair, tf)
        except Exception as e:
            msg = f"🙈 Не удалось получить анализ по {pair_str}: {e}"
        query.message.reply_text(msg, reply_markup=main_keyboard())
        return

    if data == "scan":
        scan_command(update, context)
        return
    if data == "stats":
        stats_command(update, context)
        return
    if data == "calendar":
        news_command(update, context)
        return
    if data == "strength":
        strength_command(update, context)
        return
    if data == "macro":
        macro_command(update, context)
        return


# ------------------ Запуск ------------------

def start_command_bot():
    if not config.tg_token:
        print("[X] tg_token пуст, команды в Telegram отключены")
        return

    threading.Thread(target=journal_worker, daemon=True).start()

    updater = Updater(token=config.tg_token, use_context=True)
    dp = updater.dispatcher
    dp.add_handler(CommandHandler("start", start_command))
    dp.add_handler(CommandHandler("help", start_command))
    dp.add_handler(CommandHandler("menu", menu_command))
    dp.add_handler(CommandHandler("signal", signal_command))
    dp.add_handler(CommandHandler("scan", scan_command))
    dp.add_handler(CommandHandler("stats", stats_command))
    dp.add_handler(CommandHandler("news", news_command))
    dp.add_handler(CommandHandler("strength", strength_command))
    dp.add_handler(CommandHandler("macro", macro_command))
    dp.add_handler(CallbackQueryHandler(button_callback))

    updater.start_polling()
    print("[OK] Бот (15 пар, анти-429, калибровка) слушает команды в Telegram")
