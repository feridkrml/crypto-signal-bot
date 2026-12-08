#!/usr/bin/env python3
"""
Crypto Signal Bot
- Scans OKX spot markets
- Sends new signals and TP/SL updates to Telegram
- Syncs open signals and event history to Google Sheets

Required environment variables:
  TELEGRAM_TOKEN
  CHAT_ID
  GOOGLE_SERVICE_ACCOUNT_JSON
  GOOGLE_SHEET_ID
"""

import ccxt
import pandas as pd
import numpy as np
import json
import requests
import os
import warnings
import time
import hashlib
from datetime import datetime, timezone

warnings.filterwarnings("ignore")

# ========== CONFIG ==========
API_TOKEN = os.getenv("TELEGRAM_TOKEN")
CHAT_ID = os.getenv("CHAT_ID")
API_URL = f"https://api.telegram.org/bot{API_TOKEN}" if API_TOKEN else None

COOLDOWN_FILE = "last_sent.json"
COOLDOWN_HOURS = 2
SL_PCT = 2

# Google Sheets
GOOGLE_CREDS_JSON = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")
GOOGLE_SHEET_ID = os.getenv("GOOGLE_SHEET_ID")

if not API_TOKEN or not CHAT_ID:
    raise ValueError("TELEGRAM_TOKEN və CHAT_ID GitHub Secrets-də olmalıdır")

exchange = ccxt.okx({
    "enableRateLimit": True,
    "options": {"defaultType": "spot"},
})


# ========== STATE ==========
def load_state():
    if os.path.exists(COOLDOWN_FILE):
        try:
            with open(COOLDOWN_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            return (
                data.get("cooldowns", {}),
                data.get("signals", []),
                data.get("history", []),
            )
        except Exception as e:
            print(f"State load error: {e}")
    return {}, [], []


def save_state(cooldowns, open_signals, history):
    """Persist state after the Sheets sync attempt, so synced flags are retained."""
    try:
        with open(COOLDOWN_FILE, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "cooldowns": cooldowns,
                    "signals": open_signals,
                    "history": history,
                },
                f,
                ensure_ascii=False,
                indent=2,
            )
    except Exception as e:
        print(f"State save error: {e}")


# ========== GOOGLE SHEETS ==========
def get_gsheet():
    if not GOOGLE_CREDS_JSON or not GOOGLE_SHEET_ID:
        print(
            "Google Sheets bağlı deyil: "
            "GOOGLE_SERVICE_ACCOUNT_JSON və/və ya GOOGLE_SHEET_ID Secret-i çatışmır."
        )
        return None

    try:
        import gspread
        from google.oauth2.service_account import Credentials

        creds_dict = json.loads(GOOGLE_CREDS_JSON)
        credentials = Credentials.from_service_account_info(
            creds_dict,
            scopes=["https://www.googleapis.com/auth/spreadsheets"],
        )
        client = gspread.authorize(credentials)
        return client.open_by_key(GOOGLE_SHEET_ID)
    except Exception as e:
        print(f"Google Sheets connect error: {type(e).__name__}: {e}")
        return None


def get_or_create_worksheet(spreadsheet, title, rows, cols):
    try:
        return spreadsheet.worksheet(title)
    except Exception:
        print(f"'{title}' vərəqi tapılmadı, yaradılır.")
        return spreadsheet.add_worksheet(
            title=title,
            rows=rows,
            cols=cols,
        )


def make_event_id(event):
    """Stable ID prevents duplicate history rows if a workflow is retried."""
    if event.get("event_id"):
        return str(event["event_id"])

    identity = {
        "symbol": event.get("symbol", ""),
        "event": event.get("event", ""),
        "time": event.get("time", ""),
        "price": event.get("price", ""),
        "entry": event.get("entry", ""),
        "sl": event.get("sl", ""),
        "tp1": event.get("tp1", ""),
        "tp2": event.get("tp2", ""),
    }
    raw = json.dumps(identity, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def sync_to_sheet(open_signals, history):
    """
    Updates the live open-signals tab and appends unsynced history events.
    History is marked synced only after Google Sheets confirms the append.
    """
    spreadsheet = get_gsheet()
    if spreadsheet is None:
        return False

    all_ok = True

    # --- OPEN SIGNALS TAB ---
    try:
        ws_open = get_or_create_worksheet(
            spreadsheet, "Açıq Siqnallar", rows=200, cols=10
        )
        open_rows = [[
            "Simvol", "Entry", "SL (-2%)", "TP1 (+3%)", "TP2 (+5%)",
            "Status", "Yazılma vaxtı"
        ]]

        for signal in open_signals:
            open_rows.append([
                signal.get("symbol", ""),
                signal.get("entry", ""),
                signal.get("sl", ""),
                signal.get("tp1", ""),
                signal.get("tp2", ""),
                signal.get("status", "OPEN"),
                signal.get("entry_time", ""),
            ])

        ws_open.clear()
        ws_open.update(
            range_name="A1",
            values=open_rows,
            value_input_option="USER_ENTERED",
        )
        print(f"Google Sheets: Açıq Siqnallar yeniləndi ({len(open_signals)} siqnal).")
    except Exception as e:
        all_ok = False
        print(f"Google Sheets open-signals sync error: {type(e).__name__}: {e}")

    # --- HISTORY TAB ---
    try:
        ws_hist = get_or_create_worksheet(
            spreadsheet, "Tarixçə", rows=2000, cols=10
        )
        headers = [
            "Simvol", "Hadisə", "Qiymət", "Vaxt", "Detallar",
            "Entry", "SL", "TP1", "TP2", "Event ID",
        ]

        # Ensure the header exists and includes the unique event ID column.
        current_header = ws_hist.row_values(1)
        if current_header != headers:
            ws_hist.update(
                range_name="A1:J1",
                values=[headers],
                value_input_option="RAW",
            )

        # Existing event IDs are stored in column J.
        existing_ids = set(ws_hist.col_values(10)[1:])

        rows_to_append = []
        events_to_mark_synced = []

        for event in history:
            event_id = make_event_id(event)
            event["event_id"] = event_id

            if event.get("synced"):
                continue

            # If a previous run appended the row but did not save local state,
            # the ID check prevents appending it a second time.
            if event_id in existing_ids:
                events_to_mark_synced.append(event)
                continue

            rows_to_append.append([
                event.get("symbol", ""),
                event.get("event", ""),
                event.get("price", "") if event.get("price") is not None else "",
                event.get("time", ""),
                event.get("details", ""),
                event.get("entry", ""),
                event.get("sl", ""),
                event.get("tp1", ""),
                event.get("tp2", ""),
                event_id,
            ])
            events_to_mark_synced.append(event)
            existing_ids.add(event_id)

        if rows_to_append:
            ws_hist.append_rows(
                rows_to_append,
                value_input_option="USER_ENTERED",
            )
            print(f"Google Sheets: Tarixçəyə {len(rows_to_append)} yeni hadisə yazıldı.")
        else:
            print("Google Sheets: Tarixçəyə əlavə ediləcək yeni hadisə yoxdur.")

        # Mark synced only after successful append (or if ID was already present).
        for event in events_to_mark_synced:
            event["synced"] = True

    except Exception as e:
        all_ok = False
        print(f"Google Sheets history sync error: {type(e).__name__}: {e}")

    return all_ok


# ========== INDICATORS ==========
def add_indicators(df):
    df = df.copy()
    df["ema_9"] = df["close"].ewm(span=9).mean()
    df["ema_21"] = df["close"].ewm(span=21).mean()
    df["ema_50"] = df["close"].ewm(span=50).mean()
    df["ema_200"] = df["close"].ewm(span=200).mean()

    delta = df["close"].diff()
    gain = delta.where(delta > 0, 0).rolling(14).mean()
    loss = -delta.where(delta < 0, 0).rolling(14).mean()
    rs = gain / loss.replace(0, np.nan)
    df["rsi"] = 100 - (100 / (1 + rs))

    ema12 = df["close"].ewm(span=12).mean()
    ema26 = df["close"].ewm(span=26).mean()
    df["macd"] = ema12 - ema26
    df["macd_signal"] = df["macd"].ewm(span=9).mean()
    df["macd_hist"] = df["macd"] - df["macd_signal"]

    df["bb_mid"] = df["close"].rolling(20).mean()
    df["bb_std"] = df["close"].rolling(20).std()
    df["bb_upper"] = df["bb_mid"] + 2 * df["bb_std"]
    df["bb_lower"] = df["bb_mid"] - 2 * df["bb_std"]
    df["bb_width"] = (df["bb_upper"] - df["bb_lower"]) / df["bb_mid"]
    df["bb_pos"] = (
        (df["close"] - df["bb_lower"]) /
        (df["bb_upper"] - df["bb_lower"])
    )

    df["vol_ma"] = df["volume"].rolling(20).mean()
    df["vol_ratio"] = df["volume"] / df["vol_ma"]

    hl = df["high"] - df["low"]
    hc = (df["high"] - df["close"].shift()).abs()
    lc = (df["low"] - df["close"].shift()).abs()
    tr = pd.concat([hl, hc, lc], axis=1).max(axis=1)
    df["atr"] = tr.rolling(14).mean()

    df["buy_vol"] = np.where(df["close"] > df["open"], df["volume"], 0)
    df["sell_vol"] = np.where(df["close"] < df["open"], df["volume"], 0)
    df["cvd"] = (df["buy_vol"] - df["sell_vol"]).rolling(20).sum()
    return df


def fetch_ohlcv(symbol, timeframe):
    try:
        bars = exchange.fetch_ohlcv(symbol, timeframe=timeframe, limit=100)
        if len(bars) < 50:
            return None
        frame = pd.DataFrame(
            bars,
            columns=["ts", "open", "high", "low", "close", "volume"],
        )
        return add_indicators(frame)
    except Exception as e:
        print(f"OHLCV error {symbol} {timeframe}: {e}")
        return None


def get_candidates():
    try:
        tickers = exchange.fetch_tickers()
        candidates = []
        skip_bases = {
            "USDC", "USDT", "USD", "USDD", "USDP", "FDUSD",
            "TUSD", "PYUSD", "EUR", "GBP", "TRY", "XAUT",
        }
        leveraged_suffixes = ("3L", "3S", "5L", "5S", "BULL", "BEAR", "HEDGE")

        for symbol, ticker in tickers.items():
            if not symbol.endswith("/USDT") or symbol == "BTC/USDT":
                continue
            if not ticker.get("quoteVolume"):
                continue

            base = symbol.replace("/USDT", "")
            if base in skip_bases or base.endswith(leveraged_suffixes):
                continue
            if ticker["quoteVolume"] < 2_000_000:
                continue
            if ticker.get("percentage", 0) > 15:
                continue

            candidates.append({
                "symbol": symbol,
                "volume": ticker["quoteVolume"],
                "last": ticker.get("last"),
            })

        return sorted(
            candidates, key=lambda item: item["volume"], reverse=True
        )[:50]
    except Exception as e:
        print(f"Candidate fetch error: {e}")
        return []


def get_btc_trend():
    try:
        df = fetch_ohlcv("BTC/USDT", "15m")
        if df is None:
            return True
        return bool(df.iloc[-1]["ema_9"] > df.iloc[-1]["ema_21"])
    except Exception as e:
        print(f"BTC trend error: {e}")
        return True


def check_confluence(symbol, df_15m, df_1h, df_4h, btc_bull=True):
    if df_15m is None or df_1h is None or df_4h is None:
        return 0, {}

    l15 = df_15m.iloc[-1]
    l1h = df_1h.iloc[-1]
    l4h = df_4h.iloc[-1]

    score = 0
    details = {}

    trend_1h = l1h["ema_50"] > l1h["ema_200"]
    trend_4h = l4h["ema_50"] > l4h["ema_200"]
    point1 = trend_1h and trend_4h
    score += int(point1)
    details["trend"] = (
        f"Trend:1h{'✅' if trend_1h else '❌'} "
        f"4h{'✅' if trend_4h else '❌'}"
    )

    rsi_ok = 40 < l15["rsi"] < 60
    macd_ok = l15["macd_hist"] > 0
    point2 = rsi_ok and macd_ok
    score += int(point2)
    details["momentum"] = (
        f"Mom:RSI{l15['rsi']:.0f}{'✅' if rsi_ok else '❌'} "
        f"MACD{'✅' if macd_ok else '❌'}"
    )

    bb_squeeze = l15["bb_width"] < 0.07
    bb_position = l15["bb_pos"] < 0.5
    point3 = bb_squeeze and bb_position
    score += int(point3)
    details["bb"] = (
        f"BB:W{l15['bb_width']:.3f}{'✅' if bb_squeeze else '❌'} "
        f"Pos{l15['bb_pos']:.2f}{'✅' if bb_position else '❌'}"
    )

    volume_ok = l15["vol_ratio"] > 1.3
    cvd_ok = l15["cvd"] > 0
    point4 = volume_ok and cvd_ok
    score += int(point4)
    details["volume"] = (
        f"Vol:{l15['vol_ratio']:.2f}x{'✅' if volume_ok else '❌'} "
        f"CVD{'✅' if cvd_ok else '❌'}"
    )

    score += int(btc_bull)
    details["btc"] = f"BTC:{'✅' if btc_bull else '❌'}"
    return score, details


def fetch_current_prices(symbols):
    try:
        tickers = exchange.fetch_tickers(symbols)
        return {
            symbol: ticker["last"]
            for symbol, ticker in tickers.items()
            if ticker.get("last")
        }
    except Exception as e:
        print(f"Current price fetch error: {e}")
        return {}


# ========== TELEGRAM ==========
def send_telegram(message, parse_mode="Markdown"):
    try:
        response = requests.post(
            f"{API_URL}/sendMessage",
            json={
                "chat_id": CHAT_ID,
                "text": message,
                "parse_mode": parse_mode,
            },
            timeout=15,
        )
        if response.status_code != 200:
            print(f"Telegram HTTP error: {response.status_code} {response.text}")
            return False

        result = response.json()
        if not result.get("ok"):
            print(f"Telegram API error: {result}")
            return False
        return True
    except Exception as e:
        print(f"Telegram send error: {e}")
        return False


# ========== MAIN ==========
def main():
    print(f"🔍 Scan: {datetime.now(timezone.utc).isoformat()}")

    cooldowns, open_signals, history = load_state()
    now_ts = time.time()
    now_iso = datetime.now(timezone.utc).isoformat()

    # === 1. Check open signals for TP/SL hits ===
    if open_signals:
        symbols = [signal["symbol"] for signal in open_signals]
        prices = fetch_current_prices(symbols)
        still_open = []

        for signal in open_signals:
            symbol = signal["symbol"]
            current_price = prices.get(symbol)

            if current_price is None:
                still_open.append(signal)
                continue

            entry = float(signal["entry"])
            sl = float(signal["sl"])
            tp1 = float(signal["tp1"])
            tp2 = float(signal["tp2"])
            status = signal.get("status", "OPEN")
            hit = None

            if status == "OPEN":
                if current_price <= sl:
                    hit = "SL"
                elif current_price >= tp2:
                    hit = "TP2"
                elif current_price >= tp1:
                    hit = "TP1"
                    signal["status"] = "TP1"
            elif status == "TP1":
                if current_price <= sl:
                    hit = "SL"
                elif current_price >= tp2:
                    hit = "TP2"

            if hit:
                messages = {
                    "TP1": (
                        f"✅ **TP1 VURULDU**: {symbol}\n"
                        f"Entry: `{entry:.6f}` | TP1: `{tp1:.6f}`\n"
                        f"Cari: `{current_price:.6f}`"
                    ),
                    "TP2": (
                        f"🎯 **TP2 VURULDU**: {symbol}\n"
                        f"Entry: `{entry:.6f}` | TP2: `{tp2:.6f}`\n"
                        f"Cari: `{current_price:.6f}`"
                    ),
                    "SL": (
                        f"🛡 **SL VURULDU**: {symbol}\n"
                        f"Entry: `{entry:.6f}` | SL: `{sl:.6f}`\n"
                        f"Cari: `{current_price:.6f}`"
                    ),
                }
                send_telegram(messages[hit])
                print(f"{hit}: {symbol}")

                history.append({
                    "symbol": symbol,
                    "event": hit,
                    "price": current_price,
                    "time": now_iso,
                    "details": f"Entry {entry:.6f} → {hit}",
                    "entry": entry,
                    "sl": sl,
                    "tp1": tp1,
                    "tp2": tp2,
                    "synced": False,
                })
                # Closed signal is removed from the open list.
                continue

            still_open.append(signal)

        open_signals = still_open

    # === 2. Scan for new signals ===
    btc_bull = get_btc_trend()
    print(f"₿ BTC trend: {'bullish ✅' if btc_bull else 'bearish ❌'}")

    candidates = get_candidates()
    signals_sent = 0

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
