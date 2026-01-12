#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
NESCO Prepaid Balance → Telegram (Enhanced, robust env parsing)
----------------------------------------------------------------
Features:
- Multiple meters via CUST_LIST (comma-separated, optional names) or single CUST_NO
- Robust scrape with CSRF token, retry/backoff, headers
- Bangla numerals → float; localized date handling
- Low-balance alerts and change-only notifications
- Days-left estimate using simple tariff/daily-usage inputs
- Balance history + ASCII sparkline per meter
- Works with GitHub Actions or local run
- SAFE: handles empty env/vars without crashing

Environment vars (or CLI overrides):
  BOT_TOKEN, CHAT_ID, CUST_NO, CUST_LIST (optional Name:Meter format),
  LOW_THRESHOLD, UNIT_RATE, DAILY_CHARGE, AVG_DAILY_UNITS
"""

import os
import re
import json
import time
import math
import asyncio
from datetime import datetime, timezone
from typing import Optional, Tuple, Dict, Any, List

import requests
from bs4 import BeautifulSoup
from telegram import Bot
import argparse

URL = "https://customer.nesco.gov.bd/pre/panel"

# ---------- CLI (robust to empty env values) ----------
def parse_args():
    def env_float(name: str, default: float) -> float:
        v = os.getenv(name)
        if v is None:
            return float(default)
        v = str(v).strip()
        if v == "":
            return float(default)
        try:
            return float(v)
        except Exception:
            return float(default)

    def env_int(name: str, default: int) -> int:
        v = os.getenv(name)
        if v is None:
            return int(default)
        v = str(v).strip()
        if v == "":
            return int(default)
        try:
            return int(v)
        except Exception:
            return int(default)

    p = argparse.ArgumentParser(description="NESCO → Telegram notifier (enhanced)")
    p.add_argument("--interval", type=int, default=env_int("INTERVAL", 0),
                   help="Loop every N minutes (0 = run once)")
    p.add_argument("--cache-file", default=os.getenv("CACHE_FILE", "nesco_cache.json"),
                   help="Path to cache JSON")
    p.add_argument("--notify-on-change", action="store_true",
                   help="Only send message if balance changed or is low")

    # Use env_* so empty repo variables won't crash
    p.add_argument("--low-threshold", type=float, default=env_float("LOW_THRESHOLD", 50.0),
                   help="Low balance threshold (Tk)")
    p.add_argument("--unit-rate", type=float, default=env_float("UNIT_RATE", 0.0),
                   help="Tk/kWh (placeholder)")
    p.add_argument("--daily-charge", type=float, default=env_float("DAILY_CHARGE", 0.0),
                   help="Tk/day (placeholder)")
    p.add_argument("--avg-daily-units", type=float, default=env_float("AVG_DAILY_UNITS", 0.0),
                   help="kWh/day average usage")
    return p.parse_args()

# ---------- Bangla numerals helpers ----------
BN_TO_EN = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")

def bn_to_float(s: str) -> Optional[float]:
    try:
        txt = s.translate(BN_TO_EN).replace(",", "").replace("\xa0", "").strip()
        return float(re.sub(r"[^\d.+-]", "", txt))
    except Exception:
        return None

# ---------- HTTP session with retry ----------
def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": "Mozilla/5.0 (compatible; NESCOBalanceBot/1.0; +https://example.local)",
        "Accept-Language": "en-BD,en;q=0.9,bn;q=0.8",
        "Referer": URL,
    })
    return s

def get_csrf_and_page(session: requests.Session) -> Tuple[Optional[str], Optional[BeautifulSoup]]:
    resp = session.get(URL, timeout=30)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    tok_el = soup.find("input", {"name": "_token"})
    token = tok_el["value"] if tok_el else None
    return token, soup

def post_form(session: requests.Session, cust_no: str, token: str) -> BeautifulSoup:
    data = {"_token": token, "cust_no": cust_no, "submit": "রিচার্জ হিস্ট্রি"}
    resp = session.post(URL, data=data, timeout=30)
    resp.raise_for_status()
    return BeautifulSoup(resp.text, "html.parser")

def retry_fetch(cust_no: str, retries: int = 3, backoff: float = 1.5) -> Tuple[Optional[float], Optional[str]]:
    session = make_session()
    err: Optional[Exception] = None
    for i in range(retries):
        try:
            token, _ = get_csrf_and_page(session)
            if not token:
                raise RuntimeError("CSRF token not found")
            soup = post_form(session, cust_no, token)
            balance, time_info = parse_balance_and_time(soup)
            return balance, time_info
        except Exception as e:
            err = e
            time.sleep(backoff ** i)
    print(f"❌ Failed for {cust_no}: {err}")
    return None, None

# ---------- Parse balance & updated time ----------
def parse_balance_and_time(soup: BeautifulSoup) -> Tuple[Optional[float], Optional[str]]:
    balance = None
    inputs = soup.find_all("input", attrs={"disabled": True})
    if inputs:
        raw = (inputs[-1].get("value") or "").strip()
        balance = bn_to_float(raw)
        if balance is None:
            try:
                balance = float(re.sub(r"[^\d.]+", "", raw))
            except Exception:
                balance = None

    time_info = None
    for lab in soup.find_all("label"):
        text = lab.get_text(" ", strip=True)
        if "অবশিষ্ট ব্যালেন্স" in text:
            span = lab.find("span")
            if span:
                raw_time = span.get_text(strip=True)
                cand = raw_time.translate(BN_TO_EN)
                for fmt in ("%d %B %Y %I:%M:%S %p", "%d %b %Y %I:%M:%S %p", "%d-%m-%Y %H:%M:%S"):
                    try:
                        dt = datetime.strptime(cand, fmt)
                        time_info = dt.strftime("%d %b %I:%M %p")
                        break
                    except Exception:
                        continue
                if not time_info:
                    time_info = raw_time
            break
    return balance, time_info or "N/A"

# ---------- Cache helpers ----------
def load_cache(path: str) -> Dict[str, Any]:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def save_cache(path: str, data: Dict[str, Any]) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)

HISTORY_KEEP_SECONDS = 7 * 24 * 60 * 60

def append_history(cache: Dict[str, Any], meter: str, balance: Optional[float]) -> None:
    if balance is None:
        return
    entry = {"ts": int(time.time()), "balance": round(float(balance), 2)}
    key = f"meter:{meter}"
    hist = cache.get(key, {}).get("history", [])
    hist.append(entry)
    cutoff = entry["ts"] - HISTORY_KEEP_SECONDS
    hist = [
        h for h in hist
        if isinstance(h, dict)
        and isinstance(h.get("ts"), int)
        and h["ts"] >= cutoff
    ]
    cache.setdefault(key, {})
    cache[key]["history"] = hist
    cache[key]["last_balance"] = entry["balance"]
    cache[key]["last_ts"] = entry["ts"]

def get_last_balance(cache: Dict[str, Any], meter: str) -> Optional[float]:
    key = f"meter:{meter}"
    val = cache.get(key, {}).get("last_balance")
    return float(val) if val is not None else None

def get_history_entries(cache: Dict[str, Any], meter: str) -> List[Dict[str, Any]]:
    key = f"meter:{meter}"
    hist = cache.get(key, {}).get("history", [])
    return [h for h in hist if isinstance(h, dict)]

# ---------- Sparkline ----------
def sparkline(seq: List[float]) -> str:
    ticks = "▁▂▃▄▅▆▇█"
    if not seq:
        return ""
    mn, mx = min(seq), max(seq)
    if math.isclose(mn, mx):
        return ticks[-1] * len(seq)
    out = []
    for x in seq:
        i = int((x - mn) / (mx - mn) * (len(ticks) - 1))
        out.append(ticks[i])
    return "".join(out)

# ---------- 24h usage ----------
def usage_last_24h(history: List[Dict[str, Any]], current_balance: Optional[float]) -> Optional[float]:
    if current_balance is None or not history:
        return None
    latest_ts = history[-1].get("ts")
    if not isinstance(latest_ts, int):
        return None
    cutoff = latest_ts - 24 * 60 * 60
    base_entry = None
    for entry in reversed(history):
        ts = entry.get("ts")
        if isinstance(ts, int) and ts <= cutoff:
            base_entry = entry
            break
    if not base_entry:
        return None
    base_balance = base_entry.get("balance")
    if base_balance is None:
        return None
    try:
        return float(base_balance) - float(current_balance)
    except Exception:
        return None

# ---------- Days-left estimate ----------
def estimate_days_left(balance: Optional[float], unit_rate: float, daily_charge: float, avg_daily_units: float) -> Optional[float]:
    if balance is None or unit_rate <= 0 or avg_daily_units <= 0:
        return None
    avg_daily_cost = avg_daily_units * unit_rate + max(0.0, daily_charge)
    if avg_daily_cost <= 0:
        return None
    return balance / avg_daily_cost

# ---------- Telegram ----------
def parse_meter_entry(entry: str) -> Tuple[str, Optional[str]]:
    raw = entry.strip()
    for sep in ("|", ":", "="):
        if sep in raw:
            left, right = [p.strip() for p in raw.split(sep, 1)]
            if left and right:
                left_is_num = left.isdigit()
                right_is_num = right.isdigit()
                if left_is_num and not right_is_num:
                    return left, right
                if right_is_num and not left_is_num:
                    return right, left
            break
    return raw, None

def get_bot_and_ids() -> Tuple[Bot, List[Tuple[str, Optional[str]]], str]:
    token = os.getenv("BOT_TOKEN")
    chat_id = os.getenv("CHAT_ID")
    if not token or not chat_id:
        raise RuntimeError("BOT_TOKEN and CHAT_ID must be set")

    meters: List[Tuple[str, Optional[str]]] = []
    cust_list = os.getenv("CUST_LIST", "").strip()
    if cust_list:
        meters = [parse_meter_entry(m) for m in cust_list.split(",") if m.strip()]
    else:
        single = os.getenv("CUST_NO", "").strip()
        if single:
            meters = [(single, None)]
    if not meters:
        raise RuntimeError("Provide CUST_NO or CUST_LIST in environment")

    return Bot(token=token), meters, chat_id

async def send_message(bot: Bot, chat_id: str, text: str):
    await bot.send_message(chat_id=chat_id, text=text)

def fmt_money(x: Optional[float]) -> str:
    return "N/A" if x is None else f"{x:.2f}"

def build_msg(
    meter: str,
    meter_name: Optional[str],
    balance: Optional[float],
    time_info: Optional[str],
    low_threshold: float,
    unit_rate: float,
    daily_charge: float,
    avg_units: float,
    history: List[Dict[str, Any]],
) -> Tuple[str, bool]:
    low = balance is not None and balance <= low_threshold
    days_left = estimate_days_left(balance, unit_rate, daily_charge, avg_units)
    days_txt = "N/A" if days_left is None or not math.isfinite(days_left) else f"{days_left:.1f} days"
    hist_balances = [float(h["balance"]) for h in history if "balance" in h]
    spark = sparkline(hist_balances[-10:]) if hist_balances else ""
    usage_24h = usage_last_24h(history, balance)
    usage_txt = "N/A" if usage_24h is None else f"{usage_24h:+.2f} Tk"
    status_emoji = "\u26A0\ufe0f" if low else ("\u2705" if balance is not None else "\u2753")

    lines = [
        f"{status_emoji} NESCO Prepaid Meter",
        f"\U0001F522 Meter: {meter}",
    ]
    if meter_name:
        lines.append(f"\U0001F464 Name: {meter_name}")
    lines.extend([
        f"\U0001F4B3 Balance: {fmt_money(balance)} Tk",
        f"\U0001F552 Updated: {time_info or 'N/A'}",
        f"\U0001F4C9 Usage (24h): {usage_txt}",
    ])
    if unit_rate > 0 and avg_units > 0:
        lines.append(f"\u23F3 Est. days left: {days_txt}")
    if spark:
        lines.append(f"\U0001F4C8 Trend: {spark}")
    if unit_rate <= 0 or avg_units <= 0:
        lines.append("\u2139\ufe0f Tip: set tariff/usage for accurate estimates")
    return "\n".join(lines), low

# ---------- Main loop ----------
async def run_once(args, cache):
    bot, meters, chat_id = get_bot_and_ids()
    unit_rate = max(0.0, float(args.unit_rate))
    daily_charge = max(0.0, float(args.daily_charge))
    avg_units = max(0.0, float(args.avg_daily_units))  # <-- fixed name

    for meter_id, meter_name in meters:
        balance, time_info = retry_fetch(meter_id)

        # get last BEFORE appending new value so "changed" compares correctly
        last = get_last_balance(cache, meter_id)

        changed = (
            balance is not None
            and last is not None
            and round(balance, 2) != round(last, 2)
        ) or (last is None and balance is not None)

        low_now = balance is not None and balance <= args.low_threshold

        # now append to history (so sparkline grows after each run)
        append_history(cache, meter_id, balance)

        should_send = True
        if args.notify_on_change and not (changed or low_now):
            should_send = False

        if should_send:
            hist_after = get_history_entries(cache, meter_id)
            msg, _ = build_msg(
                meter_id, meter_name, balance, time_info, args.low_threshold,
                unit_rate, daily_charge, avg_units, hist_after
            )
            await send_message(bot, chat_id, msg)

def main():
    args = parse_args()
    cache = load_cache(args.cache_file)

    async def loop():
        if args.interval <= 0:
            await run_once(args, cache)
            save_cache(args.cache_file, cache)
            return
        while True:
            await run_once(args, cache)
            save_cache(args.cache_file, cache)
            await asyncio.sleep(args.interval * 60)

    asyncio.run(loop())

if __name__ == "__main__":
    main()
