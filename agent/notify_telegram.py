#!/usr/bin/env python3
"""
Send the morning screener summary to Telegram.

Needs two environment variables (set them as GitHub repository secrets):
  TELEGRAM_BOT_TOKEN  from @BotFather
  TELEGRAM_CHAT_ID    your chat id (see README)
Optional:
  DASHBOARD_URL       link at the end of the message

Usage: python agent/notify_telegram.py [path/to/screener.json]
Exits quietly (code 0) when the secrets are not set, so the workflow never fails because of it.
"""
from __future__ import annotations

import html
import json
import os
import sys
from datetime import datetime
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent


def money(cur, v):
    if v is None:
        return "–"
    sym = "S$" if cur == "SGD" else "US$" if cur == "USD" else cur + " "
    return f"{sym}{v:,.3f}" if v < 1 else f"{sym}{v:,.2f}"


def line(r):
    up = f"{r['upside_pct']:+.0f}%" if r.get("upside_pct") is not None else "n/a"
    flag = "🇺🇸" if r["market"] == "US" else "🇸🇬"
    new = " 🆕" if r.get("new_today") else ""
    e = html.escape
    out = (f"{flag} <b>{e(r['ticker'])}</b> {e(r['name'][:40])}{new}\n"
           f"   {money(r.get('currency'), r.get('price'))} → target {money(r.get('currency'), r.get('target_mean'))} "
           f"(<b>{up}</b>), score {round(r.get('score') or 0)}\n")
    if r.get("known_for"):
        out += f"   <i>{e(r['known_for'][:140])}</i>\n"
    out += f"   {e(r['thesis'][:220])}\n"
    return out


def build(d, url):
    g = datetime.fromisoformat(d["generated_at"])
    S, F = d.get("stocks", []), d.get("discoveries", [])
    uv = [r for r in S if r.get("undervalued")]
    c = d.get("criteria", {})
    msg = []
    today = datetime.now(g.tzinfo).date()
    failed = [e for e in d.get("errors", []) if not e["ticker"].startswith("discover")]
    if g.date() != today:
        msg.append(f"🚨 <b>No fresh data today.</b> The latest screen is from {g:%a %d %b %H:%M}. "
                   "Check the Actions tab on GitHub; the run may have failed.\n")
    elif len(failed) >= 5 and len(failed) >= 0.3 * (len(failed) + len(S)):
        msg.append(f"🚨 <b>Data problem:</b> {len(failed)} of {len(failed) + len(S)} watchlist stocks failed to load "
                   "(Yahoo may be blocking the run). Today's screen is incomplete.\n")
    msg += [f"<b>📊 Morning screen, {g:%a %d %b}</b>",
           f"{len(uv)} of {len(S)} watchlist stocks pass (≥{c.get('min_upside_pct', 25):.0f}% upside or ≤{c.get('max_price_to_book', 0.95)}x book)."]
    new = [r["ticker"] for r in uv if r.get("new_today")]
    if new:
        msg.append("New today: " + ", ".join(html.escape(t) for t in new))
    msg.append("\n<b>Top 5 on your watchlist</b>")
    msg += [line(r) for r in sorted(uv, key=lambda r: -(r.get("score") or 0))[:5]]
    if F:
        msg.append(f"<b>New finds under US${c.get('discover_max_price_us', 20):.0f} / S${c.get('discover_max_price_sg', 10):.0f}</b>")
        msg += [line(r) for r in sorted(F, key=lambda r: -(r.get("score") or 0))[:5]]
    if d.get("errors"):
        msg.append(f"⚠️ Could not fetch: {html.escape(', '.join(e['ticker'] for e in d['errors']))}")
    if url:
        msg.append(f'<a href="{html.escape(url)}">Open the full dashboard</a>')
    msg.append("<i>Research ideas, not financial advice.</i>")
    text = "\n".join(msg)
    return text if len(text) <= 4000 else text[:3990] + "…"


def main():
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("Telegram secrets not set; skipping notification.")
        return 0
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "docs" / "data" / "screener.json"
    d = json.loads(path.read_text())
    text = build(d, os.environ.get("DASHBOARD_URL", ""))
    r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                      json={"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True},
                      timeout=20)
    if not r.ok:
        print(f"Telegram error {r.status_code}: {r.text[:300]}", file=sys.stderr)
        return 1
    print("Sent Telegram summary.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
