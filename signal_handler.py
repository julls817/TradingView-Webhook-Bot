import config
from telegram.ext import Updater, CommandHandler
from tradingview_ta import TA_Handler, Interval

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


def start_command(update, context):
    text = (
        "Привет! Я бот для сигналов.\n\n"
        "Напиши: /signal EURUSD\n"
        "Или укажи таймфрейм: /signal EURUSD 15m\n"
        "Доступные таймфреймы: 1m, 5m, 15m, 30m, 1h, 2h, 4h, 1d"
    )
    update.message.reply_text(text)


def signal_command(update, context):
    if not context.args:
        update.message.reply_text(
            "Укажи валютную пару. Пример: /signal EURUSD\n"
            "Можно добавить таймфрейм: /signal EURUSD 15m"
        )
        return

    symbol = context.args[0].upper()
    timeframe = context.args[1].lower() if len(context.args) > 1 else "1h"

    if timeframe not in INTERVAL_MAP:
        update.message.reply_text(
            "Неверный таймфрейм. Используй один из: 1m, 5m, 15m, 30m, 1h, 2h, 4h, 1d"
        )
        return

    try:
        handler = TA_Handler(
            symbol=symbol,
            screener="forex",
            exchange="FX_IDC",
            interval=INTERVAL_MAP[timeframe],
        )
        analysis = handler.get_analysis()
        summary = analysis.summary
        indicators = analysis.indicators

        recommendation = summary.get("RECOMMENDATION", "NEUTRAL")
        buy_count = summary.get("BUY", 0)
        sell_count = summary.get("SELL", 0)
        neutral_count = summary.get("NEUTRAL", 0)

        if "BUY" in recommendation:
            direction = "📈 Ожидается движение ВВЕРХ (Buy)"
        elif "SELL" in recommendation:
            direction = "📉 Ожидается движение ВНИЗ (Sell)"
        else:
            direction = "➖ Неопределённость / боковик (Neutral)"

        rsi = indicators.get("RSI")
        close = indicators.get("close")

        lines = [
            f"📊 Анализ {symbol} ({timeframe})",
            f"Цена сейчас: {close if close is not None else 'н/д'}",
            f"Итоговый сигнал: {recommendation}",
            f"{direction}",
            f"Голоса индикаторов: Buy {buy_count} | Sell {sell_count} | Neutral {neutral_count}",
        ]
        if rsi is not None:
            lines.append(f"RSI: {round(rsi, 2)}")
        lines.append("\n⚠️ Это технический анализ, а не финансовая рекомендация.")

        update.message.reply_text("\n".join(lines))

    except Exception as e:
        update.message.reply_text(f"Не удалось получить анализ по {symbol}: {e}")


def start_command_bot():
    if not config.tg_token:
        print("[X] tg_token пуст, команды в Telegram отключены")
        return

    updater = Updater(token=config.tg_token, use_context=True)
    dispatcher = updater.dispatcher
    dispatcher.add_handler(CommandHandler("start", start_command))
    dispatcher.add_handler(CommandHandler("help", start_command))
    dispatcher.add_handler(CommandHandler("signal", signal_command))

    updater.start_polling()
    print("[OK] Бот слушает команды /signal в Telegram")
