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


def line(r, owned=()):
    up = f"{r['upside_pct']:+.0f}%" if r.get("upside_pct") is not None else "n/a"
    flag = "🇺🇸" if r["market"] == "US" else "🇸🇬"
    new = (" 🆕" if r.get("new_today") else "") + (" 👑" if r["ticker"].upper() in owned else "")
    e = html.escape
    out = (f"{flag} <b>{e(r['ticker'])}</b> {e(r['name'][:40])}{new}\n"
           f"   {money(r.get('currency'), r.get('price'))} → target {money(r.get('currency'), r.get('target_mean'))} "
           f"(<b>{up}</b>), score {round(r.get('score') or 0)}\n")
    if r.get("known_for"):
        out += f"   <i>{e(r['known_for'][:140])}</i>\n"
    out += f"   {e(r['thesis'][:220])}\n"
    return out


def holdings():
    raw = os.environ.get("HOLDINGS_JSON", "").strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:  # noqa: BLE001
        return None


def portfolio(d, h):
    """Private portfolio block: totals in S$, today's and total P/L, movers and screen flags."""
    fx = (d.get("fx") or {}).get("USDSGD") or 1.0
    rows = {r["ticker"].upper(): r for r in d.get("stocks", []) + d.get("discoveries", [])}
    sgd = lambda v, cur: v * fx if cur == "USD" else v  # noqa: E731
    val = cost = today = 0.0
    lines, moves, flags, missing = [], [], [], []
    for p in h.get("stocks", []):
        r = rows.get(p["ticker"].upper())
        if not r or r.get("price") is None:
            missing.append(p["ticker"])
            continue
        cur, q, px = r.get("currency") or "USD", float(p["qty"]), r["price"]
        v, c = sgd(px * q, cur), sgd(float(p["cost"]) * q, cur)
        chg = r.get("change_1d_pct")
        t = v - v / (1 + chg / 100) if chg is not None else 0.0
        val, cost, today = val + v, cost + c, today + t
        if chg is not None:
            moves.append((chg, r["ticker"]))
        f = [g for g in r.get("signals", []) if g in ("High debt", "Elevated debt", "Check target")]
        if r.get("undervalued"):
            f.insert(0, "screens undervalued")
        if f:
            flags.append(f"{r['ticker']}: {', '.join(f)}")
    fval = sum(sgd(float(f["value"]), f.get("currency", "SGD")) for f in h.get("funds", []))
    fpl = sum(sgd(float(f.get("pl", 0)), f.get("currency", "SGD")) for f in h.get("funds", []))
    pl = val - cost
    e = html.escape
    lines.append(f"<b>💼 Your portfolio: S${val + fval:,.0f}</b>")
    lines.append(f"   Stocks S${val:,.0f} · funds S${fval:,.0f} (as of {e(h.get('as_of', '?'))})")
    pct = lambda a, b: f"{a / b * 100:+.1f}%" if b else ""  # noqa: E731
    lines.append(f"   Today (stocks): {'+' if today >= 0 else '−'}S${abs(today):,.0f} ({pct(today, val - today)})")
    lines.append(f"   Stocks P/L: {'+' if pl >= 0 else '−'}S${abs(pl):,.0f} ({pct(pl, cost)}) · funds P/L +S${fpl:,.0f}")
    if moves:
        moves.sort()
        dn = ", ".join(f"{e(t)} {c:+.1f}%" for c, t in moves[:3])
        up = ", ".join(f"{e(t)} {c:+.1f}%" for c, t in reversed(moves[-3:]))
        lines.append(f"   Biggest moves: ▲ {up} | ▼ {dn}")
    if flags:
        lines.append("   👑 Screen flags on what you own: " + e("; ".join(flags[:8])))
    if missing:
        lines.append("   No price today for: " + e(", ".join(missing)))
    return "\n".join(lines) + "\n"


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
    h = holdings()
    owned = {p["ticker"].upper() for p in (h or {}).get("stocks", [])}
    pmsg = portfolio(d, h) if h else None
    link = f'🔗 <a href="{html.escape(url)}">Open the dashboard</a>' if url else ""
    msg += [f"<b>📊 Morning screen, {g:%a %d %b}</b>"] + ([link] if link else []) + [
           f"{len(uv)} of {len(S)} screened stocks pass (≥{c.get('min_upside_pct', 25):.0f}% upside or ≤{c.get('max_price_to_book', 0.95)}x book)."]
    new = [r["ticker"] for r in uv if r.get("new_today")]
    if new:
        msg.append("New today: " + ", ".join(html.escape(t) for t in new))
    msg.append("\n<b>Top 5 on your watchlist</b>")
    msg += [line(r, owned) for r in sorted(uv, key=lambda r: -(r.get("score") or 0))[:5]]
    if F:
        msg.append(f"<b>New finds under US${c.get('discover_max_price_us', 20):.0f} / S${c.get('discover_max_price_sg', 10):.0f}</b>")
        msg += [line(r, owned) for r in sorted(F, key=lambda r: -(r.get("score") or 0))[:5]]
    if d.get("errors"):
        msg.append(f"⚠️ Could not fetch: {html.escape(', '.join(e['ticker'] for e in d['errors']))}")
    footer = ([link] if link else []) + ["<i>Research ideas, not financial advice.</i>"]
    return [m for m in (pmsg, fit("\n".join(msg), "\n".join(footer))) if m]


def fit(text, footer="", limit=4000):
    """Telegram caps messages at 4096 chars; trim whole lines so HTML tags stay balanced.
    The footer (dashboard link + disclaimer) is always kept."""
    if len(text) + len(footer) + 1 <= limit:
        return text + "\n" + footer if footer else text
    out = []
    for ln in text.split("\n"):
        if sum(len(x) + 1 for x in out) + len(ln) > limit - 40 - len(footer):
            break
        out.append(ln)
    return "\n".join(out) + "\n…(more on the dashboard)" + ("\n" + footer if footer else "")


def main():
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("Telegram secrets not set; skipping notification.")
        return 0
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "docs" / "data" / "screener.json"
    d = json.loads(path.read_text())
    for text in build(d, os.environ.get("DASHBOARD_URL") or "https://taufiq095.github.io/stock-screener/"):
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          json={"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True},
                          timeout=20)
        if not r.ok:  # never echo the message itself: it can contain your private portfolio figures
            print(f"Telegram error {r.status_code}", file=sys.stderr)
            return 1
    print("Sent Telegram summary.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
