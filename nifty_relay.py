"""Telegram relay for the NIFTY order-flow alerts.

The scheduled NIFTY checks (run by Claude on GoCharting) write their alert text to
nifty_alerts/outbox.md and push it. That push starts the "NIFTY alert relay" workflow,
which runs this script and sends the text to Telegram with the repo's existing
TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID secrets.

outbox.md format: the first line is an id (e.g. "id: 2026-12-14 10:20 hourly"); messages
below it are separated by a line containing only "---". Each message is sent as one
Telegram message (split if longer than Telegram's 4096-character limit).
"""
import os
import re
import sys

import requests

OUTBOX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "nifty_alerts", "outbox.md")
# Added to the end of every Telegram message: tapping it opens the dashboard (Claude app or browser, signed in).
DASHBOARD = "https://claude.ai/artifact/HuV1hCG8RauedXA2vfmk7X"
FOOTER = f"\n\nDashboard: {DASHBOARD}"


def tg_creds():
    """Pull the bare token / chat id out of the secrets, even if extra text was pasted."""
    raw_t, raw_c = os.getenv("TELEGRAM_BOT_TOKEN") or "", os.getenv("TELEGRAM_CHAT_ID") or ""
    m = re.search(r"\d{6,}:[A-Za-z0-9_-]{30,}", raw_t)
    c = re.search(r"-?\d{5,}", raw_c)
    return (m.group(0) if m else raw_t.strip()), (c.group(0) if c else raw_c.strip())


def send(token, chat, text):
    for i in range(0, len(text), 4000):
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          data={"chat_id": chat, "text": text[i:i + 4000], "disable_web_page_preview": True},
                          timeout=20)
        print(f"[info] Telegram: {r.status_code}")
        if r.status_code != 200:
            return False
    return True


def main():
    if not os.path.exists(OUTBOX):
        print("[info] no outbox file")
        return 0
    lines = open(OUTBOX, encoding="utf-8").read().splitlines()
    if lines and lines[0].lower().startswith("id:"):
        print(f"[info] {lines[0]}")
        lines = lines[1:]
    messages, cur = [], []
    for ln in lines:
        if ln.strip() == "---":
            if "".join(cur).strip():
                messages.append("\n".join(cur).strip())
            cur = []
        else:
            cur.append(ln)
    if "".join(cur).strip():
        messages.append("\n".join(cur).strip())
    if not messages:
        print("[info] outbox is empty")
        return 0
    token, chat = tg_creds()
    if not (token and chat):
        print("[warn] TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set")
        return 1
    ok = all(send(token, chat, m if DASHBOARD in m else m + FOOTER) for m in messages)
    print(f"[info] sent {len(messages)} message(s)")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
