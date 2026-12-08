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
COOLDOWN_HOURS = 2  # Eyni coin üçün 2 saat gözlə
SL_PCT = 2  # SL sabit faiz: -2%

if not API_TOKEN or not CHAT_ID:
    raise ValueError("TELEGRAM_TOKEN və CHAT_ID tələb olunur")

exchange = ccxt.okx({
    'enableRateLimit': True,
    'options': {'defaultType': 'spot'}
})

# ========== STATE (cooldowns + open signals) ==========
def load_state():
    if os.path.exists(COOLDOWN_FILE):
        try:
            with open(COOLDOWN_FILE, 'r') as f:
                data = json.load(f)
                return data.get('cooldowns', {}), data.get('signals', [])
        except: return {}, []
    return {}, []

def save_state(cooldowns, signals):
    with open(COOLDOWN_FILE, 'w') as f:
        json.dump({'cooldowns': cooldowns, 'signals': signals}, f)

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
        # Çıxarılacaq: stabil münəzikə, alt, kredi/veledi tokenləri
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
    # 1 HTF Trend
    t1h = l1h['ema_50'] > l1h['ema_200']
    t4h = l4h['ema_50'] > l4h['ema_200']
    p1 = t1h and t4h; score += p1
    details['trend'] = f"Trend:1h{'✅' if t1h else '❌'} 4h{'✅' if t4h else '❌'}"
    # 2 Momentum
    rsi_ok = 40 < l15['rsi'] < 60
    macd_ok = l15['macd_hist'] > 0
    p2 = rsi_ok and macd_ok; score += p2
    details['momentum'] = f"Mom:RSI{l15['rsi']:.0f}{'✅' if rsi_ok else '❌'} MACD{'✅' if macd_ok else '❌'}"
    # 3 BB Squeeze
    bb_sq = l15['bb_width'] < 0.07
    bb_pos = l15['bb_pos'] < 0.5
    p3 = bb_sq and bb_pos; score += p3
    details['bb'] = f"BB:W{l15['bb_width']:.3f}{'✅' if bb_sq else '❌'} Pos{l15['bb_pos']:.2f}{'✅' if bb_pos else '❌'}"
    # 4 Volume
    vol_ok = l15['vol_ratio'] > 1.3
    cvd_ok = l15['cvd'] > 0
    p4 = vol_ok and cvd_ok; score += p4
    details['volume'] = f"Vol:{l15['vol_ratio']:.2f}x{'✅' if vol_ok else '❌'} CVD{'✅' if cvd_ok else '❌'}"
    # 5 BTC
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
    cooldowns, open_signals = load_state()
    now_ts = time.time()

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

            if status == 'OPEN':
                if cur <= sl:
                    msg = (f"🛡 **SL VURULDU**: {sym}\n"
                           f"Entry: `{entry:.6f}` | SL: `{sl:.6f}`\n"
                           f"Cari: `{cur:.6f}`")
                    send_telegram(msg)
                    print(f"🛡 SL: {sym}")
                    continue  # closed
                elif cur >= tp2:
                    msg = (f"🎯 **TP2 VURULDU**: {sym}\n"
                           f"Entry: `{entry:.6f}` | TP2: `{tp2:.6f}`\n"
                           f"Cari: `{cur:.6f}`")
                    send_telegram(msg)
                    print(f"🎯 TP2: {sym}")
                    continue  # closed
                elif cur >= tp1:
                    msg = (f"✅ **TP1 VURULDU**: {sym}\n"
                           f"Entry: `{entry:.6f}` | TP1: `{tp1:.6f}`\n"
                           f"Cari: `{cur:.6f}`")
                    send_telegram(msg)
                    sig['status'] = 'TP1'
                    print(f"✅ TP1: {sym}")
            elif status == 'TP1':
                if cur <= sl:
                    msg = (f"🛡 **SL VURULDU (TP1 sonra)**: {sym}\n"
                           f"Cari: `{cur:.6f}`")
                    send_telegram(msg)
                    print(f"🛡 SL (after TP1): {sym}")
                    continue
                elif cur >= tp2:
                    msg = (f"🎯 **TP2 VURULDU**: {sym}\n"
                           f"Entry: `{entry:.6f}` | TP2: `{tp2:.6f}`\n"
                           f"Cari: `{cur:.6f}`")
                    send_telegram(msg)
                    print(f"🎯 TP2: {sym}")
                    continue

            still_open.append(sig)

        open_signals = still_open

    # === 2. Scan for new signals ===
    btc_bull = get_btc_trend()
    print(f"₿ BTC trend: {'bullish ✅' if btc_bull else 'bearish ❌'}")

    candidates = get_candidates()
    signals_sent = 0

    for c in candidates:
        sym = c['symbol']

        # Cooldown check
        if sym in cooldowns:
            if now_ts - cooldowns[sym] < COOLDOWN_HOURS * 3600:
                print(f"  {sym} skip (cooldown)")
                continue

        # Don't signal if already open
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
                    'symbol': sym,
                    'entry': entry,
                    'sl': sl,
                    'tp1': tp1,
                    'tp2': tp2,
                    'status': 'OPEN'
                })
                print(f"✅ Göndərildi: {sym}")

    save_state(cooldowns, open_signals)
    print(f"🏁 Bitdi. {signals_sent} yeni siqnal. Açıq: {len(open_signals)}")

if __name__ == "__main__":
    main()