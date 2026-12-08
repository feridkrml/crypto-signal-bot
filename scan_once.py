#!/usr/bin/env python3
"""
Tek dəfə işləyən scanner — GitHub Actions üçün.
Thread yoxdur, DB yoxdur, polling yoxdur.
Sadəcə: fetch → analyze → send → exit.
"""

import ccxt
import pandas as pd
import numpy as np
import json
import requests
import os
import warnings
from datetime import datetime, timezone

warnings.filterwarnings('ignore')

# ========== CONFIG ==========
API_TOKEN = os.getenv('TELEGRAM_TOKEN')
CHAT_ID = os.getenv('CHAT_ID')
API_URL = f"https://api.telegram.org/bot{API_TOKEN}"

if not API_TOKEN or not CHAT_ID:
    raise ValueError("TELEGRAM_TOKEN və CHAT_ID environment variable-lərinə tələb olunur")

exchange = ccxt.bybit({
    'enableRateLimit': True,
    'options': {'defaultType': 'spot'}
})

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
    ema12 = df['close'].ewm(span=12).mean()
    ema26 = df['close'].ewm(span=26).mean()
    df['macd'] = ema12 - ema26
    df['macd_signal'] = df['macd'].ewm(span=9).mean()
    df['macd_hist'] = df['macd'] - df['macd_signal']
    df['bb_mid'] = df['close'].rolling(20).mean()
    df['bb_std'] = df['close'].rolling(20).std()
    df['bb_upper'] = df['bb_mid'] + 2 * df['bb_std']
    df['bb_lower'] = df['bb_mid'] - 2 * df['bb_std']
    df['bb_width'] = (df['bb_upper'] - df['bb_lower']) / df['bb_mid']
    df['bb_pos'] = (df['close'] - df['bb_lower']) / (df['bb_upper'] - df['bb_lower'])
    df['vol_ma'] = df['volume'].rolling(20).mean()
    df['vol_ratio'] = df['volume'] / df['vol_ma']
    hl = df['high'] - df['low']
    hc = (df['high'] - df['close'].shift()).abs()
    lc = (df['low'] - df['close'].shift()).abs()
    tr = pd.concat([hl, hc, lc], axis=1).max(axis=1)
    df['atr'] = tr.rolling(14).mean()
    df['atr_pct'] = df['atr'] / df['close'] * 100
    df['buy_vol'] = np.where(df['close'] > df['open'], df['volume'], 0)
    df['sell_vol'] = np.where(df['close'] < df['open'], df['volume'], 0)
    df['cvd'] = (df['buy_vol'] - df['sell_vol']).rolling(20).sum()
    return df

def fetch_ohlcv(symbol, timeframe, limit=200):
    try:
        bars = exchange.fetch_ohlcv(symbol, timeframe=timeframe, limit=limit)
        if len(bars) < 50:
            return None
        df = pd.DataFrame(bars, columns=['ts', 'open', 'high', 'low', 'close', 'volume'])
        return add_indicators(df)
    except Exception as e:
        print(f"fetch_ohlcv error {symbol}: {e}")
        return None

def get_btc_trend():
    df = fetch_ohlcv('BTC/USDT', '15m', 100)
    if df is None:
        return True
    return df.iloc[-1]['ema_9'] > df.iloc[-1]['ema_21']

def get_candidates():
    try:
        tickers = exchange.fetch_tickers()
        cand = []
        for sym, t in tickers.items():
            if not sym.endswith('/USDT') or sym == 'BTC/USDT' or not t.get('quoteVolume'):
                continue
            vol = t['quoteVolume']
            high, low, open_, last = t.get('high', 0), t.get('low', 0), t.get('open', 0), t.get('last', 0)
            if not all([vol, high, low, open_, last]):
                continue
            if vol < 2_000_000:
                continue
            daily_range = (high - low) / open_ * 100 if open_ else 0
            if daily_range < 2.5:
                continue
            if t.get('percentage', 0) > 15:
                continue
            cand.append({'symbol': sym, 'volume': vol, 'daily_range': daily_range, 'change_24h': t.get('percentage', 0), 'last': last})
        cand.sort(key=lambda x: x['volume'], reverse=True)
        return cand[:30]
    except Exception as e:
        print(f"get_candidates error: {e}")
        return []

def check_confluence(symbol, df_15m, df_1h, df_4h, btc_bull):
    if not all([df_15m is not None, df_1h is not None, df_4h is not None]):
        return 0, {}
    l15, l1h, l4h = df_15m.iloc[-1], df_1h.iloc[-1], df_4h.iloc[-1]
    score, details = 0, {}
    # 1 HTF Trend
    t1h = l1h['ema_50'] > l1h['ema_200']
    t4h = l4h['ema_50'] > l4h['ema_200']
    p1 = t1h and t4h
    score += p1
    details['trend'] = f"1h:{'✅' if t1h else '❌'} 4h:{'✅' if t4h else '❌'}"
    # 2 Momentum
    rsi_ok = 40 < l15['rsi'] < 60
    macd_ok = l15['macd_hist'] > 0
    p2 = rsi_ok and macd_ok
    score += p2
    details['momentum'] = f"RSI:{l15['rsi']:.1f}{'✅' if rsi_ok else '❌'} MACD:{'✅' if macd_ok else '❌'}"
    # 3 BB Squeeze
    bb_sq = l15['bb_width'] < 0.07
    bb_pos = l15['bb_pos'] < 0.5
    p3 = bb_sq and bb_pos
    score += p3
    details['bb'] = f"W:{l15['bb_width']:.3f}{'✅' if bb_sq else '❌'} Pos:{l15['bb_pos']:.2f}{'✅' if bb_pos else '❌'}"
    # 4 Volume
    vol_ok = l15['vol_ratio'] > 1.3
    cvd_ok = l15['cvd'] > 0
    p4 = vol_ok and cvd_ok
    score += p4
    details['volume'] = f"Ratio:{l15['vol_ratio']:.2f}{'✅' if vol_ok else '❌'} CVD:{'✅' if cvd_ok else '❌'}"
    # 5 BTC
    p5 = btc_bull
    score += p5
    details['btc'] = f"{'✅' if btc_bull else '❌'}"
    return score, details

def calc_levels(entry, atr):
    sl = entry - 1.5 * atr
    tp1 = entry * 1.03
    tp2 = entry * 1.05
    risk = entry - sl
    rr1 = (tp1 - entry) / risk if risk > 0 else 0
    rr2 = (tp2 - entry) / risk if risk > 0 else 0
    return sl, tp1, tp2, rr1, rr2

# ========== TELEGRAM ==========
def send_telegram(message, parse_mode='Markdown'):
    try:
        payload = {"chat_id": CHAT_ID, "text": message, "parse_mode": parse_mode}
        r = requests.post(f"{API_URL}/sendMessage", json=payload, timeout=10)
        return r.json()
    except Exception as e:
        print(f"TG Send Error: {e}")
        return None

# ========== MAIN SCAN ==========
def main():
    print(f"🔍 Scan başladı: {datetime.now(timezone.utc).isoformat()}")

    btc_bull = get_btc_trend()
    if not btc_bull:
        print("🐻 BTC Bear — siqnal yoxdur")
        return

    candidates = get_candidates()
    print(f"🎯 {len(candidates)} aday tapıldı")

    signals_sent = 0
    for c in candidates:
        sym = c['symbol']
        df_15m = fetch_ohlcv(sym, '15m', 100)
        df_1h = fetch_ohlcv(sym, '1h', 200)
        df_4h = fetch_ohlcv(sym, '4h', 200)
        if not all([df_15m is not None, df_1h is not None, df_4h is not None]):
            continue

        score, details = check_confluence(sym, df_15m, df_1h, df_4h, True)
        print(f"  {sym} | Score: {score}/5")

        if score >= 4:
            entry = df_15m.iloc[-1]['close']
            atr = df_15m.iloc[-1]['atr']
            sl, tp1, tp2, rr1, rr2 = calc_levels(entry, atr)
            if rr1 < 1.5:
                continue

            msg_text = (f"🚀 **CONFLUENCE SİQNAL**: {sym}\n\n"
                        f"💰 **Entry**: `{entry:.6f}`\n"
                        f"🛡 **SL**: `{sl:.6f}` (1.5×ATR)\n"
                        f"🎯 **TP1**: `{tp1:.6f}` (+3%) | R:R {rr1:.2f}\n"
                        f"🎯 **TP2**: `{tp2:.6f}` (+5%) | R:R {rr2:.2f}\n\n"
                        f"📊 **Detallar:**\n"
                        f"  • Trend: {details['trend']}\n"
                        f"  • Momentum: {details['momentum']}\n"
                        f"  • BB Squeeze: {details['bb']}\n"
                        f"  • Volume: {details['volume']}\n"
                        f"  • BTC: {details['btc']}\n\n"
                        f"📈 24h Həcm: ${c['volume']/1e6:.1f}M\n"
                        f"⏰ {datetime.now(timezone.utc).strftime('%H:%M UTC')}")

            resp = send_telegram(msg_text)
            if resp and resp.get('ok'):
                signals_sent += 1
                print(f"✅ SİQNAL GÖNDƏRİLDİ: {sym}")
            else:
                print(f"❌ Telegram xətası: {sym}")

    print(f"🏁 Tamamlandı. {signals_sent} siqnal göndərildi.")

if __name__ == "__main__":
    main()