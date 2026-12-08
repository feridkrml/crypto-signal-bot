
    for candidate in candidates:
        symbol = candidate["symbol"]

        if (
            symbol in cooldowns
            and now_ts - cooldowns[symbol] < COOLDOWN_HOURS * 3600
        ):
            print(f"  {symbol} skip (cooldown)")
            continue

        if any(signal["symbol"] == symbol for signal in open_signals):
            print(f"  {symbol} skip (already open)")
            continue

        df_15m = fetch_ohlcv(symbol, "15m")
        df_1h = fetch_ohlcv(symbol, "1h")
        df_4h = fetch_ohlcv(symbol, "4h")

        score, details = check_confluence(
            symbol, df_15m, df_1h, df_4h, btc_bull
        )
        detail_text = "\n".join(details.values())

        print(f"  {symbol} | Score: {score}/5")
        for line in details.values():
            print(f"      {line}")

        if score >= 3:
            entry = float(df_15m.iloc[-1]["close"])
            sl = entry * (1 - SL_PCT / 100)
            tp1 = entry * 1.03
            tp2 = entry * 1.05

            message = (
                f"🚀 **SİQNAL**: {symbol} (Score: {score}/5)\n"
                f"💰 **Entry**: `{entry:.6f}`\n"
                f"🛡 **SL**: `{sl:.6f}` (-{SL_PCT}%)\n"
                f"🎯 **TP1**: `{tp1:.6f}` (+3%)\n"
                f"🎯 **TP2**: `{tp2:.6f}` (+5%)\n\n"
                f"📊 **Detallar:**\n{detail_text}"
            )

            if send_telegram(message):
                signals_sent += 1
                cooldowns[symbol] = now_ts

                open_signals.append({
                    "symbol": symbol,
                    "entry": entry,
                    "sl": sl,
                    "tp1": tp1,
                    "tp2": tp2,
                    "status": "OPEN",
                    "entry_time": now_iso,
                })

                history.append({
                    "symbol": symbol,
                    "event": "SİQNAL",
                    "price": entry,
                    "time": now_iso,
                    "details": (
                        f"SL {sl:.6f}, TP1 {tp1:.6f}, TP2 {tp2:.6f}"
                    ),
                    "entry": entry,
                    "sl": sl,
                    "tp1": tp1,
                    "tp2": tp2,
                    "synced": False,
                })
                print(f"✅ Telegram-a göndərildi: {symbol}")

    # Sync first, then save state so successful 'synced' flags persist.
    sheet_ok = sync_to_sheet(open_signals, history)
    save_state(cooldowns, open_signals, history)

    print(
        f"🏁 Bitdi. {signals_sent} yeni siqnal. "
        f"Açıq: {len(open_signals)}. "
        f"Google Sheets: {'OK' if sheet_ok else 'problem/yoxlanmalıdır'}"
    )


if __name__ == "__main__":
    main()
