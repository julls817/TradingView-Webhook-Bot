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
    "EURUSD", "GBPUSD", "USDJPY", "AUDUSD",
    "USDCAD", "USDCHF", "NZDUSD", "EURGBP",
    "EURJPY", "GBPJPY", "AUDJPY", "XAUUSD", "BTCUSDT",
]

WATCHLIST = [
    "EURUSD", "GBPUSD", "USDJPY", "AUDUSD",
    "USDCAD", "XAUUSD", "EURJPY", "GBPJPY",
]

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
DEFAULT_PAIR = "EURUSD"


# ------------------ Вспомогательные функции ------------------

def get_tv_handler(symbol, timeframe):
    sym = symbol.upper().strip()
    if "USDT" in sym or "BTC" in sym or "ETH" in sym:
        return TA_Handler(
            symbol=sym,
            screener="crypto",
            exchange="BINANCE",
            interval=INTERVAL_MAP[timeframe],
        )
    # Форекс и металлы
    for exchange in ("FX_IDC", "OANDA"):
        try:
            h = TA_Handler(
                symbol=sym,
                screener="forex",
                exchange=exchange,
                interval=INTERVAL_MAP[timeframe],
            )
            h.get_analysis()
            return h
        except Exception:
            continue
    return TA_Handler(
        symbol=sym,
        screener="forex",
        exchange="FX_IDC",
        interval=INTERVAL_MAP[timeframe],
    )


def get_higher_tfs(tf):
    if tf in ("1m", "5m"):
        return ["15m", "1h"]
    if tf in ("15m", "30m"):
        return ["1h", "4h"]
    if tf in ("1h", "2h"):
        return ["4h", "1d"]
    return ["1d", "1W" if False else "1d"]


def get_session_note():
    hour = datetime.now(timezone.utc).hour
    if 0 <= hour < 7:
        return "Азия (низкая волатильность по мажорам)"
    if 7 <= hour < 12:
        return "Лондон (активная сессия)"
    if 12 <= hour < 16:
        return "Лондон + Нью-Йорк (пересечение, высокая волатильность)"
    if 16 <= hour < 21:
        return "Нью-Йорк (активная сессия)"
    return "Поздняя Америка / Азия (затишье)"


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


# ------------------ Анализ пары ------------------

def analyze_pair(symbol, timeframe=DEFAULT_TF):
    symbol = symbol.upper().strip()
    if timeframe not in INTERVAL_MAP:
        return f"Неверный таймфрейм. Доступно: {', '.join(INTERVAL_MAP.keys())}"

    current_handler = get_tv_handler(symbol, timeframe)
    analysis = current_handler.get_analysis()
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

    # Контекст старших ТФ
    mtf_parts = []
    mtf_score = 0
    for htf in get_higher_tfs(timeframe):
        if htf not in INTERVAL_MAP:
            continue
        try:
            h_rec = get_tv_handler(symbol, htf).get_analysis().summary.get("RECOMMENDATION", "NEUTRAL")
            mtf_parts.append(f"{htf.upper()} {h_rec}")
            if "BUY" in rec and "BUY" in h_rec:
                mtf_score += 12
            elif "SELL" in rec and "SELL" in h_rec:
                mtf_score += 12
            elif ("BUY" in rec and "SELL" in h_rec) or ("SELL" in rec and "BUY" in h_rec):
                mtf_score -= 20
        except Exception:
            mtf_parts.append(f"{htf.upper()} н/д")

    # Базовая уверенность
    consensus = (buy_cnt - sell_cnt) / total_votes * 100.0
    confidence = abs(consensus) * 0.75 + (15 if ("STRONG" in rec) else 5) + mtf_score

    # Фильтры ADX / RSI
    warnings = []
    if adx is not None:
        if adx < 18:
            confidence -= 15
            warnings.append(f"ADX {round(adx,1)} — слабый тренд / флэт")
        elif adx >= 25 and ("BUY" in rec or "SELL" in rec):
            confidence += 8
    if rsi is not None:
        if "BUY" in rec and rsi > 70:
            confidence -= 10
            warnings.append(f"RSI {round(rsi,1)} — перекупленность")
        if "SELL" in rec and rsi < 30:
            confidence -= 10
            warnings.append(f"RSI {round(rsi,1)} — перепроданность")

    confidence = int(max(5, min(95, round(confidence))))

    # Итоговый вердикт
    if "BUY" in rec and confidence >= 25:
        verdict = "BUY"
        conf_label = "Сильный" if confidence >= 70 else ("Умеренный" if confidence >= 45 else "Спекулятивный")
        direction_text = f"📈 Ожидается движение ВВЕРХ (BUY, {conf_label.lower()})"
    elif "SELL" in rec and confidence >= 25:
        verdict = "SELL"
        conf_label = "Сильный" if confidence >= 70 else ("Умеренный" if confidence >= 45 else "Спекулятивный")
        direction_text = f"📉 Ожидается движение ВНИЗ (SELL, {conf_label.lower()})"
    else:
        verdict = "NEUTRAL"
        confidence = min(confidence, 35)
        direction_text = "➖ Неопределённость / боковик (Ждать)"

    # Уровни из Pivot Points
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

    # EMA как запасные/дополнительные ориентиры
    ema20, ema50, ema200 = ind.get("EMA20"), ind.get("EMA50"), ind.get("EMA200")

    # TP / SL по ATR
    tp = sl = None
    if price is not None and atr is not None and verdict in ("BUY", "SELL"):
        if verdict == "BUY":
            tp = price + 1.5 * atr
            sl = price - 1.0 * atr
        else:
            tp = price - 1.5 * atr
            sl = price + 1.0 * atr

    lines = [
        f"📊 {symbol} — анализ {timeframe}",
        f"Цена: {round(price, 5) if price is not None else 'н/д'}",
        f"Вердикт: {verdict} (уверенность {confidence}%)",
        direction_text,
        f"Тренд старших ТФ: {', '.join(mtf_parts) if mtf_parts else 'н/д'}",
        f"Индикаторы {timeframe}: Buy {buy_cnt} | Sell {sell_cnt} | Neutral {neutral_cnt}",
    ]
    if adx is not None:
        trend_note = "тренд есть" if adx >= 25 else ("слабый/боковик" if adx < 18 else "умеренный")
        lines.append(f"ADX: {round(adx, 1)} ({trend_note})")
    if rsi is not None:
        lines.append(f"RSI: {round(rsi, 1)}")
    if atr is not None:
        lines.append(f"ATR ({timeframe}): {round(atr, 5)}")
    if resistance is not None or support is not None:
        lines.append(
            f"Ближайшие уровни: сопротивление {round(resistance,5) if resistance else 'н/д'} | "
            f"поддержка {round(support,5) if support else 'н/д'}"
        )
    if ema20 is not None and ema50 is not None:
        lines.append(f"EMA20: {round(ema20,5)} | EMA50: {round(ema50,5)}")
    if tp is not None and sl is not None:
        lines.append(f"Ориентир по ATR: цель ~{round(tp,5)}, стоп ~{round(sl,5)}")
    lines.append(f"Горизонт: ориентировочно {HORIZON_MAP.get(timeframe, '1–4 часа')}")
    lines.append(f"Сессия (UTC): {get_session_note()}")
    if warnings:
        lines.append("⚠️ Замечания: " + "; ".join(warnings))
    lines.append("\n⚠️ Это технический анализ, а не финансовая рекомендация.")

    add_signal_to_log(symbol, timeframe, verdict, price, tp, sl, confidence)
    return "\n".join(lines)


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


# ------------------ Клавиатуры ------------------

def main_keyboard():
    rows = []
    pair_buttons = [InlineKeyboardButton(p, callback_data=f"pair|{p}") for p in PAIRS]
    for i in range(0, len(pair_buttons), 3):
        rows.append(pair_buttons[i:i + 3])
    tf_row = [InlineKeyboardButton(tf, callback_data=f"tf|{tf}") for tf in TF_BUTTONS]
    rows.append(tf_row)
    rows.append([
        InlineKeyboardButton("🔍 Скан рынка", callback_data="scan"),
        InlineKeyboardButton("📈 Статистика", callback_data="stats"),
    ])
    return InlineKeyboardMarkup(rows)


# ------------------ Обработчики Telegram ------------------

def start_command(update, context):
    context.chat_data["tf"] = DEFAULT_TF
    text = (
        "Привет! Я бот для теханализа валютных пар.\n\n"
        "Команды:\n"
        "/menu — кнопки выбора пары и таймфрейма\n"
        "/signal EURUSD 15m — анализ конкретной пары\n"
        "/scan — поиск сильных сигналов по списку пар\n"
        "/stats — статистика сбывшихся сигналов\n\n"
        "Доступные таймфреймы: 1m, 5m, 15m, 30m, 1h, 2h, 4h, 1d"
    )
    update.message.reply_text(text, reply_markup=main_keyboard())


def menu_command(update, context):
    update.message.reply_text(
        "Выберите пару (сразу запустит анализ) или сначала таймфрейм:",
        reply_markup=main_keyboard(),
    )


def signal_command(update, context):
    if not context.args:
        update.message.reply_text(
            "Укажи валютную пару. Пример: /signal EURUSD 15m",
            reply_markup=main_keyboard(),
        )
        return
    symbol = context.args[0].upper()
    tf = context.args[1].lower() if len(context.args) > 1 else context.chat_data.get("tf", DEFAULT_TF)
    msg = analyze_pair(symbol, tf)
    update.message.reply_text(msg)


def scan_command(update, context):
    tf = context.chat_data.get("tf", DEFAULT_TF)
    update.message.reply_text(f"🔍 Сканирую {len(WATCHLIST)} пар на {tf}...")
    results = []
    for p in WATCHLIST:
        try:
            analysis = get_tv_handler(p, tf).get_analysis()
            s = analysis.summary
            buy_c, sell_c = s.get("BUY", 0), s.get("SELL", 0)
            rec = s.get("RECOMMENDATION", "NEUTRAL")
            conf = int(abs((buy_c - sell_c) / max(buy_c + sell_c + s.get("NEUTRAL", 0), 1) * 100))
            if ("BUY" in rec or "SELL" in rec) and conf >= 25:
                results.append((p, rec, conf))
        except Exception:
            continue
    if not results:
        update.message.reply_text("Сильных сигналов сейчас не найдено (рынок в боковике).")
        return
    results.sort(key=lambda x: x[2], reverse=True)
    lines = [f"🔍 Сильные сигналы ({tf}):"]
    for p, rec, conf in results[:7]:
        lines.append(f"• {p}: {rec} (~{conf}%)")
    lines.append("\nДля подробного разбора нажми /menu и выбери пару.")
    update.message.reply_text("\n".join(lines))


def stats_command(update, context):
    data = [x for x in load_log() if x.get("checked")]
    if not data:
        update.message.reply_text(
            "Пока нет завершённых сигналов для статистики.\n"
            "Бот проверяет сигналы автоматически через время после выдачи."
        )
        return
    wins = sum(1 for x in data if x.get("outcome") == "WIN")
    losses = sum(1 for x in data if x.get("outcome") == "LOSS")
    total = wins + losses
    wr = round(wins / total * 100, 1) if total else 0
    lines = [f"📈 Статистика сигналов (проверено: {total})", f"Винрейт: {wr}% ({wins} WIN / {losses} LOSS)"]
    by_pair = {}
    for x in data:
        p = x["pair"]
        by_pair.setdefault(p, [0, 0])
        if x["outcome"] == "WIN":
            by_pair[p][0] += 1
        else:
            by_pair[p][1] += 1
    for p, (w, l) in sorted(by_pair.items(), key=lambda i: -(i[1][0] + i[1][1]))[:8]:
        lines.append(f"• {p}: {w} WIN / {l} LOSS")
    update.message.reply_text("\n".join(lines))


def button_callback(update, context):
    query = update.callback_query
    query.answer()
    data = query.data or ""

    if data.startswith("tf|"):
        tf = data.split("|", 1)[1]
        context.chat_data["tf"] = tf
        query.edit_message_text(
            f"Таймфрейм выбран: {tf}. Теперь нажми пару или отправь /signal EURUSD {tf}",
            reply_markup=main_keyboard(),
        )
        return

    if data.startswith("pair|"):
        pair = data.split("|", 1)[1]
        tf = context.chat_data.get("tf", DEFAULT_TF)
        query.edit_message_text(f"⏳ Считаю {pair} ({tf})...")
        msg = analyze_pair(pair, tf)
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

    # Фоновая проверка журнала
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
    print("[OK] Расширенный бот слушает команды в Telegram")
