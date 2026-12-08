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
