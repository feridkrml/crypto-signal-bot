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
import traceback
import math
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

warnings.filterwarnings("ignore")

TELEGRAM_OFFSET = 0
LAST_SCAN_AT = ""
BAKU_TZ = ZoneInfo("Asia/Baku")


def format_baku_time(value):
    """Render UTC/ISO timestamps in Azerbaijan local time; keep stored values UTC."""
    if not value:
        return "Məlumat yoxdur"
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(BAKU_TZ).strftime("%d.%m.%Y %H:%M:%S")
    except (TypeError, ValueError, OverflowError):
        return str(value)

# ========== CONFIG ==========
API_TOKEN = os.getenv("TELEGRAM_TOKEN")
CHAT_ID = os.getenv("CHAT_ID")
API_URL = f"https://api.telegram.org/bot{API_TOKEN}" if API_TOKEN else None

COOLDOWN_FILE = "last_sent.json"
COOLDOWN_HOURS = 4
SL_PCT = 2.5

GOOGLE_CREDS_JSON = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")
GOOGLE_SHEET_ID = os.getenv("GOOGLE_SHEET_ID")

if not API_TOKEN or not CHAT_ID:
    raise ValueError("TELEGRAM_TOKEN və CHAT_ID GitHub Secrets-də olmalıdır")

exchange = ccxt.okx({
    "enableRateLimit": True,
    "options": {"defaultType": "spot"},
})


# ========== PRICE FORMATTING ==========
def format_price(value):
    """Show small-priced coins with enough decimals; calculations remain unrounded."""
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


# ========== STATE ==========
def load_state():
    global TELEGRAM_OFFSET, LAST_SCAN_AT
    if os.path.exists(COOLDOWN_FILE):
        try:
            with open(COOLDOWN_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            TELEGRAM_OFFSET = int(data.get("telegram_offset", 0) or 0)
            LAST_SCAN_AT = str(data.get("last_scan_at", "") or "")
            return (
                data.get("cooldowns", {}),
                data.get("signals", []),
                data.get("history", []),
            )
        except Exception as e:
            print(f"State load error: {type(e).__name__}: {e!r}")
            traceback.print_exc()
    return {}, [], []


def save_state(cooldowns, open_signals, history):
    try:
        with open(COOLDOWN_FILE, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "cooldowns": cooldowns,
                    "signals": open_signals,
                    "history": history,
                    "telegram_offset": TELEGRAM_OFFSET,
                    "last_scan_at": LAST_SCAN_AT,
                },
                f, ensure_ascii=False, indent=2,
            )
    except Exception as e:
        print(f"State save error: {type(e).__name__}: {e!r}")
        traceback.print_exc()


# ========== GOOGLE SHEETS ==========
def get_gsheet():
    if not GOOGLE_CREDS_JSON or not GOOGLE_SHEET_ID:
        print(
            "Google Sheets bağlı deyil: GOOGLE_SERVICE_ACCOUNT_JSON "
            "və/və ya GOOGLE_SHEET_ID Secret-i çatışmır."
        )
        return None

    try:
        import gspread
        from google.oauth2.service_account import Credentials

        creds_dict = json.loads(GOOGLE_CREDS_JSON)
        scopes = [
            "https://www.googleapis.com/auth/spreadsheets",
            "https://www.googleapis.com/auth/drive",
        ]
        credentials = Credentials.from_service_account_info(
            creds_dict, scopes=scopes
        )
        client = gspread.authorize(credentials)
        spreadsheet = client.open_by_key(GOOGLE_SHEET_ID)
        print("Google Sheets: bağlantı yaradıldı.")
        return spreadsheet
    except Exception as e:
        print(
            "Google Sheets connect error: "
            f"type={type(e).__name__}; repr={e!r}; args={getattr(e, 'args', None)!r}"
        )
        traceback.print_exc()
        return None


def get_or_create_worksheet(spreadsheet, title, rows, cols):
    try:
        return spreadsheet.worksheet(title)
    except Exception as e:
        print(f"'{title}' vərəqi açılmadı ({type(e).__name__}: {e!r}); yaradılır.")
        return spreadsheet.add_worksheet(title=title, rows=rows, cols=cols)


def _number_key(value):
    try:
        return format(float(value), ".12g")
    except (TypeError, ValueError):
        return str(value or "")


def make_signal_id(signal):
    """Create a stable ID; legacy signals use their original entry timestamp when available."""
    if signal.get("signal_id"):
        return str(signal["signal_id"])
    identity = "|".join([
        str(signal.get("symbol", "")),
        str(signal.get("entry_time") or signal.get("time") or "legacy"),
        _number_key(signal.get("entry")),
    ])
    return "SIG-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]


def migrate_signal_ids(open_signals, history):
    """Backfill IDs in chronological order without inventing missing timestamps."""
    latest_id_by_key = {}
    for event in history:
        key = (str(event.get("symbol", "")), _number_key(event.get("entry")))
        if event.get("signal_id"):
            sid = str(event["signal_id"])
        elif event.get("event") == "SİQNAL":
            sid = make_signal_id({
                "symbol": event.get("symbol"),
                "entry": event.get("entry"),
                "entry_time": event.get("time"),
            })
        else:
            sid = latest_id_by_key.get(key) or make_signal_id({
                "symbol": event.get("symbol"), "entry": event.get("entry")
            })
        event["signal_id"] = sid
        latest_id_by_key[key] = sid

    for signal in open_signals:
        signal["signal_id"] = make_signal_id(signal)

    return open_signals, history


def make_event_id(event):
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


def import_legacy_sheet_history(worksheet, history):
    """Recover old event rows already in Sheets if they are absent from last_sent.json."""
    try:
        values = worksheet.get_all_values()
    except Exception:
        return
    if not values:
        return

    headers = values[0]
    if "Hadisə" not in headers or "Simvol" not in headers:
        return

    known_ids = {make_event_id(event) for event in history}
    positions = {name: index for index, name in enumerate(headers)}

    def cell(row, name):
        index = positions.get(name)
        return row[index] if index is not None and index < len(row) else ""

    imported = []
    for row in values[1:]:
        event = {
            "symbol": cell(row, "Simvol"),
            "event": cell(row, "Hadisə"),
            "price": cell(row, "Qiymət"),
            "time": cell(row, "Vaxt"),
            "details": cell(row, "Detallar"),
            "entry": cell(row, "Entry"),
            "sl": cell(row, "SL"),
            "tp1": cell(row, "TP1"),
            "tp2": cell(row, "TP2"),
            "event_id": cell(row, "Event ID"),
        }
        if not event["symbol"] or not event["event"]:
            continue
        event_id = make_event_id(event)
        if event_id not in known_ids:
            event["event_id"] = event_id
            imported.append(event)
            known_ids.add(event_id)

    if imported:
        history.extend(imported)
        history.sort(key=lambda item: str(item.get("time", "")))
        print(f"Google Sheets: Köhnə vərəqdən {len(imported)} hadisə bərpa edildi.")


def add_signal_event(history, signal, event_name, price, event_time, details=""):
    history.append({
        "signal_id": signal["signal_id"],
        "symbol": signal.get("symbol", ""),
        "event": event_name,
        "price": price,
        "time": event_time,
        "details": details or f"Entry {format_price(signal.get('entry'))} -> {event_name}",
        "entry": signal.get("entry"),
        "sl": signal.get("sl"),
        "tp1": signal.get("tp1"),
        "tp2": signal.get("tp2"),
    })


def build_history_rows(open_signals, history):
    """Collapse event-based legacy history into one row per signal."""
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

        name = str(event.get("event", "" )).upper()
        event_time = event.get("time", "")
        if name == "SİQNAL":
            row["signal_time"] = event_time or row["signal_time"]
            row["status"] = "OPEN"
        elif name == "TP1":
            row["tp1_time"] = row["tp1_time"] or event_time
            row["status"] = "TP1"
        elif name == "TP2":
            row["tp2_time"] = event_time or row["tp2_time"]
            row["status"] = "TP2"
        elif name == "SL":
            row["sl_time"] = event_time or row["sl_time"]
            row["status"] = "SL"

        if name:
            row["last_event"] = name
            row["last_price"] = event.get("price", "")
            row["last_time"] = event_time
            row["details"] = event.get("details", "")

    # Current open signals are authoritative for their present status.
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
        row.update({
            "symbol": signal.get("symbol", row["symbol"]),
            "entry": signal.get("entry", row["entry"]),
            "signal_time": signal.get("entry_time", row["signal_time"]),
            "sl": signal.get("sl", row["sl"]),
            "tp1": signal.get("tp1", row["tp1"]),
            "tp2": signal.get("tp2", row["tp2"]),
            "tp1_time": signal.get("tp1_time", row["tp1_time"]),
            "tp2_time": signal.get("tp2_time", row["tp2_time"]),
            "sl_time": signal.get("sl_time", row["sl_time"]),
            "status": signal.get("status", "OPEN"),
        })
        if signal.get("tp1_time") and not row["last_event"]:
            row["last_event"] = "TP1"
            row["last_time"] = signal["tp1_time"]

    return sorted(grouped.values(), key=lambda item: item.get("signal_time") or "")


def sync_to_sheet(open_signals, history):
    spreadsheet = get_gsheet()
    if spreadsheet is None:
        return False

    all_ok = True
    migrate_signal_ids(open_signals, history)

    # Open signals worksheet: only signals still being monitored.
    try:
        headers = [
            "ID", "Simvol", "Entry", "Siqnal vaxtı", "SL qiyməti",
            "TP1 qiyməti", "TP2 qiyməti", "Status", "TP1 vaxtı",
        ]
        ws_open = get_or_create_worksheet(
            spreadsheet, "Açıq Siqnallar", rows=max(200, len(open_signals) + 1), cols=len(headers)
        )
        if hasattr(ws_open, "resize"):
            ws_open.resize(rows=max(200, len(open_signals) + 1), cols=len(headers))
        open_rows = [headers]
        for signal in open_signals:
            open_rows.append([
                signal.get("signal_id", ""), signal.get("symbol", ""),
                format_price(signal.get("entry")), format_baku_time(signal.get("entry_time")),
                format_price(signal.get("sl")), format_price(signal.get("tp1")),
                format_price(signal.get("tp2")), signal.get("status", "OPEN"),
                format_baku_time(signal.get("tp1_time")),
            ])
        ws_open.clear()
        ws_open.update(range_name="A1", values=open_rows, value_input_option="RAW")
        print(f"Google Sheets: Açıq Siqnallar yeniləndi ({len(open_signals)} siqnal).")
    except Exception as e:
        all_ok = False
        print(f"Google Sheets open-signals sync error: {type(e).__name__}: {e!r}")
        traceback.print_exc()

    # History worksheet: one consolidated row per signal, including migrated old events.
    try:
        headers = [
            "ID", "Simvol", "Entry", "Siqnal vaxtı", "SL qiyməti", "SL vaxtı",
            "TP1 qiyməti", "TP1 vaxtı", "TP2 qiyməti", "TP2 vaxtı", "Status",
            "Son hadisə", "Son hadisə qiyməti", "Son hadisə vaxtı", "Detallar",
        ]
        ws_hist = get_or_create_worksheet(
            spreadsheet, "Tarixçə", rows=2000, cols=len(headers)
        )
        import_legacy_sheet_history(ws_hist, history)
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
        if hasattr(ws_hist, "resize"):
            ws_hist.resize(rows=max(2000, len(rows) + 1), cols=len(headers))
        ws_hist.clear()
        ws_hist.update(range_name="A1", values=rows, value_input_option="RAW")
        print(f"Google Sheets: Tarixçə yeniləndi ({len(rows) - 1} siqnal).")
    except Exception as e:
        all_ok = False
        print(f"Google Sheets history sync error: {type(e).__name__}: {e!r}")
        traceback.print_exc()

    return all_ok


# ========== INDICATORS ==========
def add_indicators(df):
    df = df.copy()
    df["ema_9"] = df["close"].ewm(span=9).mean()
    df["ema_21"] = df["close"].ewm(span=21).mean()
    df["ema_50"] = df["close"].ewm(span=50).mean()
    df["ema_200"] = df["close"].ewm(span=200).mean()

    delta = df["close"].diff()
    gain = delta.where(delta > 0, 0.0).rolling(14).mean()
    loss = (-delta.where(delta < 0, 0.0)).rolling(14).mean()
    rsi = pd.Series(np.nan, index=df.index, dtype="float64")
    both_zero = (gain == 0) & (loss == 0)
    loss_zero = (loss == 0) & (gain > 0)
    normal = ~(both_zero | loss_zero) & gain.notna() & loss.notna()
    rsi.loc[both_zero] = 50.0
    rsi.loc[loss_zero] = 100.0
    rs = gain.loc[normal] / loss.loc[normal]
    rsi.loc[normal] = 100.0 - (100.0 / (1.0 + rs))
    df["rsi"] = rsi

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
            bars, columns=["ts", "open", "high", "low", "close", "volume"]
        )
        return add_indicators(frame)
    except Exception as e:
        print(f"OHLCV error {symbol} {timeframe}: {type(e).__name__}: {e}")
        return None


def has_unresolved_signal(symbol, open_signals, history):
    """Return True if symbol currently has an open/TP1 signal without final SL or TP2."""
    if any(
        sig.get("symbol") == symbol and sig.get("status") not in ("SL", "TP2")
        for sig in open_signals
    ):
        return True

    # Also check consolidated history rows in case a signal was recorded in history
    # without reaching final SL or TP2
    for row in build_history_rows(open_signals, history):
        if row.get("symbol") == symbol and str(row.get("status", "")).upper() not in ("SL", "TP2", ""):
            return True

    return False


def get_candidates():
    try:
        tickers = exchange.fetch_tickers()
        candidates = []
        skip_bases = {
            "USDC", "USDT", "USDG", "RLUSD", "USD", "USDD", "USDP", "FDUSD",
            "TUSD", "PYUSD", "EUR", "GBP", "TRY", "XAUT", "PAXG",
            "XGOOGL", "XNVDA", "XMU", "XSKHY", "XSOXS", "XSPY",
            "XCRCL", "XMSTR", "XPL", "XQQQ", "XSOXL", "XSPCX",
        }
        # Binance Spot-da təsdiqlənmiş əsas coinlər (blok xətası olmadan süzgəc üçün)
        allowed_binance_bases = {
            "AAVE", "ADA", "ALGO", "ALLO", "ARB", "AVAX", "BCH", "BNB",
            "DOGE", "ENA", "ETH", "FIL", "HYPE", "JTO", "LINK", "LIT",
            "LTC", "MON", "NEAR", "PEPE", "PROS", "PUMP", "SHIB", "SOL",
            "STRK", "SUI", "TAO", "TRUMP", "TRX", "VVV", "WLD", "WLFI",
            "WOO", "XLM", "XRP", "ZEC", "ZETA", "ZRO",
        }
        leveraged_suffixes = ("3L", "3S", "5L", "5S", "BULL", "BEAR", "HEDGE")

        for symbol, ticker in tickers.items():
            if not symbol.endswith("/USDT") or symbol == "BTC/USDT":
                continue
            if not ticker.get("quoteVolume"):
                continue
            base = symbol.replace("/USDT", "")
            if base in skip_bases or base not in allowed_binance_bases or base.endswith(leveraged_suffixes):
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
        return sorted(candidates, key=lambda item: item["volume"], reverse=True)[:50]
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
        return 0, {}, False

    l15 = df_15m.iloc[-2]
    l1h = df_1h.iloc[-2]
    l4h = df_4h.iloc[-2]
    score = 0
    details = {}

    trend_1h = bool(l1h["ema_50"] > l1h["ema_200"])
    trend_4h = bool(l4h["ema_50"] > l4h["ema_200"])
    score += int(trend_1h and trend_4h)
    details["trend"] = (
        f"Trend:1h{'✅' if trend_1h else '❌'} 4h{'✅' if trend_4h else '❌'}"
    )

    rsi_ok = bool(40 < l15["rsi"] < 60)
    macd_ok = bool(l15["macd_hist"] > 0)
    score += int(rsi_ok and macd_ok)
    details["momentum"] = (
        f"Mom:RSI{l15['rsi']:.0f}{'✅' if rsi_ok else '❌'} "
        f"MACD{'✅' if macd_ok else '❌'}"
    )

    bb_squeeze = bool(l15["bb_width"] < 0.07)
    bb_position = bool(l15["bb_pos"] < 0.5)
    score += int(bb_squeeze and bb_position)
    details["bb"] = (
        f"BB:W{l15['bb_width']:.3f}{'✅' if bb_squeeze else '❌'} "
        f"Pos{l15['bb_pos']:.2f}{'✅' if bb_position else '❌'}"
    )

    volume_ok = bool(l15["vol_ratio"] > 1.3)
    cvd_ok = bool(l15["cvd"] > 0)
    score += int(volume_ok and cvd_ok)
    details["volume"] = (
        f"Vol:{l15['vol_ratio']:.2f}x{'✅' if volume_ok else '❌'} "
        f"CVD{'✅' if cvd_ok else '❌'}"
    )

    score += int(btc_bull)
    details["btc"] = f"BTC:{'✅' if btc_bull else '❌'}"

    # Vacib şərtlər: 4-lü Baza (RSI, MACD, BB Width, BB Pos) + Trend 4h hamısı ✅ olmalıdır
    required_ok = all([
        trend_4h,
        rsi_ok,
        macd_ok,
        bb_squeeze,
        bb_position,
    ])
    details["required"] = f"Vacib (4-lü Baza + 4h):{'✅' if required_ok else '❌'}"
    return score, details, required_ok


def fetch_current_prices(symbols):
    try:
        tickers = exchange.fetch_tickers(symbols)
        return {
            symbol: float(ticker["last"])
            for symbol, ticker in tickers.items()
            if ticker.get("last") is not None
        }
    except Exception as e:
        print(f"Current price fetch error: {type(e).__name__}: {e}")
        return {}


def parse_iso_ms(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return int(parsed.timestamp() * 1000)
    except Exception:
        return None


def fetch_signal_candles(signal, now_ms):
    """Fetch closed 1m candles since the last successful check.

    On the first run after this upgrade, backfill starts at the signal entry time.
    The exchange returns at most 100 candles per request; subsequent workflow runs
    continue from the last examined candle until the backlog is cleared.
    """
    symbol = signal["symbol"]
    since = signal.get("last_checked_ms")
    if since is None:
        since = parse_iso_ms(signal.get("entry_time"))
        if since is None:
            since = now_ms - 90 * 60 * 1000
        since = int(since)

    try:
        bars = exchange.fetch_ohlcv(
            symbol, timeframe="1m", since=int(since), limit=100
        )
        # Exclude the currently forming candle; evaluate only completed minutes.
        closed = [bar for bar in bars if int(bar[0]) + 60_000 <= now_ms]
        return closed
    except Exception as e:
        print(f"Signal candle fetch error {symbol}: {type(e).__name__}: {e}")
        return None


# ========== TELEGRAM ==========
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


# ========== TELEGRAM COMMANDS ==========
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
            change_text = f"{sign}{format_price(difference)} ({sign}{pct:.2f}%)"
            current_text = format_price(current)
        else:
            current_text = "Qiymət alınmadı"
            change_text = "Məlumat yoxdur"
        lines.append(
            f"\n*{symbol}* — *{sig.get('status', 'OPEN')}*\n"
            f"Cari qiymət: `{current_text}`\n"
            f"Entry: `{format_price(entry)}` | Fərq: `{change_text}`\n"
            f"SL: `{format_price(sig.get('sl'))}`\n"
            f"TP1: `{format_price(sig.get('tp1'))}` | "
            f"TP2: `{format_price(sig.get('tp2'))}`"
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
    win_rate = (counts["TP2"] / resolved * 100) if resolved else None
    rate_text = f"{win_rate:.1f}%" if win_rate is not None else "Hələ kifayət qədər nəticə yoxdur"
    return (
        "📊 *Bot statistikası*\n\n"
        f"Yaradılmış siqnallar: *{counts['SİQNAL']}*\n"
        f"TP1: *{counts['TP1']}*\nTP2: *{counts['TP2']}*\n"
        f"SL: *{counts['SL']}*\n"
        f"Aktiv siqnallar: *{len(open_signals)}*\n"
        f"TP2/SL nəticələri üzrə TP2 faizi: *{rate_text}*"
    )


def format_history(history, limit=10):
    if not history:
        return "Tarixçədə hələ hadisə yoxdur."
    labels = {"SİQNAL": "🚀 Siqnal", "TP1": "✅ TP1", "TP2": "🎯 TP2", "SL": "🛡 SL"}
    lines = ["🧾 *Son hadisələr*"]
    for event in history[-limit:][::-1]:
        name = str(event.get("event", "" )).upper()
        lines.append(
            f"\n{labels.get(name, name)} — *{event.get('symbol','?')}* "
            f"| `{format_price(event.get('price'))}` "
            f"| {format_baku_time(event.get('time'))}"
        )
    return "".join(lines)


def process_telegram_commands(open_signals, history):
    """Poll Telegram updates once per scheduled run and accept only configured chat."""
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
                last = LAST_SCAN_AT or "Məlumat yoxdur"
                reply = (
                    "🟢 *Bot statusu*\n"
                    f"Son skan: `{format_baku_time(last)}`\n"
                    f"Açıq siqnallar: *{len(open_signals)}*\n"
                    "Bazar: OKX Spot | Skan intervalı: təxminən 5 dəqiqə"
                )
            elif command == "/open":
                prices = fetch_current_prices([sig.get("symbol") for sig in open_signals if sig.get("symbol")])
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



# ========== MAIN ==========
def main():
    global LAST_SCAN_AT
    print(f"🔍 Scan: {format_baku_time(datetime.now(timezone.utc).isoformat())} (Bakı)")

    cooldowns, open_signals, history = load_state()

    # Ləğv edilməsi istənilən mövcud siqnalları (məs., USDG/USDT, RLUSD/USDT) təmizlə
    blocked_symbols = {"USDG/USDT", "RLUSD/USDT"}
    before_open = len(open_signals)
    before_hist = len(history)
    open_signals = [s for s in open_signals if s.get("symbol") not in blocked_symbols]
    history = [h for h in history if h.get("symbol") not in blocked_symbols]
    if len(open_signals) != before_open or len(history) != before_hist:
        print(
            f"🧹 Təmizləmə: {before_open - len(open_signals)} açıq siqnal və "
            f"{before_hist - len(history)} tarixçə qeydi silindi ({', '.join(sorted(blocked_symbols))})."
        )
    migrate_signal_ids(open_signals, history)
    now_ts = time.time()
    now_iso = datetime.now(timezone.utc).isoformat()

    # First update every active signal from completed 1-minute candles.
    # Telegram commands are answered only after these statuses are refreshed.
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
                candle_ts, candle_open, candle_high, candle_low, candle_close, _ = candle
                candle_time = datetime.fromtimestamp(candle_ts / 1000, tz=timezone.utc).isoformat()

                # If both sides were touched inside one 1m candle, order is unknowable.
                # Use SL-first as the conservative assumption and record the ambiguity.
                if float(candle_low) <= sl:
                    add_signal_event(
                        history, signal, "SL", sl, candle_time,
                        "1m şamında SL toxunub; TP ilə eyni şamda toxunma varsa SL konservativ üstün tutulub."
                    )
                    signal["status"] = "SL"
                    signal["sl_time"] = candle_time
                    send_telegram(
                        f"🛡 *SL VURULDU*: {symbol}\n"
                        f"Entry: `{format_price(entry)}` | SL: `{format_price(sl)}`\n"
                        f"1m minimum: `{format_price(candle_low)}`\nVaxt: `{format_baku_time(candle_time)}`"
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
                        f"1m maksimum: `{format_price(candle_high)}`\nVaxt: `{format_baku_time(candle_time)}`"
                    )
                    status = "TP1"

                if status == "TP1" and float(candle_high) >= tp2:
                    add_signal_event(history, signal, "TP2", tp2, candle_time)
                    signal["status"] = "TP2"
                    signal["tp2_time"] = candle_time
                    send_telegram(
                        f"🎯 *TP2 VURULDU*: {symbol}\n"
                        f"Entry: `{format_price(entry)}` | TP2: `{format_price(tp2)}`\n"
                        f"1m maksimum: `{format_price(candle_high)}`\nVaxt: `{format_baku_time(candle_time)}`"
                    )
                    status = "TP2"
                    break

            if candles:
                # Advance only through the last completed candle successfully examined.
                signal["last_checked_ms"] = int(candles[-1][0]) + 60_000

            if signal.get("status") not in ("SL", "TP2"):
                still_open.append(signal)

        open_signals = still_open

    # Answer Telegram commands after refreshing signal statuses, so /open is current.
    process_telegram_commands(open_signals, history)

    # Scan for new signals
    btc_bull = get_btc_trend()
    print(f"₿ BTC trend: {'bullish ✅' if btc_bull else 'bearish ❌'}")
    candidates = get_candidates()
    signals_sent = 0

    for candidate in candidates:
        symbol = candidate["symbol"]
        if symbol in cooldowns and now_ts - cooldowns[symbol] < COOLDOWN_HOURS * 3600:
            print(f"  {symbol} skip (cooldown)")
            continue
        if has_unresolved_signal(symbol, open_signals, history):
            print(f"  {symbol} skip (unresolved signal: waiting for SL or TP2)")
            continue

        df_15m = fetch_ohlcv(symbol, "15m")
        df_1h = fetch_ohlcv(symbol, "1h")
        df_4h = fetch_ohlcv(symbol, "4h")
        score, details, required_ok = check_confluence(symbol, df_15m, df_1h, df_4h, btc_bull)
        detail_text = "\n".join(details.values())

        print(f"  {symbol} | Score: {score}/5")
        for line in details.values():
            print(f"      {line}")

        if required_ok and score >= 3:
            entry = float(df_15m.iloc[-2]["close"])
            sl = entry * (1 - SL_PCT / 100)
            tp1 = entry * 1.03
            tp2 = entry * 1.05

            message = (
                f"🚀 *SİQNAL*: {symbol} (Score: {score}/5)\n"
                f"💰 *Entry*: `{format_price(entry)}`\n"
                f"🛡 *SL*: `{format_price(sl)}` (-{SL_PCT}%)\n"
                f"🎯 *TP1*: `{format_price(tp1)}` (+3%)\n"
                f"🎯 *TP2*: `{format_price(tp2)}` (+5%)\n\n"
                f"📊 *Detallar:*\n{detail_text}"
            )

            if send_telegram(message):
                signals_sent += 1
                cooldowns[symbol] = now_ts
                new_signal = {
                    "symbol": symbol, "entry": entry, "sl": sl,
                    "tp1": tp1, "tp2": tp2, "status": "OPEN",
                    "entry_time": now_iso,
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

    # Record the completed run, sync Sheets, then persist state and Telegram offset.
    LAST_SCAN_AT = datetime.now(timezone.utc).isoformat()
    sheet_ok = sync_to_sheet(open_signals, history)
    save_state(cooldowns, open_signals, history)

    print(
        f"🏁 Bitdi. {signals_sent} yeni siqnal. Açıq: {len(open_signals)}. "
        f"Google Sheets: {'OK' if sheet_ok else 'problem/yoxlanmalıdır'}"
    )


if __name__ == "__main__":
    main()
