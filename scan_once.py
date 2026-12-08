#!/usr/bin/env python3
import ccxt
import pandas as pd
import numpy as np
import json
import requests
import os
import warnings
import time
from datetime import datetime, timezone

warnings.filterwarnings('ignore')

# ========== CONFIG ==========
API_TOKEN = os.getenv('TELEGRAM_TOKEN')
CHAT_ID = os.getenv('CHAT_ID')
API_URL = f"https://api.telegram.org/bot{API_TOKEN}"
COOLDOWN_FILE = 'last_sent.json'
COOLDOWN_HOURS = 2
SL_PCT = 2

# Google Sheets
GOOGLE_CREDS_JSON = os.getenv('GOOGLE_SERVICE_ACCOUNT_JSON')
GOOGLE_SHEET_ID = os.getenv('GOOGLE_SHEET_ID')

if not API_TOKEN or not CHAT_ID:
    raise ValueError("TELEGRAM_TOKEN və CHAT_ID tələb olunur")

exchange = ccxt.okx({
    'enableRateLimit': True,
    'options': {'defaultType': 'spot'}
})

# ========== STATE ==========
def load_state():
    if os.path.exists(COOLDOWN_FILE):
        try:
            with open(COOLDOWN_FILE, 'r') as f:
                data = json.load(f)
                return (
                    data.get('cooldowns', {}),
                    data.get('signals', []),
                    data.get('history', [])
                )
        except: return {}, [], []
    return {}, [], []

def save_state(cooldowns, signals, history):
    with open(COOLDOWN_FILE, 'w') as f:
        json.dump({
            'cooldowns': cooldowns,
            'signals': signals,
            'history': history
        }, f)

# ========== GOOGLE SHEETS ==========
def get_gsheet():
    if not GOOGLE_CREDS_JSON or not GOOGLE_SHEET_ID:
        return None
    try:
        import gspread
        from google.oauth2.service_account import Credentials
        creds_dict = json.loads(GOOGLE_CREDS_JSON)
        creds = Credentials.from_service_account_info(creds_dict, scopes=[
            'https://www.googleapis.com/auth/spreadsheets'
        ])
        client = gspread.authorize(creds)
        return client.open_by_key(GOOGLE_SHEET_ID)
    except Exception as e:
        print(f"Google Sheets connect error: {e}")
        return None

def sync_to_sheet(open_signals, history):
    sheet = get_gsheet()
    if not sheet: return
    try:
        # --- AÇIQ SİQNALLAR ---
        try:
            ws_open = sheet.worksheet("Açık Siqnallar")
        except Exception:
            ws_open = sheet.add_worksheet(title="Açık Siqnallar", rows=100, cols=10)
        ws_open.clear()
        ws_open.append_row(["Simvol", "Entry", "SL (-2%)", "TP1 (+3%)", "TP2 (+5%)", "Status", "Yazılma Vəxti"])
        for s in open_signals:
            ws_open.append_row([
                s.get('symbol',''),
                f"{s.get('entry',0):.6f}",
                f"{s.get('sl',0):.6f}",
                f"{s.get('tp1',0):.6f}",
                f"{s.get('tp2',0):.6f}",
                s.get('status','OPEN'),
                s.get('entry_time','')
            ])

        # --- TARİXÇƏ (yeni sətrlər only) ---
        try:
            ws_hist = sheet.worksheet("Tarixçə")
        except Exception:
            ws_hist = sheet.add_worksheet(title="Tarixçə", rows=1000, cols=8)
            ws_hist.append_row(["Simvol", "Hadise", "Qiymət", "Vəxt", "Detallar", "Entry", "SL", "TP1", "TP2"])

        new_rows = []
        for h in history:
            if h.get('synced'): continue
            new_rows.append([
                h.get('symbol',''),
                h.get('event',''),
                f"{h.get('price',0):.6f}" if h.get('price') is not None else '',
                h.get('time',''),
                h.get('details',''),
                h.get('entry',''),
                h.get('sl',''),
                h.get('tp1',''),
                h.get('tp2','')
            ])
            h['synced'] = True
        if new_rows:
            ws_hist.append_rows(new_rows, value_input_option='USER_ENTERED')
    except Exception as e:
        print(f"Sheet sync error: {e}")

# ========== INDICATORS ==========
def add_indicators(df):
    df = df.copy()
    df['ema_9'] = df['close'].ewm(span=9).mean()
    df['ema_21'] = df['close'].ewm(span=21).mean()
    df['ema_50'] = df['close'].ewm(span=50).mean()
    df['ema_200'] = df['close'].ewm(span=200).mean()
    delta = df['close'].diff()
    gain = delta.where(delta > 0, 0).rolling(14).mean()
    loss = -delta.where(delta < 0, 0).rolling(14).mean()
    rs = gain / loss.replace(0, np.nan)
    df['rsi'] = 100 - (100 / (1 + rs))
    ema12, ema26 = df['close'].ewm(span=12).mean(), df['close'].ewm(span=26).mean()
    df['macd'] = ema12 - ema26
    df['macd_signal'] = df['macd'].ewm(span=9).mean()
    df['macd_hist'] = df['macd'] - df['macd_signal']
    df['bb_mid'] = df['close'].rolling(20).mean()
    df['bb_std'] = df['close'].rolling(20).std()
    df['bb_upper'], df['bb_lower'] = df['bb_mid'] + 2*df['bb_std'], df['bb_mid'] - 2*df['bb_std']
    df['bb_width'] = (df['bb_upper'] - df['bb_lower']) / df['bb_mid']
    df['bb_pos'] = (df['close'] - df['bb_lower']) / (df['bb_upper'] - df['bb_lower'])
    df['vol_ma'] = df['volume'].rolling(20).mean()
    df['vol_ratio'] = df['volume'] / df['vol_ma']
    hl, hc, lc = df['high']-df['low'], (df['high']-df['close'].shift()).abs(), (df['low']-df['close'].shift()).abs()
    tr = pd.concat([hl, hc, lc], axis=1).max(axis=1)
    df['atr'] = tr.rolling(14).mean()
    df['buy_vol'] = np.where(df['close'] > df['open'], df['volume'], 0)
    df['sell_vol'] = np.where(df['close'] < df['open'], df['volume'], 0)
    df['cvd'] = (df['buy_vol'] - df['sell_vol']).rolling(20).sum()
    return df

def fetch_ohlcv(symbol, timeframe):
    try:
        bars = exchange.fetch_ohlcv(symbol, timeframe=timeframe, limit=100)
        if len(bars) < 50: return None
        return add_indicators(pd.DataFrame(bars, columns=['ts','open','high','low','close','volume']))
    except: return None

def get_candidates():
    try:
        tickers = exchange.fetch_tickers()
        cand = []
        skip_bases = {'USDC', 'USDT', 'USD', 'USDD', 'USDP', 'FDUSD', 'TUSD', 'PYUSD', 'EUR', 'GBP', 'TRY', 'XAUT'}
        leveraged_suffixes = ('3L', '3S', '5L', '5S', 'BULL', 'BEAR', 'HEDGE')
        for sym, t in tickers.items():
            if not sym.endswith('/USDT') or sym == 'BTC/USDT' or not t.get('quoteVolume'): continue
            base = sym.replace('/USDT', '')
            if base in skip_bases: continue
            if base.endswith(leveraged_suffixes): continue
            if t['quoteVolume'] < 2_000_000 or t.get('percentage', 0) > 15: continue
            cand.append({'symbol': sym, 'volume': t['quoteVolume'], 'last': t['last']})
        return sorted(cand, key=lambda x: x['volume'], reverse=True)[:50]
    except: return []

def get_btc_trend():
    try:
        df = fetch_ohlcv('BTC/USDT', '15m')
        if df is None: return True
        return df.iloc[-1]['ema_9'] > df.iloc[-1]['ema_21']
    except: return True

def check_confluence(symbol, df_15m, df_1h, df_4h, btc_bull=True):
    if not all([df_15m is not None, df_1h is not None, df_4h is not None]): return 0, {}
    l15, l1h, l4h = df_15m.iloc[-1], df_1h.iloc[-1], df_4h.iloc[-1]
    score, details = 0, {}
    t1h = l1h['ema_50'] > l1h['ema_200']
    t4h = l4h['ema_50'] > l4h['ema_200']
    p1 = t1h and t4h; score += p1
    details['trend'] = f"Trend:1h{'✅' if t1h else '❌'} 4h{'✅' if t4h else '❌'}"
    rsi_ok = 40 < l15['rsi'] < 60
    macd_ok = l15['macd_hist'] > 0
    p2 = rsi_ok and macd_ok; score += p2
    details['momentum'] = f"Mom:RSI{l15['rsi']:.0f}{'✅' if rsi_ok else '❌'} MACD{'✅' if macd_ok else '❌'}"
    bb_sq = l15['bb_width'] < 0.07
    bb_pos = l15['bb_pos'] < 0.5
    p3 = bb_sq and bb_pos; score += p3
    details['bb'] = f"BB:W{l15['bb_width']:.3f}{'✅' if bb_sq else '❌'} Pos{l15['bb_pos']:.2f}{'✅' if bb_pos else '❌'}"
    vol_ok = l15['vol_ratio'] > 1.3
    cvd_ok = l15['cvd'] > 0
    p4 = vol_ok and cvd_ok; score += p4
    details['volume'] = f"Vol:{l15['vol_ratio']:.2f}x{'✅' if vol_ok else '❌'} CVD{'✅' if cvd_ok else '❌'}"
    p5 = btc_bull; score += p5
    details['btc'] = f"BTC:{'✅' if btc_bull else '❌'}"
    return score, details

def fetch_current_prices(symbols):
    try:
        tickers = exchange.fetch_tickers(symbols)
        return {s: t['last'] for s, t in tickers.items() if t.get('last')}
    except: return {}

def send_telegram(text, parse_mode='Markdown'):
    try:
        res = requests.post(f"{API_URL}/sendMessage", json={"chat_id": CHAT_ID, "text": text, "parse_mode": parse_mode}, timeout=10)
        return res.status_code == 200
    except: return False

def main():
    print(f"🔍 Scan: {datetime.now(timezone.utc).isoformat()}")
    cooldowns, open_signals, history = load_state()
    now_ts = time.time()
    now_iso = datetime.now(timezone.utc).isoformat()

    # === 1. Check open signals for TP/SL hits ===
    if open_signals:
        symbols = [s['symbol'] for s in open_signals]
        prices = fetch_current_prices(symbols)
        still_open = []
        for sig in open_signals:
            sym = sig['symbol']
            cur = prices.get(sym)
            if cur is None:
                still_open.append(sig)
                continue

            entry = sig['entry']
            sl = sig['sl']
            tp1 = sig['tp1']
            tp2 = sig['tp2']
            status = sig.get('status', 'OPEN')
            hit = None

            if status == 'OPEN':
                if cur <= sl:
                    hit = 'SL'
                elif cur >= tp2:
                    hit = 'TP2'
                elif cur >= tp1:
                    hit = 'TP1'
                    sig['status'] = 'TP1'
            elif status == 'TP1':
                if cur <= sl:
                    hit = 'SL'
                elif cur >= tp2:
                    hit = 'TP2'

            if hit:
                msg = {
                    'TP1': f"✅ **TP1 VURULDU**: {sym}\nEntry: `{entry:.6f}` | TP1: `{tp1:.6f}`\nCari: `{cur:.6f}`",
                    'TP2': f"🎯 **TP2 VURULDU**: {sym}\nEntry: `{entry:.6f}` | TP2: `{tp2:.6f}`\nCari: `{cur:.6f}`",
                    'SL': f"🛡 **SL VURULDU**: {sym}\nEntry: `{entry:.6f}` | SL: `{sl:.6f}`\nCari: `{cur:.6f}`"
                }[hit]
                send_telegram(msg)
                print(f"{hit}: {sym}")
                history.append({
                    'symbol': sym, 'event': hit, 'price': cur,
                    'time': now_iso, 'details': f"Entry {entry:.6f} → {hit}",
                    'entry': entry, 'sl': sl, 'tp1': tp1, 'tp2': tp2,
                    'synced': False
                })
                continue  # closed, remove from open

            still_open.append(sig)

        open_signals = still_open

    # === 2. Scan for new signals ===
    btc_bull = get_btc_trend()
    print(f"₿ BTC trend: {'bullish ✅' if btc_bull else 'bearish ❌'}")

    candidates = get_candidates()
    signals_sent = 0

    for c in candidates:
        sym = c['symbol']

        if sym in cooldowns and now_ts - cooldowns[sym] < COOLDOWN_HOURS * 3600:
            print(f"  {sym} skip (cooldown)")
            continue

        if any(s['symbol'] == sym for s in open_signals):
            print(f"  {sym} skip (already open)")
            continue

        df_15m, df_1h, df_4h = fetch_ohlcv(sym, '15m'), fetch_ohlcv(sym, '1h'), fetch_ohlcv(sym, '4h')
        score, details = check_confluence(sym, df_15m, df_1h, df_4h, btc_bull)
        d = "\n".join(details.values())
        print(f"  {sym} | Score: {score}/5")
        for line in details.values():
            print(f"      {line}")

        if score >= 3:
            entry = df_15m.iloc[-1]['close']
            sl = entry * (1 - SL_PCT / 100)
            tp1, tp2 = entry * 1.03, entry * 1.05

            msg = (f"🚀 **SİQNAL**: {sym} (Score: {score}/5)\n💰 **Entry**: `{entry:.6f}`\n🛡 **SL**: `{sl:.6f}` (-{SL_PCT}%)\n"
                   f"🎯 **TP1**: `{tp1:.6f}` (+3%)\n🎯 **TP2**: `{tp2:.6f}` (+5%)\n\n"
                   f"📊 **Detallar:**\n{d}")

            if send_telegram(msg):
                signals_sent += 1
                cooldowns[sym] = now_ts
                open_signals.append({
                    'symbol': sym, 'entry': entry, 'sl': sl, 'tp1': tp1, 'tp2': tp2,
                    'status': 'OPEN', 'entry_time': now_iso
                })
                history.append({
                    'symbol': sym, 'event': 'SİQNAL', 'price': entry,
                    'time': now_iso, 'details': f"SL {sl:.6f}, TP1 {tp1:.6f}, TP2 {tp2:.6f}",
                    'entry': entry, 'sl': sl, 'tp1': tp1, 'tp2': tp2,
                    'synced': False
                })
                print(f"✅ Göndərildi: {sym}")

    save_state(cooldowns, open_signals, history)
    sync_to_sheet(open_signals, history)
    print(f"🏁 Bitdi. {signals_sent} yeni siqnal. Açıq: {len(open_signals)}")

if __name__ == "__main__":
    main()