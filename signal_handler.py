import json
import os
import threading
import time
from datetime import datetime, timezone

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

# Если захочешь свой стикер: пришли стикер боту @idstickerbot,
# скопируй его file_id и вставь сюда в кавычки.
# Пока пусто — бот отправляет анимированную мишень 🎯.
CUSTOM_STICKER_ID = ""


# ------------------ Форматирование и мелочи ------------------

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
    return "😴 Рынок сейчас вялый (боковик/праздники). Лучше подождать."


# ------------------ Данные TradingView ------------------

def get_tv_handler(symbol, timeframe):
    sym = symbol.upper().strip()
    if "USDT" in sym or sym in ("BTC", "ETH", "SOL"):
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
    if 0 <= hour < 7:
        return "Азия 🌙 (по мажорам часто тихо)"
    if 7 <= hour < 12:
        return "Лондон ☕ (активная сессия)"
    if 12 <= hour < 16:
        return "Лондон + Нью-Йорк ⚡ (пересечение, волатильно)"
    if 16 <= hour < 21:
        return "Нью-Йорк 🗽 (активная сессия)"
    return "Поздняя Америка / Азия 🛌 (затишье)"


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


# ------------------ Ядро анализа ------------------

def evaluate_pair(symbol, timeframe=DEFAULT_TF, include_mtf=True):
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
    rsi = ind.get("RSI")
    adx = ind.get("ADX")
    atr = ind.get("ATR")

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
                time.sleep(0.15)
            except Exception:
                mtf_parts.append(f"{htf.upper()} н/д")

    consensus = (buy_cnt - sell_cnt) / total_votes * 100.0
    confidence = abs(consensus) * 0.75 + (15 if "STRONG" in rec else 5) + mtf_score

    warnings = []
    if adx is not None:
        if adx < 18:
            confidence -= 15
            warnings.append(f"ADX {round(adx, 1)} — слабый тренд / флэт")
        elif adx >= 25 and ("BUY" in rec or "SELL" in rec):
            confidence += 8
    if rsi is not None:
        if "BUY" in rec and rsi > 70:
            confidence -= 10
            warnings.append(f"RSI {round(rsi, 1)} — перекупленность")
        if "SELL" in rec and rsi < 30:
            confidence -= 10
            warnings.append(f"RSI {round(rsi, 1)} — перепроданность")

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

    pivots = {}
    for key, label in (
        ("Pivot.M.Classic.Middle", "Pivot"),
        ("Pivot.M.Classic.R1", "R1"),
        ("Pivot.M.Classic.R2", "R2"),
        ("Pivot.M.Classic.S1", "S1"),
        ("Pivot.M.Classic.S2", "S2"),
    ):
        val = ind.get(key)
        if val is not None:
            pivots[label] = val

    resistance = None
    support = None
    if price is not None:
        res_candidates = [v for k, v in pivots.items() if v > price]
        sup_candidates = [v for k, v in pivots.items() if v < price]
        if res_candidates:
            resistance = min(res_candidates)
        if sup_candidates:
            support = max(sup_candidates)

    ema20, ema50 = ind.get("EMA20"), ind.get("EMA50")

    tp = sl = None
    if price is not None and atr is not None and verdict in ("BUY", "SELL"):
        if verdict == "BUY":
            tp = price + 1.5 * atr
            sl = price - 1.0 * atr
        else:
            tp = price - 1.5 * atr
            sl = price + 1.0 * atr

    score = confidence
    if verdict == "NEUTRAL":
        score -= 30
    if mtf_conflict:
        score -= 20
    if adx is not None and adx < 18:
        score -= 15
    if adx is not None and adx >= 25:
        score += 10
    if verdict == "BUY" and resistance is not None and tp is not None:
        if resistance < price + 0.7 * (tp - price):
            score -= 12
            warnings.append("Ближайшее сопротивление близко к цели")
    if verdict == "SELL" and support is not None and tp is not None:
        if support > price - 0.7 * (price - tp):
            score -= 12
            warnings.append("Ближайшая поддержка близко к цели")
    score = int(max(0, min(100, round(score))))

    return {
        "symbol": symbol,
        "tf": timeframe,
        "rec": rec,
        "verdict": verdict,
        "confidence": confidence,
        "score": score,
        "direction_text": direction_text,
        "price": price,
        "rsi": rsi,
        "adx": adx,
        "atr": atr,
        "buy_cnt": buy_cnt,
        "sell_cnt": sell_cnt,
        "neutral_cnt": neutral_cnt,
        "mtf_parts": mtf_parts,
        "resistance": resistance,
        "support": support,
        "ema20": ema20,
        "ema50": ema50,
        "tp": tp,
        "sl": sl,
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
        f"🐾 Старшие ТФ: {', '.join(res['mtf_parts']) if res['mtf_parts'] else 'н/д'}",
        f"🎛 Индикаторы {tf}: Buy {res['buy_cnt']} | Sell {res['sell_cnt']} | Neutral {res['neutral_cnt']}",
    ]
    if res["adx"] is not None:
        adx = res["adx"]
        trend_note = "тренд есть" if adx >= 25 else ("слабый/боковик" if adx < 18 else "умеренный")
        lines.append(f"⚡ ADX: {round(adx, 1)} ({trend_note})")
    if res["rsi"] is not None:
        lines.append(f"🌡 RSI: {round(res['rsi'], 1)}")
    if res["atr"] is not None:
        lines.append(f"📏 ATR ({tf}): {round(res['atr'], 5)}")
    if res["resistance"] is not None or res["support"] is not None:
        lines.append(
            f"🚧 Уровни: сопротивление {round(res['resistance'], 5) if res['resistance'] else 'н/д'} | "
            f"поддержка {round(res['support'], 5) if res['support'] else 'н/д'}"
        )
    if res["ema20"] is not None and res["ema50"] is not None:
        lines.append(f"📈 EMA20: {round(res['ema20'], 5)} | EMA50: {round(res['ema50'], 5)}")
    if res["tp"] is not None and res["sl"] is not None:
        lines.append(f"🎯 Ориентир: цель ~{round(res['tp'], 5)}, стоп ~{round(res['sl'], 5)}")
    lines.append(f"🕒 Горизонт: ориентировочно {HORIZON_MAP.get(tf, '1–4 часа')}")
    lines.append(f"🌍 Сессия (UTC): {get_session_note()}")
    if res["warnings"]:
        lines.append("⚠️ Замечания: " + "; ".join(res["warnings"]))
    lines.append("\n🐱 Это технический анализ, а не финансовая рекомендация.")
    return "\n".join(lines)


def analyze_pair(symbol, timeframe=DEFAULT_TF):
    try:
        res = evaluate_pair(symbol, timeframe, include_mtf=True)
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
        InlineKeyboardButton("🏆 Лучшая пара (Скан)", callback_data="scan"),
        InlineKeyboardButton("📈 Статистика", callback_data="stats"),
    ])
    return InlineKeyboardMarkup(rows)


# ------------------ Команды Telegram ------------------

def start_command(update, context):
    context.chat_data["tf"] = DEFAULT_TF
    text = (
        "Привет-привет! 👋 Я твой карманный теханалитик 🐾\n\n"
        "Что умею:\n"
        "• /menu — кнопки с парами (EUR/USD, XAU/USD, BTC/USDT и др.)\n"
        "• /signal EUR/USD 15m — разбор конкретной пары (можно и без слэша: EURUSD)\n"
        "• /scan — выбрать лучшую пару среди всех\n"
        "• /stats — статистика сбывшихся сигналов\n\n"
        "Таймфреймы: 1m, 5m, 15m, 30m, 1h, 2h, 4h, 1d\n"
        "Выбирай пару и погнали! 🚀"
    )
    update.effective_message.reply_text(text, reply_markup=main_keyboard())


def menu_command(update, context):
    update.effective_message.reply_text(
        "Так-так, что смотрим? 🔮\n"
        "Выбери таймфрейм, потом пару — или жми «🏆 Лучшая пара (Скан)»:",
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
        time.sleep(0.2)

    if not prelim:
        update.effective_message.reply_text("🙈 Не удалось получить котировки. Попробуйте позже.")
        return

    prelim.sort(key=lambda x: x[1], reverse=True)
    candidates = [x[0] for x in prelim[:6]]

    results = []
    for p in candidates:
        try:
            res = evaluate_pair(p, tf, include_mtf=True)
            results.append(res)
        except Exception:
            continue
        time.sleep(0.2)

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
    dp.add_handler(CallbackQueryHandler(button_callback))

    updater.start_polling()
    print("[OK] Весёлый и удобный бот слушает команды в Telegram")
