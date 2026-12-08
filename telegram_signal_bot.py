import ccxt
import pandas as pd
import numpy as np
import json
import requests
import time
import sqlite3
import threading
import warnings
from datetime import datetime, timezone

warnings.filterwarnings('ignore')

# ========== CONFIG ==========
import os
API_TOKEN = os.getenv('TELEGRAM_TOKEN')
CHAT_ID = os.getenv('CHAT_ID')
API_URL = f"https://api.telegram.org/bot{API_TOKEN}"

if not API_TOKEN or not CHAT_ID:
    raise ValueError("TELEGRAM_TOKEN və CHAT_ID environment variable-lərinə tələb olunur")

exchange = ccxt.bybit({
    'enableRateLimit': True,
    'options': {'defaultType': 'spot'}
})

# ========== DATABASE (SQLite) ==========
DB_FILE = 'signals.db'
db_lock = threading.Lock()

def init_db():
    with db_lock:
        conn = sqlite3.connect(DB_FILE, check_same_thread=False)
        c = conn.cursor()
        c.execute('''
            CREATE TABLE IF NOT EXISTS signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                entry_price REAL NOT NULL,
                sl_price REAL NOT NULL,
                tp1_price REAL NOT NULL,
                tp2_price REAL NOT NULL,
                atr_val REAL NOT NULL,
                entry_time TEXT NOT NULL,
                status TEXT DEFAULT 'OPEN',  -- OPEN, TP1, TP2, SL, CLOSED
                current_price REAL,
                pnl_pct REAL,
                message_id INTEGER
            )
        ''')
        c.execute('''
            CREATE TABLE IF NOT EXISTS stats (
                key TEXT PRIMARY KEY,
                value INTEGER
            )
        ''')
        # Default stats
        for k in ['total_signals', 'tp1_hits', 'tp2_hits', 'sl_hits']:
            c.execute('INSERT OR IGNORE INTO stats (key, value) VALUES (?, 0)', (k,))
        conn.commit()
        conn.close()

def db_execute(query, params=(), fetch=False, fetchone=False):
    with db_lock:
        conn = sqlite3.connect(DB_FILE, check_same_thread=False)
        c = conn.cursor()
        c.execute(query, params)
        if fetch:
            res = c.fetchall()
        elif fetchone:
            res = c.fetchone()
        else:
            res = c.lastrowid
        conn.commit()
        conn.close()
    return res

def add_signal(symbol, entry, sl, tp1, tp2, atr_val, msg_id):
    now = datetime.now(timezone.utc).isoformat()
    return db_execute(
        'INSERT INTO signals (symbol, entry_price, sl_price, tp1_price, tp2_price, atr_val, entry_time, status, message_id) VALUES (?,?,?,?,?,?,?,?,?)',
        (symbol, entry, sl, tp1, tp2, atr_val, now, 'OPEN', msg_id)
    )

def get_open_signals():
    return db_execute("SELECT id, symbol, entry_price, sl_price, tp1_price, tp2_price, entry_time, status, current_price, pnl_pct FROM signals WHERE status='OPEN'", fetch=True)

def update_signal_price(sig_id, current_price, pnl_pct, status=None):
    if status:
        db_execute("UPDATE signals SET current_price=?, pnl_pct=?, status=? WHERE id=?", (current_price, pnl_pct, status, sig_id))
    else:
        db_execute("UPDATE signals SET current_price=?, pnl_pct=? WHERE id=?", (current_price, pnl_pct, sig_id))

def increment_stat(key):
    db_execute("UPDATE stats SET value = value + 1 WHERE key=?", (key,))

def get_stats():
    return db_execute("SELECT key, value FROM stats", fetch=True)

# ========== TELEGRAM ==========
last_update_id = 0

def send_telegram(message, parse_mode='Markdown', reply_markup=None):
    try:
        payload = {"chat_id": CHAT_ID, "text": message, "parse_mode": parse_mode}
        if reply_markup:
            payload["reply_markup"] = json.dumps(reply_markup)
        r = requests.post(f"{API_URL}/sendMessage", json=payload, timeout=10)
        return r.json()
    except Exception as e:
        print(f"TG Send Error: {e}")
        return None

def edit_telegram(message_id, message, parse_mode='Markdown'):
    try:
        requests.post(f"{API_URL}/editMessageText", json={"chat_id": CHAT_ID, "message_id": message_id, "text": message, "parse_mode": parse_mode}, timeout=10)
    except: pass

def send_startup_msg():
    msg = ("🤖 **Confluence Bot Aktif**\n\n"
           "✅ **5 Pillə Siqnal:** HTF Trend, Momentum, BB Squeeze, Volume, BTC Corr.\n"
           "🛡 **Risk:** Dinamik SL (1.5×ATR) | TP1: 3% | TP2: 5%\n"
           "⏰ Interval: 15 min | Cooldown: 1 saat/coin\n\n"
           "📋 **Komandalar:**\n"
           "• `/status` — Açıq siqnallar və PnL\n"
           "• `/stats` — Umumi statistika\n"
           "• `/help` — Bu menyu")
    send_telegram(msg)

# ========== TELEGRAM POLLING (Commands) ==========
def telegram_poller():
    global last_update_id
    print("🤖 Telegram Poller başladı...")
    while True:
        try:
            resp = requests.get(f"{API_URL}/getUpdates", params={"offset": last_update_id + 1, "timeout": 30}, timeout=35)
            data = resp.json()
            if data.get("ok"):
                for update in data["result"]:
                    last_update_id = update["update_id"]
                    handle_update(update)
        except Exception as e:
            print(f"Poller Error: {e}")
            time.sleep(5)

def handle_update(update):
    if "message" not in update: return
    msg = update["message"]
    if msg.get("chat", {}).get("id") != int(CHAT_ID): return  # Security

    text = msg.get("text", "").strip().lower()

    if text == "/start" or text == "/help":
        send_startup_msg()
    elif text == "/status":
        send_status()
    elif text == "/stats":
        send_stats()
    elif text == "/closeall":
        close_all_manual()

# ========== STATUS / STATS FORMATTERS ==========
def send_status():
    signals = get_open_signals()
    if not signals:
        send_telegram("📭 **Heç bir açıq siqnal yoxdur.**")
        return

    # Cari qiymətləri toplu çək (tezlik üçün)
    symbols = [s[1] for s in signals]
    prices = fetch_current_prices(symbols)

    msg = "📊 **AÇIQ SİQNALLAR**\n\n"
    for sig in signals:
        sig_id, sym, entry, sl, tp1, tp2, entry_t, status, _, _ = sig
        cur = prices.get(sym)
        if cur is None: continue

        pnl = (cur - entry) / entry * 100
        # Status auto check
        new_status = status
        if cur <= sl: new_status = 'SL'
        elif cur >= tp2: new_status = 'TP2'
        elif cur >= tp1: new_status = 'TP1'

        if new_status != status:
            update_signal_price(sig_id, cur, pnl, new_status)
            if new_status in ['TP1', 'TP2']: increment_stat(f'{new_status.lower()}_hits')
            elif new_status == 'SL': increment_stat('sl_hits')
            status = new_status
        else:
            update_signal_price(sig_id, cur, pnl)

        emoji = "🟢" if pnl > 0 else "🔴"
        tp1_d = (tp1 - entry) / entry * 100
        tp2_d = (tp2 - entry) / entry * 100
        sl_d = (sl - entry) / entry * 100

        msg += (f"{emoji} **{sym}** ({status})\n"
                f"   Entry: `{entry:.6f}` | Cari: `{cur:.6f}` ({pnl:+.2f}%)\n"
                f"   🛡 SL: `{sl:.6f}` ({sl_d:+.2f}%)\n"
                f"   🎯 TP1: `{tp1:.6f}` ({tp1_d:+.2f}%)\n"
                f"   🎯 TP2: `{tp2:.6f}` ({tp2_d:+.2f}%)\n\n")

    send_telegram(msg)

def send_stats():
    stats = get_stats()
    msg = "📈 **UMUMİ STATİSTİKA**\n\n"
    total = 0
    for k, v in stats:
        name = {'total_signals': 'Ümumi Siqnallar', 'tp1_hits': '✅ TP1 Vuruldu', 'tp2_hits': '✅✅ TP2 Vuruldu', 'sl_hits': '🛑 SL Vuruldu'}.get(k, k)
        msg += f"• {name}: **{v}**\n"
        if k == 'total_signals': total = v
    if total > 0:
        win = stats[1][1] + stats[2][1]  # tp1 + tp2
        msg += f"\n🏆 **Win Rate**: {win}/{total} ({(win/total*100):.1f}%)"
    send_telegram(msg)

def close_all_manual():
    db_execute("UPDATE signals SET status='CLOSED_MANUAL' WHERE status='OPEN'")
    send_telegram("🔒 Bütün açıq siqnallar manual bağlandı.")

def fetch_current_prices(symbols):
    """Toplu ticker çək (1 sorqu)"""
    try:
        tickers = exchange.fetch_tickers(symbols)
        return {s: t['last'] for s, t in tickers.items() if t.get('last')}
    except: return {}

# ========== INDICATORS & LOGIC (Same as before) ==========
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
        if len(bars) < 50: return None
        df = pd.DataFrame(bars, columns=['ts', 'open', 'high', 'low', 'close', 'volume'])
        return add_indicators(df)
    except: return None

def get_btc_trend():
    df = fetch_ohlcv('BTC/USDT', '15m', 100)
    if df is None: return True
    return df.iloc[-1]['ema_9'] > df.iloc[-1]['ema_21']

def get_candidates():
    try:
        tickers = exchange.fetch_tickers()
        cand = []
        for sym, t in tickers.items():
            if not sym.endswith('/USDT') or sym == 'BTC/USDT' or not t.get('quoteVolume'): continue
            vol = t['quoteVolume']
            high, low, open_, last = t.get('high',0), t.get('low',0), t.get('open',0), t.get('last',0)
            if not all([vol, high, low, open_, last]): continue
            if vol < 2_000_000: continue
            daily_range = (high - low) / open_ * 100 if open_ else 0
            if daily_range < 2.5: continue
            if t.get('percentage', 0) > 15: continue
            cand.append({'symbol': sym, 'volume': vol, 'daily_range': daily_range, 'change_24h': t.get('percentage', 0), 'last': last})
        cand.sort(key=lambda x: x['volume'], reverse=True)
        return cand[:30]
    except: return []

def check_confluence(symbol, df_15m, df_1h, df_4h, btc_bull):
    if not all([df_15m is not None, df_1h is not None, df_4h is not None]): return 0, {}
    l15, l1h, l4h = df_15m.iloc[-1], df_1h.iloc[-1], df_4h.iloc[-1]
    score, details = 0, {}
    # 1 HTF Trend
    t1h = l1h['ema_50'] > l1h['ema_200']
    t4h = l4h['ema_50'] > l4h['ema_200']
    p1 = t1h and t4h; score += p1
    details['trend'] = f"1h:{'✅' if t1h else '❌'} 4h:{'✅' if t4h else '❌'}"
    # 2 Momentum
    rsi_ok = 40 < l15['rsi'] < 60
    macd_ok = l15['macd_hist'] > 0
    p2 = rsi_ok and macd_ok; score += p2
    details['momentum'] = f"RSI:{l15['rsi']:.1f}{'✅' if rsi_ok else '❌'} MACD:{'✅' if macd_ok else '❌'}"
    # 3 BB Squeeze
    bb_sq = l15['bb_width'] < 0.07
    bb_pos = l15['bb_pos'] < 0.5
    p3 = bb_sq and bb_pos; score += p3
    details['bb'] = f"W:{l15['bb_width']:.3f}{'✅' if bb_sq else '❌'} Pos:{l15['bb_pos']:.2f}{'✅' if bb_pos else '❌'}"
    # 4 Volume
    vol_ok = l15['vol_ratio'] > 1.3
    cvd_ok = l15['cvd'] > 0
    p4 = vol_ok and cvd_ok; score += p4
    details['volume'] = f"Ratio:{l15['vol_ratio']:.2f}{'✅' if vol_ok else '❌'} CVD:{'✅' if cvd_ok else '❌'}"
    # 5 BTC
    p5 = btc_bull; score += p5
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

# ========== PRICE UPDATER THREAD ==========
def price_updater():
    print("📡 Price Updater başladı...")
    while True:
        time.sleep(30)  # Hər 30 saniyə
        signals = get_open_signals()
        if not signals: continue
        symbols = [s[1] for s in signals]
        prices = fetch_current_prices(symbols)
        for sig in signals:
            sig_id, sym, entry, sl, tp1, tp2, _, status, _, _ = sig
            cur = prices.get(sym)
            if cur is None: continue
            pnl = (cur - entry) / entry * 100
            new_status = status
            if cur <= sl: new_status = 'SL'
            elif cur >= tp2: new_status = 'TP2'
            elif cur >= tp1: new_status = 'TP1'
            update_signal_price(sig_id, cur, pnl, new_status if new_status != status else None)

# ========== MAIN SCANNER ==========
btc_bear_notified = False

def scanner_loop():
    global btc_bear_notified
    print("🔍 Scanner başladı...")
    while True:
        try:
            btc_bull = get_btc_trend()
            if not btc_bull:
                if not btc_bear_notified:
                    send_telegram("🐻 **BTC Bear Trend** — Siqnallar dayandırıldı.")
                    btc_bear_notified = True
                time.sleep(300)
                continue
            else:
                btc_bear_notified = False

            candidates = get_candidates()
            print(f"🎯 {len(candidates)} aday.")

            for c in candidates:
                sym = c['symbol']
                # Cooldown check (DB based)
                recent = db_execute("SELECT 1 FROM signals WHERE symbol=? AND entry_time > datetime('now', '-1 hour') AND status IN ('OPEN','TP1','TP2')", (sym,), fetchone=True)
                if recent: continue

                df_15m = fetch_ohlcv(sym, '15m', 100)
                df_1h = fetch_ohlcv(sym, '1h', 200)
                df_4h = fetch_ohlcv(sym, '4h', 200)
                if not all([df_15m is not None, df_1h is not None, df_4h is not None]): continue

                score, details = check_confluence(sym, df_15m, df_1h, df_4h, True)
                print(f"  {sym} | Score: {score}/5")

                if score >= 4:
                    entry = df_15m.iloc[-1]['close']
                    atr = df_15m.iloc[-1]['atr']
                    sl, tp1, tp2, rr1, rr2 = calc_levels(entry, atr)
                    if rr1 < 1.5: continue

                    # Send Telegram & Save
                    msg_text = (f"🚀 **CONFLUENCE SİQNAL (5/5)**: {sym}\n\n"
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
                                f"📈 24h Həcm: ${c['volume']/1e6:.1f}M")

                    resp = send_telegram(msg_text)
                    msg_id = resp.get('result', {}).get('message_id') if resp and resp.get('ok') else None

                    add_signal(sym, entry, sl, tp1, tp2, atr, msg_id)
                    increment_stat('total_signals')
                    print(f"✅ SİQNAL: {sym} saved to DB.")

                time.sleep(0.3)

            time.sleep(900) # 15 min
        except Exception as e:
            print(f"❌ Scanner Error: {e}")
            time.sleep(60)

# ========== ENTRY POINT ==========
def run_health_server():
    try:
        from flask import Flask
        app = Flask(__name__)
        @app.route('/')
        def health():
            return "OK", 200
        port = int(os.environ.get('PORT', 10000))
        app.run(host='0.0.0.0', port=port)
    except Exception as e:
        print(f"Health server error: {e}")

if __name__ == "__main__":
    init_db()
    print("🚀 Bot Başladılır...")
    send_startup_msg()

    # Thread 0: Health server (Render üçün)
    t0 = threading.Thread(target=run_health_server, daemon=True)
    t0.start()

    # Thread 1: Scanner
    t1 = threading.Thread(target=scanner_loop, daemon=True)
    t1.start()

    # Thread 2: Price Updater
    t2 = threading.Thread(target=price_updater, daemon=True)
    t2.start()

    # Thread 3: Telegram Poller (Main Thread)
    telegram_poller()