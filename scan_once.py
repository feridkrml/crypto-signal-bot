#!/usr/bin/env python3
"""
Crypto Signal Bot
- Scans Binance Spot for new USDT signals.
- Continues monitoring legacy signals on OKX; new signals are monitored on Binance.
- Sends new signals and TP/SL updates to Telegram.
- Syncs open signals and event history to Google Sheets.

Required environment variables:
  TELEGRAM_TOKEN, CHAT_ID, GOOGLE_SERVICE_ACCOUNT_JSON, GOOGLE_SHEET_ID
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
import traceback
import math
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

warnings.filterwarnings("ignore")

TELEGRAM_OFFSET = 0
LAST_SCAN_AT = ""
BAKU_TZ = ZoneInfo("Asia/Baku")

API_TOKEN = os.getenv("TELEGRAM_TOKEN")
CHAT_ID = os.getenv("CHAT_ID")
API_URL = f"https://api.telegram.org/bot{API_TOKEN}" if API_TOKEN else None
COOLDOWN_FILE = "last_sent.json"
COOLDOWN_HOURS = 2
SL_PCT = 2
GOOGLE_CREDS_JSON = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")
GOOGLE_SHEET_ID = os.getenv("GOOGLE_SHEET_ID")

if not API_TOKEN or not CHAT_ID:
    raise ValueError("TELEGRAM_TOKEN və CHAT_ID GitHub Secrets-də olmalıdır")

# New market scans use Binance Spot. Legacy signals without an exchange field
# continue to use OKX for candle monitoring and /open price lookup.
okx_exchange = ccxt.okx({
    "enableRateLimit": True,
    "options": {"defaultType": "spot"},
})
binance_exchange = ccxt.binance({
    "enableRateLimit": True,
    "options": {"defaultType": "spot"},
})
exchange = binance_exchange


def format_baku_time(value):
    if not value:
        return "Məlumat yoxdur"
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(BAKU_TZ).strftime("%d.%m.%Y %H:%M:%S")
    except (TypeError, ValueError, OverflowError):
        return str(value)


def format_price(value):
    if value is None:
        return ""
    try:
        number = float(value)
        if not math.isfinite(number):
            return str(value)
        if number == 0:
            return "0"
        decimals = max(6, min(18, int(-math.floor(math.log10(abs(number)))) + 6))
        return f"{number:.{decimals}f}".rstrip("0").rstrip(".")
    except (TypeError, ValueError, OverflowError):
        return str(value)


# ---------------- STATE ----------------
def load_state():
    global TELEGRAM_OFFSET, LAST_SCAN_AT
    if os.path.exists(COOLDOWN_FILE):
        try:
            with open(COOLDOWN_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            TELEGRAM_OFFSET = int(data.get("telegram_offset", 0) or 0)
            LAST_SCAN_AT = str(data.get("last_scan_at", "") or "")
            return data.get("cooldowns", {}), data.get("signals", []), data.get("history", [])
        except Exception as e:
            print(f"State load error: {type(e).__name__}: {e!r}")
            traceback.print_exc()
    return {}, [], []


def save_state(cooldowns, open_signals, history):
    try:
        with open(COOLDOWN_FILE, "w", encoding="utf-8") as f:
            json.dump({
                "cooldowns": cooldowns,
                "signals": open_signals,
                "history": history,
                "telegram_offset": TELEGRAM_OFFSET,
                "last_scan_at": LAST_SCAN_AT,
            }, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"State save error: {type(e).__name__}: {e!r}")
        traceback.print_exc()


def number_key(value):
    try:
        return format(float(value), ".12g")
    except (TypeError, ValueError):
        return str(value or "")


def make_signal_id(signal):
    if signal.get("signal_id"):
        return str(signal["signal_id"])
    raw = "|".join([
        str(signal.get("symbol", "")),
        str(signal.get("entry_time") or signal.get("time") or "legacy"),
        number_key(signal.get("entry")),
    ])
    return "SIG-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def migrate_signal_ids(open_signals, history):
    latest = {}
    for event in history:
        key = (str(event.get("symbol", "")), number_key(event.get("entry")))
        if event.get("signal_id"):
            sid = str(event["signal_id"])
        elif event.get("event") == "SİQNAL":
            sid = make_signal_id({
                "symbol": event.get("symbol"), "entry": event.get("entry"),
                "entry_time": event.get("time"),
            })
        else:
            sid = latest.get(key) or make_signal_id({
                "symbol": event.get("symbol"), "entry": event.get("entry")
            })
        event["signal_id"] = sid
        latest[key] = sid
    for signal in open_signals:
        signal["signal_id"] = make_signal_id(signal)
    return open_signals, history


def make_event_id(event):
    fields = ("symbol", "event", "time", "price", "entry", "sl", "tp1", "tp2")
    raw = json.dumps({k: event.get(k, "") for k in fields},
                     sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def add_signal_event(history, signal, event_name, price, event_time, details=""):
    history.append({
        "signal_id": signal["signal_id"],
        "symbol": signal.get("symbol", ""),
        "event": event_name,
        "price": price,
        "time": event_time,
        "details": details or f"Entry {format_price(signal.get('entry'))} -> {event_name}",
        "entry": signal.get("entry"), "sl": signal.get("sl"),
        "tp1": signal.get("tp1"), "tp2": signal.get("tp2"),
    })


# ---------------- GOOGLE SHEETS ----------------
def get_gsheet():
    if not GOOGLE_CREDS_JSON or not GOOGLE_SHEET_ID:
        print("Google Sheets bağlı deyil: Secret-lər çatışmır.")
        return None
    try:
        import gspread
        from google.oauth2.service_account import Credentials
        creds = Credentials.from_service_account_info(
            json.loads(GOOGLE_CREDS_JSON),
            scopes=[
                "https://www.googleapis.com/auth/spreadsheets",
                "https://www.googleapis.com/auth/drive",
            ],
        )
        client = gspread.authorize(creds)
        sheet = client.open_by_key(GOOGLE_SHEET_ID)
        print("Google Sheets: bağlantı yaradıldı.")
        return sheet
    except Exception as e:
        print(f"Google Sheets connect error: {type(e).__name__}: {e!r}")
        traceback.print_exc()
        return None


def get_or_create_worksheet(spreadsheet, title, rows, cols):
    try:
        return spreadsheet.worksheet(title)
    except Exception:
        return spreadsheet.add_worksheet(title=title, rows=rows, cols=cols)


def import_legacy_sheet_history(worksheet, history):
    try:
        values = worksheet.get_all_values()
    except Exception:
        return
    if not values:
        return
    headers = values[0]
    if "Hadisə" not in headers or "Simvol" not in headers:
        return
    pos = {name: i for i, name in enumerate(headers)}
    known = {make_event_id(e) for e in history}
    imported = []
    for row in values[1:]:
        def cell(name):
            i = pos.get(name)
            return row[i] if i is not None and i < len(row) else ""
        event = {
            "symbol": cell("Simvol"), "event": cell("Hadisə"),
            "price": cell("Qiymət"), "time": cell("Vaxt"),
            "details": cell("Detallar"), "entry": cell("Entry"),
            "sl": cell("SL"), "tp1": cell("TP1"), "tp2": cell("TP2"),
            "event_id": cell("Event ID"),
        }
        if not event["symbol"] or not event["event"]:
            continue
        eid = make_event_id(event)
        if eid not in known:
            event["event_id"] = eid
            imported.append(event)
            known.add(eid)
    if imported:
        history.extend(imported)
        history.sort(key=lambda x: str(x.get("time", "")))
        print(f"Google Sheets: {len(imported)} köhnə hadisə bərpa edildi.")


def build_history_rows(open_signals, history):
    migrate_signal_ids(open_signals, history)
    grouped = {}
    for event in history:
        sid = event["signal_id"]
        row = grouped.setdefault(sid, {
            "id": sid, "symbol": event.get("symbol", ""),
            "entry": event.get("entry", ""), "signal_time": "",
            "sl": event.get("sl", ""), "sl_time": "",
            "tp1": event.get("tp1", ""), "tp1_time": "",
            "tp2": event.get("tp2", ""), "tp2_time": "",
            "status": "", "last_event": "", "last_price": "",
            "last_time": "", "details": "",
        })
        for field in ("symbol", "entry", "sl", "tp1", "tp2"):
            if event.get(field) not in (None, ""):
                row[field] = event[field]
        name = str(event.get("event", "")).upper()
        t = event.get("time", "")
        if name == "SİQNAL":
            row["signal_time"] = t or row["signal_time"]
            row["status"] = "OPEN"
        elif name == "TP1":
            row["tp1_time"] = row["tp1_time"] or t
            row["status"] = "TP1"
        elif name == "TP2":
            row["tp2_time"] = t or row["tp2_time"]
            row["status"] = "TP2"
        elif name == "SL":
            row["sl_time"] = t or row["sl_time"]
            row["status"] = "SL"
        if name:
            row.update({
                "last_event": name, "last_price": event.get("price", ""),
                "last_time": t, "details": event.get("details", ""),
            })

    for signal in open_signals:
        sid = signal["signal_id"]
        row = grouped.setdefault(sid, {
            "id": sid, "symbol": signal.get("symbol", ""),
            "entry": signal.get("entry", ""), "signal_time": "",
            "sl": signal.get("sl", ""), "sl_time": "",
            "tp1": signal.get("tp1", ""), "tp1_time": "",
            "tp2": signal.get("tp2", ""), "tp2_time": "",
            "status": "", "last_event": "", "last_price": "",
            "last_time": "", "details": "",
        })
        for field in ("symbol", "entry", "sl", "tp1", "tp2"):
            row[field] = signal.get(field, row[field])
        row["signal_time"] = signal.get("entry_time", row["signal_time"])
        for field in ("tp1_time", "tp2_time", "sl_time", "status"):
            row[field] = signal.get(field, row.get(field, ""))
        if signal.get("tp1_time") and not row["last_event"]:
            row["last_event"], row["last_time"] = "TP1", signal["tp1_time"]
    return sorted(grouped.values(), key=lambda x: x.get("signal_time") or "")


def sync_to_sheet(open_signals, history):
    spreadsheet = get_gsheet()
    if spreadsheet is None:
        return False
    all_ok = True
    migrate_signal_ids(open_signals, history)

    try:
        headers = [
            "ID", "Simvol", "Entry", "Siqnal vaxtı", "SL qiyməti",
            "TP1 qiyməti", "TP2 qiyməti", "Status", "TP1 vaxtı",
        ]
        ws = get_or_create_worksheet(
            spreadsheet, "Açıq Siqnallar", max(200, len(open_signals) + 1), len(headers)
        )
        ws.resize(rows=max(200, len(open_signals) + 1), cols=len(headers))
        rows = [headers]
        for s in open_signals:
            rows.append([
                s.get("signal_id", ""), s.get("symbol", ""),
                format_price(s.get("entry")), format_baku_time(s.get("entry_time")),
                format_price(s.get("sl")), format_price(s.get("tp1")),
                format_price(s.get("tp2")), s.get("status", "OPEN"),
                format_baku_time(s.get("tp1_time")),
            ])
        ws.clear()
        ws.update(range_name="A1", values=rows, value_input_option="RAW")
        print(f"Google Sheets: Açıq Siqnallar yeniləndi ({len(open_signals)}).")
    except Exception as e:
        all_ok = False
        print(f"Google Sheets open sync error: {type(e).__name__}: {e!r}")
        traceback.print_exc()

    try:
        headers = [
            "ID", "Simvol", "Entry", "Siqnal vaxtı", "SL qiyməti", "SL vaxtı",
            "TP1 qiyməti", "TP1 vaxtı", "TP2 qiyməti", "TP2 vaxtı", "Status",
            "Son hadisə", "Son hadisə qiyməti", "Son hadisə vaxtı", "Detallar",
        ]
        ws = get_or_create_worksheet(spreadsheet, "Tarixçə", 2000, len(headers))
        import_legacy_sheet_history(ws, history)
        rows = [headers]
        for item in build_history_rows(open_signals, history):
            rows.append([
                item.get("id", ""), item.get("symbol", ""),
                format_price(item.get("entry")), format_baku_time(item.get("signal_time")),
                format_price(item.get("sl")), format_baku_time(item.get("sl_time")),
                format_price(item.get("tp1")), format_baku_time(item.get("tp1_time")),
                format_price(item.get("tp2")), format_baku_time(item.get("tp2_time")),
                item.get("status", ""), item.get("last_event", ""),
                format_price(item.get("last_price")), format_baku_time(item.get("last_time")),
                item.get("details", ""),
            ])
        ws.resize(rows=max(2000, len(rows) + 1), cols=len(headers))
        ws.clear()
        ws.update(range_name="A1", values=rows, value_input_option="RAW")
        print(f"Google Sheets: Tarixçə yeniləndi ({len(rows) - 1} siqnal).")
    except Exception as e:
        all_ok = False
        print(f"Google Sheets history sync error: {type(e).__name__}: {e!r}")
        traceback.print_exc()
    return all_ok


# ---------------- INDICATORS / MARKET DATA ----------------
def add_indicators(df):
    df = df.copy()
    for span in (9, 21, 50, 200):
        df[f"ema_{span}"] = df["close"].ewm(span=span).mean()
    delta = df["close"].diff()
    gain = delta.where(delta > 0, 0).rolling(14).mean()
    loss = -delta.where(delta < 0, 0).rolling(14).mean()
    rs = gain / loss.replace(0, np.nan)
    df["rsi"] = 100 - (100 / (1 + rs))
    ema12, ema26 = df["close"].ewm(span=12).mean(), df["close"].ewm(span=26).mean()
    df["macd"] = ema12 - ema26
    df["macd_signal"] = df["macd"].ewm(span=9).mean()
    df["macd_hist"] = df["macd"] - df["macd_signal"]
    df["bb_mid"] = df["close"].rolling(20).mean()
    df["bb_std"] = df["close"].rolling(20).std()
    df["bb_upper"] = df["bb_mid"] + 2 * df["bb_std"]
    df["bb_lower"] = df["bb_mid"] - 2 * df["bb_std"]
    df["bb_width"] = (df["bb_upper"] - df["bb_lower"]) / df["bb_mid"]
    df["bb_pos"] = (df["close"] - df["bb_lower"]) / (df["bb_upper"] - df["bb_lower"])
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
        return add_indicators(pd.DataFrame(
            bars, columns=["ts", "open", "high", "low", "close", "volume"]
        ))
    except Exception as e:
        print(f"OHLCV error {symbol} {timeframe}: {type(e).__name__}: {e}")
        return None


def get_candidates():
    try:
        tickers = exchange.fetch_tickers()
        candidates = []
        skip_bases = {
            "USDC", "USDT", "USDG", "USD", "USDD", "USDP", "FDUSD",
            "TUSD", "PYUSD", "EUR", "GBP", "TRY", "XAUT",
        }
        leveraged_suffixes = ("3L", "3S", "5L", "5S", "BULL", "BEAR", "HEDGE")
        for symbol, ticker in tickers.items():
            if not symbol.endswith("/USDT") or symbol == "BTC/USDT":
                continue
            volume = ticker.get("quoteVolume")
            if volume is None:
                continue
            base = symbol[:-5]
            if base in skip_bases or base.endswith(leveraged_suffixes):
                continue
            if volume < 2_000_000 or (ticker.get("percentage") or 0) > 15:
                continue
            candidates.append({
                "symbol": symbol, "volume": volume, "last": ticker.get("last")
            })
        return sorted(candidates, key=lambda x: x["volume"], reverse=True)[:50]
    except Exception as e:
        print(f"Candidate fetch error: {type(e).__name__}: {e}")
        return []


def get_btc_trend():
    try:
        df = fetch_ohlcv("BTC/USDT", "15m")
        if df is None:
            return True
        return bool(df.iloc[-1]["ema_9"] > df.iloc[-1]["ema_21"])
    except Exception as e:
        print(f"BTC trend error: {type(e).__name__}: {e}")
        return True


def check_confluence(symbol, df_15m, df_1h, df_4h, btc_bull=True):
    if df_15m is None or df_1h is None or df_4h is None:
        return 0, {}
    l15, l1h, l4h = df_15m.iloc[-1], df_1h.iloc[-1], df_4h.iloc[-1]
    score, details = 0, {}
    trend_1h = l1h["ema_50"] > l1h["ema_200"]
    trend_4h = l4h["ema_50"] > l4h["ema_200"]
    score += int(trend_1h and trend_4h)
    details["trend"] = f"Trend:1h{'✅' if trend_1h else '❌'} 4h{'✅' if trend_4h else '❌'}"
    rsi_ok, macd_ok = 40 < l15["rsi"] < 60, l15["macd_hist"] > 0
    score += int(rsi_ok and macd_ok)
    details["momentum"] = (
        f"Mom:RSI{l15['rsi']:.0f}{'✅' if rsi_ok else '❌'} "
        f"MACD{'✅' if macd_ok else '❌'}"
    )
    squeeze, position = l15["bb_width"] < 0.07, l15["bb_pos"] < 0.5
    score += int(squeeze and position)
    details["bb"] = (
        f"BB:W{l15['bb_width']:.3f}{'✅' if squeeze else '❌'} "
        f"Pos{l15['bb_pos']:.2f}{'✅' if position else '❌'}"
    )
    vol_ok, cvd_ok = l15["vol_ratio"] > 1.3, l15["cvd"] > 0
    score += int(vol_ok and cvd_ok)
    details["volume"] = (
        f"Vol:{l15['vol_ratio']:.2f}x{'✅' if vol_ok else '❌'} "
        f"CVD{'✅' if cvd_ok else '❌'}"
    )
    score += int(btc_bull)
    details["btc"] = f"BTC:{'✅' if btc_bull else '❌'}"
    return score, details


def fetch_current_prices_for_signals(signals):
    """Fetch prices from the same exchange that owns each signal."""
    grouped = {"binance": set(), "okx": set()}
    for signal in signals:
        symbol = signal.get("symbol")
        if symbol:
            venue = "binance" if signal.get("exchange") == "binance" else "okx"
            grouped[venue].add(symbol)
    prices = {}
    for venue, symbols in grouped.items():
        if not symbols:
            continue
        client = binance_exchange if venue == "binance" else okx_exchange
        try:
            tickers = client.fetch_tickers(list(symbols))
            for symbol, ticker in tickers.items():
                if ticker.get("last") is not None:
                    prices[symbol] = float(ticker["last"])
        except Exception as e:
            print(f"{venue} current price error: {type(e).__name__}: {e}")
    return prices


def parse_iso_ms(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return int(parsed.timestamp() * 1000)
    except Exception:
        return None


def fetch_signal_candles(signal, now_ms):
    """Legacy signals (no exchange field) are monitored on OKX."""
    symbol = signal["symbol"]
    client = binance_exchange if signal.get("exchange") == "binance" else okx_exchange
    since = signal.get("last_checked_ms")
    if since is None:
        since = parse_iso_ms(signal.get("entry_time"))
        if since is None:
            since = now_ms - 90 * 60 * 1000
        since = int(since)
    try:
        bars = client.fetch_ohlcv(symbol, timeframe="1m", since=int(since), limit=100)
        return [bar for bar in bars if int(bar[0]) + 60_000 <= now_ms]
    except Exception as e:
        print(f"Signal candle fetch error {symbol}: {type(e).__name__}: {e}")
        return None


# ---------------- TELEGRAM ----------------
def send_telegram(message, parse_mode="Markdown"):
    try:
        response = requests.post(
            f"{API_URL}/sendMessage",
            json={"chat_id": CHAT_ID, "text": message, "parse_mode": parse_mode},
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
        print(f"Telegram send error: {type(e).__name__}: {e}")
        return False


def telegram_api(method, payload=None, timeout=15):
    try:
        response = requests.post(
            f"{API_URL}/{method}", json=payload or {}, timeout=timeout
        )
        response.raise_for_status()
        data = response.json()
        if not data.get("ok"):
            print(f"Telegram {method} API error: {data}")
            return None
        return data.get("result")
    except Exception as e:
        print(f"Telegram {method} error: {type(e).__name__}: {e}")
        return None


def command_help_text():
    return (
        "🤖 *Crypto Signal Bot komandaları*\n\n"
        "/scan – skanı başladır\n"
        "/stats – ümumi TP/SL statistikası\n"
        "/status – botun son işləmə vaxtı və aktiv siqnallar\n"
        "/open – açıq siqnallar\n"
        "/history – son nəticələr\n"
        "/help – komandaların siyahısı\n\n"
        "Komandalar növbəti GitHub Actions işə düşəndə yoxlanılır."
    )


def format_open_signals(open_signals, current_prices=None):
    if not open_signals:
        return "Hazırda açıq siqnal yoxdur."
    current_prices = current_prices or {}
    lines = ["📂 *Açıq siqnallar*"]
    for sig in open_signals[:20]:
        symbol = sig.get("symbol", "?")
        entry = float(sig.get("entry") or 0)
        current = current_prices.get(symbol)
        if current is not None and entry > 0:
            difference = current - entry
            pct = difference / entry * 100
            sign = "+" if difference >= 0 else ""
            current_text = format_price(current)
            change_text = f"{sign}{format_price(difference)} ({sign}{pct:.2f}%)"
        else:
            current_text, change_text = "Qiymət alınmadı", "Məlumat yoxdur"
        lines.append(
            f"\n*{symbol}* — *{sig.get('status', 'OPEN')}*\n"
            f"Cari qiymət: `{current_text}`\n"
            f"Entry: `{format_price(entry)}` | Fərq: `{change_text}`\n"
            f"SL: `{format_price(sig.get('sl'))}`\n"
            f"TP1: `{format_price(sig.get('tp1'))}` | TP2: `{format_price(sig.get('tp2'))}`"
        )
    if len(open_signals) > 20:
        lines.append(f"\n... və daha {len(open_signals)-20} siqnal")
    return "".join(lines)


def format_stats(history, open_signals):
    counts = {"SİQNAL": 0, "TP1": 0, "TP2": 0, "SL": 0}
    for event in history:
        name = str(event.get("event", "")).upper()
        if name in counts:
            counts[name] += 1
    resolved = counts["TP2"] + counts["SL"]
    win_rate = counts["TP2"] / resolved * 100 if resolved else None
    rate_text = f"{win_rate:.1f}%" if win_rate is not None else "Hələ kifayət qədər nəticə yoxdur"
    return (
        "📊 *Bot statistikası*\n\n"
        f"Yaradılmış siqnallar: *{counts['SİQNAL']}*\n"
        f"TP1: *{counts['TP1']}*\nTP2: *{counts['TP2']}*\nSL: *{counts['SL']}*\n"
        f"Aktiv siqnallar: *{len(open_signals)}*\n"
        f"TP2/SL nəticələri üzrə TP2 faizi: *{rate_text}*"
    )


def format_history(history, limit=10):
    if not history:
        return "Tarixçədə hələ hadisə yoxdur."
    labels = {"SİQNAL": "🚀 Siqnal", "TP1": "✅ TP1", "TP2": "🎯 TP2", "SL": "🛡 SL"}
    lines = ["🧾 *Son hadisələr*"]
    for event in history[-limit:][::-1]:
        name = str(event.get("event", "")).upper()
        lines.append(
            f"\n{labels.get(name, name)} — *{event.get('symbol','?')}* "
            f"| `{format_price(event.get('price'))}` | {format_baku_time(event.get('time'))}"
        )
    return "".join(lines)


def process_telegram_commands(open_signals, history):
    global TELEGRAM_OFFSET
    updates = telegram_api(
        "getUpdates",
        {"offset": TELEGRAM_OFFSET + 1, "timeout": 0, "allowed_updates": ["message"]},
    )
    if not isinstance(updates, list):
        return
    for update in updates:
        try:
            TELEGRAM_OFFSET = max(TELEGRAM_OFFSET, int(update.get("update_id", 0)))
            message = update.get("message") or {}
            chat = message.get("chat") or {}
            if str(chat.get("id", "")) != str(CHAT_ID):
                continue
            text = str(message.get("text", "")).strip()
            if not text.startswith("/"):
                continue
            command = text.split()[0].split("@", 1)[0].lower()
            if command == "/start":
                telegram_api("setMyCommands", {"commands": [
                    {"command": "scan", "description": "Bazar skanını başladır"},
                    {"command": "stats", "description": "TP/SL statistikası"},
                    {"command": "status", "description": "Botun vəziyyəti"},
                    {"command": "open", "description": "Açıq siqnallar"},
                    {"command": "history", "description": "Son hadisələr"},
                    {"command": "help", "description": "Komandaların siyahısı"},
                ]})
                reply = command_help_text()
            elif command == "/help":
                reply = command_help_text()
            elif command == "/scan":
                reply = "🔎 Komanda qəbul edildi. Bu workflow işə düşən kimi bazar skanı aparılır."
            elif command == "/status":
                reply = (
                    "🟢 *Bot statusu*\n"
                    f"Son skan: `{format_baku_time(LAST_SCAN_AT)}`\n"
                    f"Açıq siqnallar: *{len(open_signals)}*\n"
                    "Yeni siqnallar: Binance Spot | Köhnə siqnallar: OKX"
                )
            elif command == "/open":
                prices = fetch_current_prices_for_signals(open_signals)
                reply = format_open_signals(open_signals, prices)
            elif command == "/stats":
                reply = format_stats(history, open_signals)
            elif command == "/history":
                reply = format_history(history)
            else:
                reply = "Komanda tanınmadı. /help yaz."
            send_telegram(reply)
        except Exception as e:
            print(f"Telegram command processing error: {type(e).__name__}: {e}")


# ---------------- MAIN ----------------
def main():
    global LAST_SCAN_AT
    print(f"🔍 Scan: {format_baku_time(datetime.now(timezone.utc).isoformat())} (Bakı)")

    cooldowns, open_signals, history = load_state()

    # Remove USDG/USDT from the active monitoring list, but keep its history.
    open_signals = [s for s in open_signals if s.get("symbol") != "USDG/USDT"]

    migrate_signal_ids(open_signals, history)
    now_ts = time.time()
    now_iso = datetime.now(timezone.utc).isoformat()

    # Refresh existing signals using their original exchange.
    if open_signals:
        still_open = []
        now_ms = int(time.time() * 1000)
        for signal in open_signals:
            symbol = signal["symbol"]
            signal.setdefault("signal_id", make_signal_id(signal))
            entry = float(signal["entry"])
            sl = float(signal["sl"])
            tp1 = float(signal["tp1"])
            tp2 = float(signal["tp2"])
            status = signal.get("status", "OPEN")
            candles = fetch_signal_candles(signal, now_ms)
            if candles is None:
                still_open.append(signal)
                continue

            for candle in candles:
                candle_ts, _, candle_high, candle_low, _, _ = candle
                candle_time = datetime.fromtimestamp(
                    candle_ts / 1000, tz=timezone.utc
                ).isoformat()

                # Conservative assumption when SL and TP are both touched in one candle.
                if float(candle_low) <= sl:
                    add_signal_event(
                        history, signal, "SL", sl, candle_time,
                        "1m şamında SL toxunub; eyni şamda TP də toxunubsa SL konservativ üstün tutulub."
                    )
                    signal["status"] = "SL"
                    signal["sl_time"] = candle_time
                    send_telegram(
                        f"🛡 *SL VURULDU*: {symbol}\n"
                        f"Entry: `{format_price(entry)}` | SL: `{format_price(sl)}`\n"
                        f"1m minimum: `{format_price(candle_low)}`\n"
                        f"Vaxt: `{format_baku_time(candle_time)}`"
                    )
                    status = "SL"
                    break

                if status == "OPEN" and float(candle_high) >= tp1:
                    add_signal_event(history, signal, "TP1", tp1, candle_time)
                    signal["status"] = "TP1"
                    signal["tp1_time"] = candle_time
                    send_telegram(
                        f"✅ *TP1 VURULDU*: {symbol}\n"
                        f"Entry: `{format_price(entry)}` | TP1: `{format_price(tp1)}`\n"
                        f"1m maksimum: `{format_price(candle_high)}`\n"
                        f"Vaxt: `{format_baku_time(candle_time)}`"
                    )
                    status = "TP1"

                if status == "TP1" and float(candle_high) >= tp2:
                    add_signal_event(history, signal, "TP2", tp2, candle_time)
                    signal["status"] = "TP2"
                    signal["tp2_time"] = candle_time
                    send_telegram(
                        f"🎯 *TP2 VURULDU*: {symbol}\n"
                        f"Entry: `{format_price(entry)}` | TP2: `{format_price(tp2)}`\n"
                        f"1m maksimum: `{format_price(candle_high)}`\n"
                        f"Vaxt: `{format_baku_time(candle_time)}`"
                    )
                    status = "TP2"
                    break

            if candles:
                signal["last_checked_ms"] = int(candles[-1][0]) + 60_000
            if signal.get("status") not in ("SL", "TP2"):
                still_open.append(signal)
        open_signals = still_open

    # Commands use updated signal states.
    process_telegram_commands(open_signals, history)

    # New signal discovery and indicators use Binance Spot.
    btc_bull = get_btc_trend()
    print(f"₿ BTC trend (Binance): {'bullish ✅' if btc_bull else 'bearish ❌'}")
    candidates = get_candidates()
    signals_sent = 0

    for candidate in candidates:
        symbol = candidate["symbol"]
        if symbol in cooldowns and now_ts - cooldowns[symbol] < COOLDOWN_HOURS * 3600:
            print(f"  {symbol} skip (cooldown)")
            continue
        if any(s.get("symbol") == symbol for s in open_signals):
            print(f"  {symbol} skip (already open)")
            continue

        df_15m = fetch_ohlcv(symbol, "15m")
        df_1h = fetch_ohlcv(symbol, "1h")
        df_4h = fetch_ohlcv(symbol, "4h")
        score, details = check_confluence(symbol, df_15m, df_1h, df_4h, btc_bull)
        detail_text = "\n".join(details.values())
        print(f"  {symbol} | Score: {score}/5")
        for line in details.values():
            print(f"      {line}")

        if score >= 3:
            entry = float(df_15m.iloc[-1]["close"])
            sl = entry * (1 - SL_PCT / 100)
            tp1, tp2 = entry * 1.03, entry * 1.05
            message = (
                f"🚀 **SİQNAL**: {symbol} (Score: {score}/5)\n"
                f"💰 **Entry**: `{format_price(entry)}`\n"
                f"🛡 **SL**: `{format_price(sl)}` (-{SL_PCT}%)\n"
                f"🎯 **TP1**: `{format_price(tp1)}` (+3%)\n"
                f"🎯 **TP2**: `{format_price(tp2)}` (+5%)\n\n"
                f"📊 **Detallar:**\n{detail_text}"
            )
            if send_telegram(message):
                signals_sent += 1
                cooldowns[symbol] = now_ts
                new_signal = {
                    "symbol": symbol, "entry": entry, "sl": sl,
                    "tp1": tp1, "tp2": tp2, "status": "OPEN",
                    "entry_time": now_iso, "exchange": "binance",
                }
                new_signal["signal_id"] = make_signal_id(new_signal)
                open_signals.append(new_signal)
                history.append({
                    "signal_id": new_signal["signal_id"],
                    "symbol": symbol, "event": "SİQNAL", "price": entry,
                    "time": now_iso,
                    "details": (
                        f"SL {format_price(sl)}, TP1 {format_price(tp1)}, "
                        f"TP2 {format_price(tp2)}"
                    ),
                    "entry": entry, "sl": sl, "tp1": tp1, "tp2": tp2,
                })
                print(f"✅ Telegram-a göndərildi: {symbol}")

    LAST_SCAN_AT = datetime.now(timezone.utc).isoformat()
    sheet_ok = sync_to_sheet(open_signals, history)
    save_state(cooldowns, open_signals, history)
    print(
        f"🏁 Bitdi. {signals_sent} yeni siqnal. Açıq: {len(open_signals)}. "
        f"Google Sheets: {'OK' if sheet_ok else 'problem/yoxlanmalıdır'}"
    )


if __name__ == "__main__":
    main()
