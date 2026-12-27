# RMJIT Digital Campus — Daily Attendance Tracker

Automatically logs in to [digitalcampus.rmjit.com](https://digitalcampus.rmjit.com/) every day at **6:00 PM IST** using GitHub Actions + Playwright, calculates your **75% attendance margin** (how many classes you can miss or must attend), and sends a summary via **Email**, **Telegram**, or **Discord**.

## Quick Setup (2 minutes)

1. Go to this repository's **Settings → Secrets and variables → Actions → New repository secret**.
2. Add your portal credentials:
   - `PORTAL_USER` — your roll number
   - `PORTAL_PASS` — your portal password
3. Add **one (or more)** notification channels:
   - **Email (Gmail App Password)**:
     - `SMTP_USER` — your Gmail address
     - `SMTP_PASS` — a 16-character Gmail App Password (from Google Account → 2-Step Verification → App passwords)
     - `NOTIFY_TO` — recipient email address
   - **Telegram** (optional):
     - `TELEGRAM_BOT_TOKEN`
     - `TELEGRAM_CHAT_ID`
   - **Discord** (optional):
     - `DISCORD_WEBHOOK_URL`
4. *(Optional)* Change target percentage (default `75`) by adding a **Repository variable** named `TARGET_PERCENT`.
5. Go to **Actions → Daily RMJIT Attendance Check → Run workflow** to test it right away!

## Troubleshooting

If the portal's post-login attendance layout ever changes or isn't detected automatically, the workflow uploads an `attendance-debug` artifact (`attendance_debug.png` and `attendance_debug.txt`) for 3 days so you can adjust the selector in `attendance_checker.py`.

## Change Schedule

Edit the cron expression in `.github/workflows/daily_attendance.yml`:
- `30 12 * * *` = 6:00 PM IST (default)
- `30 2 * * *` = 8:00 AM IST
- `30 15 * * *` = 9:00 PM IST
