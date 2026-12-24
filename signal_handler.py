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
from tradingview_ta import Interval, TA_Handler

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

PAIRS = [
    "EURUSD", "GBPUSD", "USDJPY",
    "AUDUSD", "USDCAD", "USDCHF",
    "NZDUSD", "EURGBP", "EURJPY",
    "GBPJPY", "AUDJPY", "CADJPY",
    "CHFJPY", "EURCHF", "EURAUD",
    "EURCAD", "GBPAUD", "GBPCAD",
    "NZDJPY", "XAUUSD", "XAGUSD",
    "BTCUSDT", "ETHUSDT", "SOLUSDT",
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

# Если хочешь свой стикер — вставь сюда file_id от @idstickerbot
CUSTOM_STICKER_ID = ""

# Простой in-memory кэш для внешних API
_CACHE = {}
_CACHE_TTL = {
    "calendar": 900,
    "news": 600,
    "strength": 600,
    "cot": 3600,
    "oi": 300,
    "corr": 600,
}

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
    "positive", "hawkish", "recovery", "demand",
]
NEWS_NEG_WORDS = [
    "miss", "misses", "drop", "drops", "fall", "falls", "weak", "weaker",
    "bearish", "recession", "fear", "fears", "loss", "losses", "plunge",
    "crash", "cut", "cuts", "downgrade", "negative", "dovish", "risk",
    "selloff", "pressure", "slump", "tumble",
]


# ------------------ Кэш и общие хелперы ------------------

def cache_get(key, ttl_key):
    item = _CACHE.get(key)
    if not item:
        return None
    ts, val = item
    if time.time() - ts > _CACHE_TTL.get(ttl_key, 600):
        return None
    return val


def cache_set(key, val):
    _CACHE[key] = (time.time(), val)
    return val


def format_pair(symbol):
    s = symbol.upper().strip()
    for quote in ("USDT", "USDC", "BUSD"):
        if s.endswith(quote) and len(s) > len(quote):
            return f"{s[:-len(quote)]}/{quote}"
    if len(s) == 6:
        return f"{s[:3]}/{s[3:]}"
    return s


def sanitize_symbol(symbol):
    return (
        symbol.upper()
        .replace("/", "")
        .replace("-", "")
        .replace("_", "")
        .replace(" ", "")
        .strip()
    )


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


def market_mood_phrase(score, verdict):
    if verdict in ("BUY", "SELL") and score >= 70:
        return "🔥 ОГОНЬ! Сочный сетап, глаз радуется!"
    if verdict in ("BUY", "SELL") and score >= 45:
        return "👌 Вроде рабочий вариант, но без фанатизма."
    return "😴 Рынок сейчас вялый (боковик/затишье). Лучше подождать."


def is_weekend_utc():
    # Форекс/металлы закрыты в выходные, крипта торгуется
    wd = datetime.now(timezone.utc).weekday()
    return wd >= 5


# ------------------ Данные TradingView ------------------

def get_tv_handler(symbol, timeframe):
    sym = sanitize_symbol(symbol)
    if is_crypto(sym):
        return TA_Handler(
            symbol=sym,
            screener="crypto",
            exchange="BINANCE",
            interval=INTERVAL_MAP[timeframe],
        )

    if sym in ("XAUUSD", "XAGUSD"):
        for screener, exchange in (
            ("cfd", "OANDA"),
            ("cfd", "FX_IDC"),
            ("forex", "FX_IDC"),
            ("forex", "OANDA"),
        ):
            try:
                h = TA_Handler(
                    symbol=sym,
                    screener=screener,
                    exchange=exchange,
                    interval=INTERVAL_MAP[timeframe],
                )
                h.get_analysis()
                return h
            except Exception:
                continue
        raise ValueError(f"Не удалось получить данные по {format_pair(sym)}")

    last_err = None
    for exchange in ("FX_IDC", "OANDA", "FOREXCOM"):
        try:
            h = TA_Handler(
                symbol=sym,
                screener="forex",
                exchange=exchange,
                interval=INTERVAL_MAP[timeframe],
            )
            h.get_analysis()
            return h
        except Exception as e:
            last_err = e
            continue
    raise ValueError(f"Не удалось получить данные по {format_pair(sym)}: {last_err}")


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


def get_session_note():
    hour = datetime.now(timezone.utc).hour
    wd = datetime.now(timezone.utc).weekday()
    if wd >= 5:
        return "Выходные 🛌 (форекс/металлы закрыты, крипта 24/7)"
    if 0 <= hour < 7:
        return "Азия 🌙 (по мажорам часто тихо)"
    if 7 <= hour < 12:
        return "Лондон ☕ (активная сессия)"
    if 12 <= hour < 16:
        return "Лондон + Нью-Йорк ⚡ (пересечение, волатильно)"
    if 16 <= hour < 21:
        return "Нью-Йорк 🗽 (активная сессия)"
    return "Поздняя Америка / Азия 🛌 (затишье)"


# ------------------ Уровень 2: Экономический календарь ------------------

def fetch_calendar_events():
    cached = cache_get("calendar_all", "calendar")
    if cached is not None:
        return cached
    events = []
    try:
        url = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
        r = requests.get(url, timeout=4, headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code == 200:
            raw = r.json()
            now = datetime.now(timezone.utc)
            for ev in raw:
                if str(ev.get("impact", "")).lower() != "high":
                    continue
                date_str = ev.get("date", "")
                dt = None
                try:
                    # Формат ISO с offset, например 2026-12-24T15:30:00-05:00
                    dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                except Exception:
                    continue
                # Оставляем события от -30 мин до +48 часов
                diff_min = (dt - now).total_seconds() / 60.0
                if -30 <= diff_min <= 48 * 60:
                    events.append({
                        "title": ev.get("title", "Event"),
                        "country": str(ev.get("country", "")).upper(),
                        "datetime": dt,
                        "forecast": ev.get("forecast", ""),
                        "previous": ev.get("previous", ""),
                    })
    except Exception as e:
        print("[!] calendar fetch error:", e)
    events.sort(key=lambda x: x["datetime"])
    return cache_set("calendar_all", events)


def get_pair_upcoming_events(symbol, hours_ahead=24):
    events = fetch_calendar_events()
    if not events:
        return []
    base, quote = split_pair_currencies(symbol)
    relevant_countries = set()
    for cur in (base, quote):
        if cur == "USD":
            relevant_countries.add("USD")
        elif cur == "XAU":
            relevant_countries.add("USD")
        elif cur == "XAG":
            relevant_countries.add("USD")
        else:
            relevant_countries.add(cur)
    now = datetime.now(timezone.utc)
    out = []
    for ev in events:
        diff_min = (ev["datetime"] - now).total_seconds() / 60.0
        if -30 <= diff_min <= hours_ahead * 60:
            if ev["country"] in relevant_countries or ev["country"] in ("ALL", "EUR", "USD"):
                out.append(ev)
    return out[:4]


# ------------------ Уровень 2: Новостной сентимент (RSS) ------------------

def analyze_news_sentiment(symbol):
    sym = sanitize_symbol(symbol)
    cache_key = f"news_{sym}"
    cached = cache_get(cache_key, "news")
    if cached is not None:
        return cached

    base, quote = split_pair_currencies(sym)
    query = f"{base}{quote}=X" if not is_crypto(sym) else f"{base}-{quote}"
    if sym in ("XAUUSD", "XAGUSD"):
        query = "GC=F" if sym == "XAUUSD" else "SI=F"

    headlines = []
    try:
        url = f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={query}&region=US&lang=en-US"
        r = requests.get(url, timeout=4, headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code == 200 and r.text:
            root = ET.fromstring(r.text)
            for item in root.findall(".//item")[:12]:
                title = item.findtext("title") or ""
                if title:
                    headlines.append(title.strip())
    except Exception as e:
        print("[!] news fetch error:", e)

    if not headlines:
        res = {"score": 0, "label": "нет свежих заголовков", "count": 0, "samples": []}
        return cache_set(cache_key, res)

    score = 0
    for h in headlines:
        low = h.lower()
        for w in NEWS_POS_WORDS:
            if re.search(rf"\b{re.escape(w)}\b", low):
                score += 1
        for w in NEWS_NEG_WORDS:
            if re.search(rf"\b{re.escape(w)}\b", low):
                score -= 1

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

    res = {
        "score": score,
        "label": label,
        "count": len(headlines),
        "samples": headlines[:2],
    }
    return cache_set(cache_key, res)


# ------------------ Уровень 2: Сила валют ------------------

def compute_currency_strength(timeframe="1h"):
    cached = cache_get(f"strength_{timeframe}", "strength")
    if cached is not None:
        return cached

    scores = {c: 0.0 for c in CURRENCY_SYMBOLS}
    counts = {c: 0 for c in CURRENCY_SYMBOLS}

    pairs_for_strength = [
        "EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "USDCHF", "NZDUSD",
        "EURGBP", "EURJPY", "GBPJPY", "AUDJPY", "CADJPY", "CHFJPY", "NZDJPY",
        "EURCHF", "EURAUD", "EURCAD", "GBPAUD", "GBPCAD",
    ]

    for p in pairs_for_strength:
        base, quote = split_pair_currencies(p)
        if base not in scores or quote not in scores:
            continue
        try:
            analysis = get_tv_handler(p, timeframe).get_analysis()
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
        except Exception:
            continue
        time.sleep(0.12)

    result = []
    for c in CURRENCY_SYMBOLS:
        avg = scores[c] / counts[c] if counts[c] else 0.0
        result.append((c, round(avg, 1)))
    result.sort(key=lambda x: x[1], reverse=True)
    return cache_set(f"strength_{timeframe}", result)


# ------------------ Уровень 2: Корреляция (прокси по ТФ) ------------------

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


def get_tf_changes(symbol):
    tfs = ["15m", "30m", "1h", "2h", "4h", "1d"]
    vals = []
    for tf in tfs:
        try:
            ind = get_tv_handler(symbol, tf).get_analysis().indicators
            ch = ind.get("change")
            if ch is None:
                ch = 0.0
            vals.append(float(ch))
        except Exception:
            vals.append(0.0)
    return vals


def estimate_correlation(symbol1, symbol2):
    key = f"corr_{symbol1}_{symbol2}"
    cached = cache_get(key, "corr")
    if cached is not None:
        return cached
    c1 = get_tf_changes(symbol1)
    c2 = get_tf_changes(symbol2)
    r = pearson_corr(c1, c2)
    res = round(r, 2)
    return cache_set(key, res)


# ------------------ Уровень 3: OI + Funding (Bybit/Binance) ------------------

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

    # Bybit v5 linear
    try:
        url = f"https://api.bybit.com/v5/market/tickers?category=linear&symbol={sym}"
        r = requests.get(url, timeout=3)
        if r.status_code == 200:
            data = r.json()
            items = data.get("result", {}).get("list", [])
            if items:
                it = items[0]
                oi = float(it.get("openInterest", 0) or 0)
                fr = float(it.get("fundingRate", 0) or 0)
                price = float(it.get("lastPrice", 0) or 0)
                oi_usd = oi * price if price else oi
                res = {
                    "symbol": sym,
                    "oi": oi,
                    "oi_usd": oi_usd,
                    "funding": fr,
                    "source": "Bybit",
                }
                return cache_set(key, res)
    except Exception as e:
        print("[!] Bybit OI error:", e)

    # Запасной вариант: Binance futures
    try:
        url = f"https://fapi.binance.com/fapi/v1/openInterest?symbol={sym}"
        r = requests.get(url, timeout=3)
        if r.status_code == 200:
            oi = float(r.json().get("openInterest", 0))
            res = {
                "symbol": sym,
                "oi": oi,
                "oi_usd": None,
                "funding": None,
                "source": "Binance",
            }
            return cache_set(key, res)
    except Exception as e:
        print("[!] Binance OI error:", e)

    return cache_set(key, {"error": True})


# ------------------ Уровень 3: COT (CFTC) ------------------

def fetch_cot_data():
    cached = cache_get("cot_all", "cot")
    if cached is not None:
        return cached

    out = {}
    try:
        # Socrata API CFTC: Legacy Futures Only
        url = (
            "https://publicreporting.cftc.gov/resource/6dca-aqww.json"
            "?$limit=200&$order=report_date_as_yyyy_mm_dd%20DESC"
        )
        r = requests.get(url, timeout=4, headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code == 200:
            rows = r.json()
            for row in rows:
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
                        net = long_pos - short_pos
                        out[cur] = {
                            "market": row.get("market_and_exchange_names", ""),
                            "date": row.get("report_date_as_yyyy_mm_dd", ""),
                            "long": long_pos,
                            "short": short_pos,
                            "net": net,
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
            d = cot[cur]
            net = d["net"]
            label = "нетто-лонг 🟢" if net > 0 else ("нетто-шорт 🔴" if net < 0 else "нейтрально")
            parts.append(f"{cur}: {label} ({int(net):+d})")
    return parts


# ------------------ Журнал сигналов ------------------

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
            json.dump(data[-300:], f, ensure_ascii=False, indent=2)
    except Exception as e:
        print("[X] log save error:", e)


def add_signal_to_log(pair, tf, verdict, price, tp, sl, confidence):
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
        "confidence": confidence,
        "checked": False,
        "outcome": None,
        "exit_price": None,
    })
    save_log(data)


# ------------------ Уровень 1: Расширенный анализ индикаторов ------------------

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


def evaluate_pair(symbol, timeframe=DEFAULT_TF, include_mtf=True, include_macro=True):
    symbol = sanitize_symbol(symbol)
    if timeframe not in INTERVAL_MAP:
        raise ValueError(f"Неверный таймфрейм. Доступно: {', '.join(INTERVAL_MAP.keys())}")

    analysis = get_tv_handler(symbol, timeframe).get_analysis()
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
        for htf in get_higher_tfs(timeframe):
            if htf not in INTERVAL_MAP:
                continue
            try:
                h_rec = get_tv_handler(symbol, htf).get_analysis().summary.get(
                    "RECOMMENDATION", "NEUTRAL"
                )
                mtf_parts.append(f"{htf.upper()} {h_rec}")
                if "BUY" in rec and "BUY" in h_rec:
                    mtf_score += 12
                elif "SELL" in rec and "SELL" in h_rec:
                    mtf_score += 12
                elif ("BUY" in rec and "SELL" in h_rec) or ("SELL" in rec and "BUY" in h_rec):
                    mtf_score -= 25
                    mtf_conflict = True
                time.sleep(0.12)
            except Exception:
                mtf_parts.append(f"{htf.upper()} н/д")

    consensus = (buy_cnt - sell_cnt) / total_votes * 100.0
    confidence = abs(consensus) * 0.72 + (15 if "STRONG" in rec else 5) + mtf_score

    warnings = []
    confirmations = []

    # ADX
    if adx is not None:
        if adx < 18:
            confidence -= 15
            warnings.append(f"ADX {round(adx, 1)} — слабый тренд / флэт")
        elif adx >= 25 and ("BUY" in rec or "SELL" in rec):
            confidence += 8
            confirmations.append("ADX подтверждает тренд")

    # RSI
    if rsi is not None:
        if "BUY" in rec and rsi > 70:
            confidence -= 10
            warnings.append(f"RSI {round(rsi, 1)} — перекупленность")
        elif "BUY" in rec and 45 <= rsi <= 68:
            confidence += 4
        if "SELL" in rec and rsi < 30:
            confidence -= 10
            warnings.append(f"RSI {round(rsi, 1)} — перепроданность")
        elif "SELL" in rec and 32 <= rsi <= 55:
            confidence += 4

    # Stoch RSI / Stoch K,D
    if stoch_rsi_k is not None:
        if "BUY" in rec and stoch_rsi_k > 85:
            confidence -= 7
            warnings.append(f"Stoch RSI {round(stoch_rsi_k, 1)} — перегрев")
        elif "SELL" in rec and stoch_rsi_k < 15:
            confidence -= 7
            warnings.append(f"Stoch RSI {round(stoch_rsi_k, 1)} — перепроданность")
    if stoch_k is not None and stoch_d is not None:
        if "BUY" in rec and stoch_k > stoch_d and stoch_k < 80:
            confidence += 3
        if "SELL" in rec and stoch_k < stoch_d and stoch_k > 20:
            confidence += 3

    # CCI20
    if cci20 is not None:
        if "BUY" in rec and cci20 > 100:
            confidence += 4
        elif "BUY" in rec and cci20 < -100:
            confidence -= 8
            warnings.append(f"CCI20 {round(cci20, 1)} против BUY")
        if "SELL" in rec and cci20 < -100:
            confidence += 4
        elif "SELL" in rec and cci20 > 100:
            confidence -= 8
            warnings.append(f"CCI20 {round(cci20, 1)} против SELL")

    # Williams %R
    if will_r is not None:
        if "BUY" in rec and will_r < -85:
            confidence -= 5
        if "SELL" in rec and will_r > -15:
            confidence -= 5

    # Momentum / MFI
    if mom is not None:
        if "BUY" in rec and mom > 0:
            confidence += 3
        elif "BUY" in rec and mom < 0:
            confidence -= 4
        if "SELL" in rec and mom < 0:
            confidence += 3
        elif "SELL" in rec and mom > 0:
            confidence -= 4
    if mfi is not None:
        if "BUY" in rec and mfi > 80:
            confidence -= 5
            warnings.append(f"MFI {round(mfi, 1)} — перекупленность")
        if "SELL" in rec and mfi < 20:
            confidence -= 5
            warnings.append(f"MFI {round(mfi, 1)} — перепроданность")

    # Долгосрочные MA / Ichimoku / VWMA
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
                confidence += 5
                confirmations.append("Цена выше долгосрочных средних")
            elif "SELL" in rec and above <= 1:
                confidence += 5
                confirmations.append("Цена ниже долгосрочных средних")
            elif "BUY" in rec and above <= 1:
                confidence -= 8
                warnings.append("Цена ниже долгосрочных средних (контртренд)")
            elif "SELL" in rec and above >= total_ma - 1:
                confidence -= 8
                warnings.append("Цена выше долгосрочных средних (контртренд)")

    confidence = int(max(5, min(95, round(confidence))))

    if "BUY" in rec and confidence >= 25:
        verdict = "BUY"
        conf_label = "Сильный" if confidence >= 70 else ("Умеренный" if confidence >= 45 else "Спекулятивный")
        direction_text = f"🚀 Ожидается движение ВВЕРХ (BUY, {conf_label.lower()})"
    elif "SELL" in rec and confidence >= 25:
        verdict = "SELL"
        conf_label = "Сильный" if confidence >= 70 else ("Умеренный" if confidence >= 45 else "Спекулятивный")
        direction_text = f"📉 Ожидается движение ВНИЗ (SELL, {conf_label.lower()})"
    else:
        verdict = "NEUTRAL"
        confidence = min(confidence, 35)
        direction_text = "😴 Неопределённость / боковик (Ждать)"

    # Уровни: Classic + Fibonacci + Camarilla + Woodie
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

    resistance = None
    support = None
    resistance_src = None
    support_src = None
    if price is not None:
        res_candidates = [(k, v) for k, v in pivots.items() if v > price]
        sup_candidates = [(k, v) for k, v in pivots.items() if v < price]
        if res_candidates:
            resistance_src, resistance = min(res_candidates, key=lambda x: x[1])
        if sup_candidates:
            support_src, support = max(sup_candidates, key=lambda x: x[1])

    # Volume Profile proxy: POC = VWMA (или EMA20/BB basis), Value Area = BB lower..upper
    poc_proxy = vwma if vwma is not None else (bb_basis if bb_basis is not None else ema20)
    va_low = bb_lower
    va_high = bb_upper

    # TP / SL по ATR
    tp = sl = None
    if price is not None and atr is not None and verdict in ("BUY", "SELL"):
        if verdict == "BUY":
            tp = price + 1.5 * atr
            sl = price - 1.0 * atr
        else:
            tp = price - 1.5 * atr
            sl = price + 1.0 * atr

    # Оценка качества сетапа
    score = confidence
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
    score = int(max(0, min(100, round(score))))

    # Микроструктура / ликвидность (прокси)
    microstructure = []
    if price and atr:
        spread_proxy_pct = (atr / price) * 100.0 * 0.08  # очень грубый прокси спреда
        microstructure.append(f"прокси-спред ~{round(spread_proxy_pct, 3)}%")
    if vol_d is not None:
        microstructure.append(f"Volatility.D {round(vol_d, 2)}")
    if is_weekend_utc() and not is_crypto(symbol):
        warnings.append("Выходные: форекс/металлы закрыты")

    # Макро/контекст (календарь, новости, корреляция, OI/COT)
    macro_lines = []
    news_info = None
    upcoming_events = []
    corr_info = None
    oi_funding = None
    cot_parts = None

    if include_macro:
        try:
            upcoming_events = get_pair_upcoming_events(symbol, hours_ahead=24)
        except Exception as e:
            print("[!] upcoming events error:", e)
        try:
            news_info = analyze_news_sentiment(symbol)
        except Exception as e:
            print("[!] news sentiment error:", e)
        try:
            # Корреляция с USD-прокси (EURUSD или USDJPY/DXY)
            ref = "EURUSD" if symbol != "EURUSD" else "GBPUSD"
            corr_info = (ref, estimate_correlation(symbol, ref))
        except Exception as e:
            print("[!] correlation error:", e)
        try:
            oi_funding = fetch_crypto_oi_funding(symbol)
        except Exception as e:
            print("[!] oi error:", e)
        try:
            cot_parts = get_pair_cot(symbol)
        except Exception as e:
            print("[!] cot error:", e)

        if upcoming_events:
            ev_strs = []
            for ev in upcoming_events[:2]:
                diff_min = int((ev["datetime"] - datetime.now(timezone.utc)).total_seconds() / 60)
                when = f"через {diff_min} мин" if diff_min >= 0 else f"{abs(diff_min)} мин назад"
                ev_strs.append(f"{ev['country']} {ev['title']} ({when})")
            macro_lines.append("📰 Календарь: " + "; ".join(ev_strs))
        if news_info and news_info.get("count", 0) > 0:
            macro_lines.append(
                f"🗞 Новости: {news_info['label']} (заголовков: {news_info['count']})"
            )
        if corr_info:
            ref, r = corr_info
            note = "высокая корреляция" if abs(r) >= 0.7 else ("средняя" if abs(r) >= 0.4 else "слабая")
            sign = "прямая" if r >= 0 else "обратная"
            macro_lines.append(f"🔗 Корреляция с {format_pair(ref)}: {r} ({sign}, {note})")
        if oi_funding and not oi_funding.get("error"):
            oi_txt = f"OI ~{int(oi_funding['oi_usd']):,}$" if oi_funding.get("oi_usd") else f"OI {int(oi_funding['oi'])}"
            fr = oi_funding.get("funding")
            fr_txt = f", funding {round(fr * 100, 3)}%" if fr is not None else ""
            macro_lines.append(f"🏦 {oi_funding['source']}: {oi_txt}{fr_txt}")
        if cot_parts:
            macro_lines.append("🏛 COT: " + "; ".join(cot_parts))

    return {
        "symbol": symbol,
        "tf": timeframe,
        "rec": rec,
        "verdict": verdict,
        "confidence": confidence,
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
    }


def format_analysis(res):
    pair_str = format_pair(res["symbol"])
    tf = res["tf"]
    price = res["price"]
    lines = [
        f"🎯 {pair_str} — разбор на {tf}",
        f"💰 Цена: {round(price, 5) if price is not None else 'н/д'}",
        f"🧭 Вердикт: {res['verdict']} (уверенность {res['confidence']}%)",
        res["direction_text"],
        f"📐 Режим рынка: {res['regime']}",
        f"🐾 Старшие ТФ: {', '.join(res['mtf_parts']) if res['mtf_parts'] else 'н/д'}",
        f"🎛 Голоса {tf}: Buy {res['buy_cnt']} | Sell {res['sell_cnt']} | Neutral {res['neutral_cnt']}",
        "",
    ]

    # Свечные / ценовые данные
    if res["open"] is not None and res["high"] is not None and res["low"] is not None:
        lines.append(
            f"🕯 O/H/L: {round(res['open'], 5)} / {round(res['high'], 5)} / {round(res['low'], 5)}"
        )
    if res["change_pct"] is not None:
        lines.append(f"📈 Изменение: {round(res['change_pct'], 3)}%")
    if res["volume"] is not None:
        lines.append(f"📦 Объём: {res['volume']}")

    # Индикаторы
    ind_line = []
    if res["adx"] is not None:
        adx = res["adx"]
        trend_note = "тренд" if adx >= 25 else ("флэт" if adx < 18 else "умеренно")
        ind_line.append(f"ADX {round(adx, 1)} ({trend_note})")
    if res["rsi"] is not None:
        ind_line.append(f"RSI {round(res['rsi'], 1)}")
    if res["stoch_rsi_k"] is not None:
        ind_line.append(f"StochRSI {round(res['stoch_rsi_k'], 1)}")
    if ind_line:
        lines.append("⚡ " + " | ".join(ind_line))

    ind_line2 = []
    if res["stoch_k"] is not None and res["stoch_d"] is not None:
        ind_line2.append(f"Stoch {round(res['stoch_k'], 1)}/{round(res['stoch_d'], 1)}")
    if res["cci20"] is not None:
        ind_line2.append(f"CCI20 {round(res['cci20'], 1)}")
    if res["will_r"] is not None:
        ind_line2.append(f"%R {round(res['will_r'], 1)}")
    if res["mom"] is not None:
        ind_line2.append(f"Mom {round(res['mom'], 3)}")
    if res["mfi"] is not None:
        ind_line2.append(f"MFI {round(res['mfi'], 1)}")
    if ind_line2:
        lines.append("🌡 " + " | ".join(ind_line2))

    # Волатильность и полосы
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
        lines.append("📏 " + " | ".join(vol_line))

    # Средние и Ichimoku
    ma_parts = []
    for label, key in (
        ("EMA20", "ema20"), ("EMA50", "ema50"), ("EMA100", "ema100"), ("EMA200", "ema200"),
        ("SMA100", "sma100"), ("SMA200", "sma200"), ("VWMA", "vwma"), ("Ichimoku", "ichimoku"),
    ):
        val = res.get(key)
        if val is not None:
            ma_parts.append(f"{label} {round(val, 5)}")
    if ma_parts:
        lines.append("📈 " + " | ".join(ma_parts[:5]))
        if len(ma_parts) > 5:
            lines.append("📈 " + " | ".join(ma_parts[5:]))

    # Уровни
    if res["resistance"] is not None or res["support"] is not None:
        res_str = (
            f"{round(res['resistance'], 5)} ({res['resistance_src']})"
            if res["resistance"] is not None else "н/д"
        )
        sup_str = (
            f"{round(res['support'], 5)} ({res['support_src']})"
            if res["support"] is not None else "н/д"
        )
        lines.append(f"🚧 Сопротивление: {res_str} | Поддержка: {sup_str}")

    # Volume Profile proxy
    vp_parts = []
    if res["poc_proxy"] is not None:
        vp_parts.append(f"POC-прокси {round(res['poc_proxy'], 5)}")
    if res["va_low"] is not None and res["va_high"] is not None:
        vp_parts.append(f"Value Area {round(res['va_low'], 5)}–{round(res['va_high'], 5)}")
    if vp_parts:
        lines.append("📊 Объёмный профиль (прокси): " + " | ".join(vp_parts))

    if res["tp"] is not None and res["sl"] is not None:
        lines.append(f"🎯 Ориентир по ATR: цель ~{round(res['tp'], 5)}, стоп ~{round(res['sl'], 5)}")

    if res["microstructure"]:
        lines.append("🔬 Микроструктура: " + "; ".join(res["microstructure"]))

    lines.append(f"🕒 Горизонт: ориентировочно {HORIZON_MAP.get(tf, '1–4 часа')}")
    lines.append(f"🌍 Сессия (UTC): {get_session_note()}")

    if res["confirmations"]:
        lines.append("✅ Подтверждения: " + "; ".join(res["confirmations"][:4]))

    if res["macro_lines"]:
        lines.append("")
        lines.extend(res["macro_lines"])

    if res["warnings"]:
        lines.append("⚠️ Замечания: " + "; ".join(res["warnings"][:5]))

    lines.append("\n🐱 Это технический анализ, а не финансовая рекомендация.")
    return "\n".join(lines)


def analyze_pair(symbol, timeframe=DEFAULT_TF):
    try:
        res = evaluate_pair(symbol, timeframe, include_mtf=True, include_macro=True)
    except Exception as e:
        return f"🙈 Не удалось получить анализ по {format_pair(sanitize_symbol(symbol))}: {e}"
    add_signal_to_log(
        res["symbol"], res["tf"], res["verdict"], res["price"], res["tp"], res["sl"], res["confidence"]
    )
    return format_analysis(res)


# ------------------ Фоновая проверка журнала ------------------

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
                    analysis = get_tv_handler(item["pair"], item["tf"]).get_analysis()
                    cur = analysis.indicators.get("close")
                    if cur is None:
                        continue
                    entry = item["entry"]
                    verdict = item["verdict"]
                    tp, sl = item.get("tp"), item.get("sl")
                    item["exit_price"] = cur
                    item["checked"] = True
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


# ------------------ Новые команды: Календарь / Сила валют / OI+COT ------------------

def news_command(update, context):
    events = fetch_calendar_events()
    if not events:
        update.effective_message.reply_text(
            "📰 Не удалось загрузить экономический календарь сейчас (или на этой неделе нет событий высокой важности).",
            reply_markup=main_keyboard(),
        )
        return
    now = datetime.now(timezone.utc)
    lines = ["📰 Ближайшие важные события (High impact):"]
    for ev in events[:12]:
        diff_min = int((ev["datetime"] - now).total_seconds() / 60)
        if diff_min >= 0:
            when = f"через {diff_min // 60}ч {diff_min % 60}м"
        else:
            when = f"{abs(diff_min)} мин назад"
        fc = ev.get("forecast", "")
        pv = ev.get("previous", "")
        extra = f" (прогноз {fc}, пред. {pv})" if (fc or pv) else ""
        lines.append(f"• {ev['country']} — {ev['title']} [{when}]{extra}")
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
            oi_txt = f"OI ~{int(info['oi_usd']):,}$" if info.get("oi_usd") else f"OI {int(info['oi'])}"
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
        for cur in ("USD", "EUR", "GBP", "JPY", "AUD", "CAD", "CHF", "NZD", "XAU", "XAG", "BTC"):
            if cur in cot:
                net = cot[cur]["net"]
                label = "лонг 🟢" if net > 0 else ("шорт 🔴" if net < 0 else "нейтр ⚪")
                lines.append(f"• {cur}: {label} ({int(net):+d})")
    else:
        lines.append("\n🏛 COT (CFTC): данные временно недоступны.")
    update.effective_message.reply_text("\n".join(lines), reply_markup=main_keyboard())


# ------------------ Команды Telegram ------------------

def start_command(update, context):
    context.chat_data["tf"] = DEFAULT_TF
    text = (
        "Привет-привет! 👋 Я твой карманный теханалитик 🐾\n\n"
        "Что умею:\n"
        "• /menu — кнопки с парами (EUR/USD, XAU/USD, BTC/USDT и др.)\n"
        "• /signal EUR/USD 15m — полный разбор пары\n"
        "• /scan — выбрать лучшую пару среди всех\n"
        "• /stats — статистика сбывшихся сигналов\n"
        "• /news — экономический календарь\n"
        "• /strength — сила валют\n"
        "• /macro — OI / Funding / COT\n\n"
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
    tf = context.args[1].lower() if len(context.args) > 1 else context.chat_data.get("tf", DEFAULT_TF)
    update.effective_message.reply_text(f"🔮 Шаманю по {format_pair(symbol)} ({tf})...")
    msg = analyze_pair(symbol, tf)
    update.effective_message.reply_text(msg)


def scan_command(update, context):
    tf = context.chat_data.get("tf", DEFAULT_TF)
    update.effective_message.reply_text(
        f"🎲 Кидаю кубик удачи и сканирую {len(WATCHLIST)} пар на {tf}..."
    )
    send_fun_animation(context, update.effective_chat.id)

    prelim = []
    for p in WATCHLIST:
        try:
            analysis = get_tv_handler(p, tf).get_analysis()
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
        time.sleep(0.15)

    if not prelim:
        update.effective_message.reply_text("🙈 Не удалось получить котировки. Попробуйте позже.")
        return

    prelim.sort(key=lambda x: x[1], reverse=True)
    candidates = [x[0] for x in prelim[:5]]

    results = []
    for p in candidates:
        try:
            res = evaluate_pair(p, tf, include_mtf=True, include_macro=True)
            results.append(res)
        except Exception:
            continue
        time.sleep(0.15)

    if not results:
        update.effective_message.reply_text("🙈 Не удалось завершить глубокий анализ. Попробуйте позже.")
        return

    results.sort(key=lambda r: r["score"], reverse=True)
    best = results[0]

    if best["verdict"] in ("BUY", "SELL") and best["score"] >= 45:
        add_signal_to_log(
            best["symbol"], best["tf"], best["verdict"], best["price"], best["tp"], best["sl"], best["confidence"]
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
                f"• {format_pair(r['symbol'])} ({r['verdict']}, уверенность {r['confidence']}%, качество {r['score']}/100)"
            )
    lines.append("\n💡 Для подробностей жми /menu и выбери пару.")
    update.effective_message.reply_text("\n".join(lines))


def stats_command(update, context):
    data = [x for x in load_log() if x.get("checked")]
    if not data:
        update.effective_message.reply_text(
            "📊 Пока нет завершённых сигналов для статистики.\n"
            "Я проверяю их автоматически через время после выдачи."
        )
        return
    wins = sum(1 for x in data if x.get("outcome") == "WIN")
    losses = sum(1 for x in data if x.get("outcome") == "LOSS")
    total = wins + losses
    wr = round(wins / total * 100, 1) if total else 0
    lines = [
        f"📈 Твоя статистика (проверено: {total})",
        f"🎯 Винрейт: {wr}% ({wins} WIN / {losses} LOSS)",
    ]
    by_pair = {}
    for x in data:
        p = x["pair"]
        by_pair.setdefault(p, [0, 0])
        if x["outcome"] == "WIN":
            by_pair[p][0] += 1
        else:
            by_pair[p][1] += 1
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
        query.message.reply_text(f"⏳ Считаю {pair_str} ({tf})...")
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
    print("[OK] Полный бот со всеми данными слушает команды в Telegram")
