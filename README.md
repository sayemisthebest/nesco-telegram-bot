# NESCO Prepaid → Telegram (GitHub Actions)

Runs 3× daily via GitHub Actions and sends your NESCO prepaid meter balance to Telegram.

## Setup

1. Fork or clone this repo.
2. Add **Secrets** in your repo:
   - `BOT_TOKEN` (Telegram bot token)
   - `CHAT_ID` (your chat ID)
   - Either `CUST_NO` or `CUST_LIST` (comma-separated)
3. (Optional) Add **Variables**:
   - `LOW_THRESHOLD`, `UNIT_RATE`, `DAILY_CHARGE`, `AVG_DAILY_UNITS`
4. The workflow cron runs at **02:00, 10:00, 17:00 UTC** (08:00, 16:00, 23:00 Asia/Dhaka).

## Run locally

```bash
pip install -r requirements.txt
export BOT_TOKEN=... CHAT_ID=... CUST_NO=...
python nesco_bot.py --notify-on-change
# nesco-telegram-bot
