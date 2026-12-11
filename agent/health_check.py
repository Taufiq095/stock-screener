#!/usr/bin/env python3
"""
Monthly portfolio health check, with an optional AI review.

What it does, once a month:
  1. Reads your holdings from the private HOLDINGS_JSON secret (same format the daily run uses).
  2. Pulls fresh prices and a few "is the story still intact?" data points from Yahoo Finance
     for each stock you own: analyst target changes and downgrades, earnings estimate changes,
     earnings and revenue growth, dividends paid, REIT gearing and the price trend.
  3. Works out weights by stock, sector and market, your biggest winners and losers, and flags
     anything too concentrated, small and deep in loss, or whose story looks weaker.
  4. Builds a copy-and-paste pack (instructions + all the numbers) and sends it as a .txt file, so you can
     paste it into a Claude chat and ask for advice there, at no extra cost.
  5. Optional: if ANTHROPIC_API_KEY is set, also asks Claude to read those findings and suggest, in plain words,
     what to do with each holding (Hold / Add / Trim / Review / Consider selling) and why.
  6. Sends everything to your Telegram. Nothing is written to the public site or the Actions log.

Environment (GitHub repository secrets):
  HOLDINGS_JSON                         required
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID  required to receive the report
  ANTHROPIC_API_KEY                     optional; without it you get the health check without the AI review
  AI_MODEL (default claude-opus-5-5), AI_EFFORT (default high)

Usage:
  python agent/health_check.py                  # normal monthly run
  python agent/health_check.py --save out.json  # also save the findings to a local file (for testing on your computer)

General guidance, not personal financial advice.
"""
from __future__ import annotations

import argparse
import html
import json
import math
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

SGT = timezone(timedelta(hours=8), "SGT")
ROOT = Path(__file__).resolve().parent.parent
HISTORY = ROOT / "docs" / "data" / "history"
MODEL = os.environ.get("AI_MODEL") or "claude-opus-5-5"
EFFORT = os.environ.get("AI_EFFORT") or "high"

# ---------------------------------------------------------------- thresholds (plain numbers you can change)
STOCK_WATCH, STOCK_HIGH = 10.0, 15.0   # % of whole portfolio in one stock
SECTOR_HIGH = 30.0                     # % of whole portfolio in one sector (diversified funds/ETFs excluded)
ZOMBIE_WEIGHT, ZOMBIE_LOSS = 1.0, -40.0  # under 1% of the portfolio and down more than 40%
TARGET_CUT = -10.0                     # mean analyst target down 10%+ in about a month
EST_CUT = -10.0                        # this or next year's earnings estimate down 10%+ in 90 days
EARN_FALL, REV_FALL = -20.0, -10.0     # latest year-on-year earnings / revenue change
DIV_CUT = 0.8                          # last 12 months' dividends under 80% of the 12 months before
GEARING_HIGH, GEARING_RISE = 40.0, 3.0 # REIT debt / assets %, and rise in points in about a month
TREND_FALL = -30.0                     # 12-month price change, combined with price under the 200-day average
ABOVE_TARGET = 10.0                    # price above the mean analyst target by this %


def num(x):
    try:
        f = float(x)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def pct(a, b):
    if a is None or b in (None, 0):
        return None
    return (a - b) / abs(b) * 100


# ---------------------------------------------------------------- inputs


def load_holdings():
    raw = os.environ.get("HOLDINGS_JSON", "").strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:  # noqa: BLE001
        print("HOLDINGS_JSON is not valid JSON.", file=sys.stderr)
        return None


def month_ago_snapshot():
    """The saved daily screen closest to 30 days ago (at least 21 days old), for month-on-month changes."""
    files = sorted(HISTORY.glob("*.json")) if HISTORY.exists() else []
    today = datetime.now(SGT).date()
    best = None
    for f in files:
        try:
            d = datetime.strptime(f.stem, "%Y-%m-%d").date()
        except ValueError:
            continue
        age = (today - d).days
        if age >= 21 and (best is None or abs(age - 30) < abs(best[0] - 30)):
            best = (age, f)
    if not best:
        return {}, None
    try:
        j = json.loads(best[1].read_text())
        return {r["ticker"].upper(): r for r in j.get("stocks", []) + j.get("discoveries", [])}, best[1].stem
    except Exception:  # noqa: BLE001
        return {}, None


def latest_screen():
    try:
        j = json.loads((ROOT / "docs" / "data" / "screener.json").read_text())
        return {r["ticker"].upper(): r for r in j.get("stocks", []) + j.get("discoveries", [])}, j.get("fx") or {}
    except Exception:  # noqa: BLE001
        return {}, {}


def fetch(ticker, yf):
    """Everything the health check needs for one stock. Missing pieces stay None; nothing is printed."""
    tk = yf.Ticker(ticker)
    m = {"ticker": ticker}
    info = {}
    for i in range(3):
        try:
            info = tk.info or {}
            break
        except Exception:  # noqa: BLE001
            time.sleep(4 * (i + 1))
    m.update({
        "name": info.get("longName") or info.get("shortName") or ticker,
        "currency": info.get("currency"),
        "quote_type": info.get("quoteType"),
        "sector": info.get("sector") or "",
        "industry": info.get("industry") or "",
        "price": num(info.get("currentPrice")) or num(info.get("regularMarketPrice")),
        "target_mean": num(info.get("targetMeanPrice")),
        "analyst_count": info.get("numberOfAnalystOpinions"),
        "recommendation": info.get("recommendationKey"),
        "earnings_growth_pct": (num(info.get("earningsGrowth")) or 0) * 100 if num(info.get("earningsGrowth")) is not None else None,
        "revenue_growth_pct": (num(info.get("revenueGrowth")) or 0) * 100 if num(info.get("revenueGrowth")) is not None else None,
        "ma200": num(info.get("twoHundredDayAverage")),
        "from_52w_high_pct": pct(num(info.get("currentPrice")) or num(info.get("regularMarketPrice")), num(info.get("fiftyTwoWeekHigh"))),
        "trailing_pe": num(info.get("trailingPE")),
        "forward_pe": num(info.get("forwardPE")),
        "price_to_book": num(info.get("priceToBook")),
        "profit_margin_pct": num(info.get("profitMargins")) * 100 if num(info.get("profitMargins")) is not None else None,
        "summary": (info.get("longBusinessSummary") or "")[:300],
    })
    # 12-month and 6-month price change
    try:
        h = tk.history(period="1y")["Close"].dropna()
        if len(h) > 20:
            last = float(h.iloc[-1])
            m["price"] = m["price"] or last
            m["change_12m_pct"] = pct(last, float(h.iloc[0]))
            m["change_6m_pct"] = pct(last, float(h.iloc[max(0, len(h) - 126)]))
    except Exception:  # noqa: BLE001
        pass
    # dividends: last 12 months vs the 12 months before
    try:
        dv = tk.dividends
        if dv is not None and len(dv):
            import pandas as pd
            now = pd.Timestamp.now(tz=dv.index.tz)
            # a 13-month window, so a payment that arrives a few weeks late isn't mistaken for a cut
            cut = now - timedelta(days=395)
            last12 = float(dv[dv.index > cut].sum())
            prev12 = float(dv[(dv.index <= cut) & (dv.index > cut - timedelta(days=365))].sum())
            m["dividends_12m"], m["dividends_prev_12m"] = last12, prev12
    except Exception:  # noqa: BLE001
        pass
    # analyst earnings-estimate revisions (this year and next year), current vs 90 days ago
    try:
        et = tk.eps_trend
        rev = {}
        for row in ("0y", "+1y"):
            if et is not None and row in et.index:
                cur, old = num(et.loc[row, "current"]), num(et.loc[row, "90daysAgo"])
                if cur is not None and old is not None and abs(old) >= 0.05:
                    rev[row] = round(pct(cur, old), 1)
        m["eps_estimate_change_90d_pct"] = rev or None
    except Exception:  # noqa: BLE001
        pass
    # analyst actions in the last 90 days
    try:
        ud = tk.upgrades_downgrades
        if ud is not None and len(ud):
            idx = ud.index.tz_localize(None) if getattr(ud.index, "tz", None) is not None else ud.index
            recent = ud[idx >= datetime.now() - timedelta(days=90)]
            act = recent.get("Action")
            pta = recent.get("priceTargetAction")
            m["analyst_actions_90d"] = {
                "downgrades": int((act == "down").sum()) if act is not None else 0,
                "upgrades": int((act == "up").sum()) if act is not None else 0,
                "target_cuts": int((pta == "Lowers").sum()) if pta is not None else 0,
                "target_raises": int((pta == "Raises").sum()) if pta is not None else 0,
            }
    except Exception:  # noqa: BLE001
        pass
    return m


# ---------------------------------------------------------------- analysis


def is_fund(m):
    return (m.get("quote_type") or "").upper() in ("ETF", "MUTUALFUND") or not m.get("sector")


def review_reasons(m, now_row, old_row):
    """Plain-English reasons the story behind a holding may be weakening."""
    out = []
    if is_fund(m):
        return out
    # analyst targets cut over the month
    t_now = m.get("target_mean") or (now_row or {}).get("target_mean")
    t_old = (old_row or {}).get("target_mean")
    ch = pct(t_now, t_old)
    if ch is not None and ch <= TARGET_CUT:
        out.append(f"analysts' average target cut {abs(ch):.0f}% in a month")
    a = m.get("analyst_actions_90d") or {}
    if a.get("target_cuts", 0) >= 3 and a["target_cuts"] > 2 * a.get("target_raises", 0):
        out.append(f"{a['target_cuts']} target cuts vs {a.get('target_raises', 0)} raises in 90 days")
    if a.get("downgrades", 0) >= 2 and a["downgrades"] > a.get("upgrades", 0):
        out.append(f"{a['downgrades']} analyst downgrades in 90 days")
    if (m.get("recommendation") or "") in ("sell", "underperform", "strong_sell"):
        out.append(f"analysts' consensus is {m['recommendation'].replace('_', ' ')}")
    # earnings
    est = m.get("eps_estimate_change_90d_pct") or {}
    worst = min(est.values()) if est else None
    if worst is not None and worst <= EST_CUT:
        out.append(f"profit forecasts cut {abs(worst):.0f}% in 90 days")
    eg, rg = m.get("earnings_growth_pct"), m.get("revenue_growth_pct")
    if eg is not None and eg <= EARN_FALL and (m.get("profit_margin_pct") or 0) > 0:  # loss-makers' growth figures are noise
        out.append(f"earnings down {abs(eg):.0f}% year on year")
    if rg is not None and rg <= REV_FALL:
        out.append(f"revenue down {abs(rg):.0f}% year on year")
    # dividends
    d12, p12 = m.get("dividends_12m"), m.get("dividends_prev_12m")
    if d12 is not None and p12 and d12 < DIV_CUT * p12:
        out.append(f"dividends paid down {(1 - d12 / p12) * 100:.0f}% vs the year before")
    # REIT gearing
    g_now, g_old = (now_row or {}).get("gearing_pct"), (old_row or {}).get("gearing_pct")
    if g_now is not None:
        if g_now >= GEARING_HIGH:
            out.append(f"gearing high at {g_now:.0f}% (MAS limit 50%)")
        elif g_old is not None and g_now - g_old >= GEARING_RISE:
            out.append(f"gearing up from {g_old:.0f}% to {g_now:.0f}% in a month")
    # long downtrend
    c12, px, ma = m.get("change_12m_pct"), m.get("price"), m.get("ma200")
    if c12 is not None and c12 <= TREND_FALL and px and ma and px < ma:
        out.append(f"down {abs(c12):.0f}% over 12 months and still under its 200-day average")
    return out


def analyse(h, metrics, fx, now_rows, old_rows):
    sgd = lambda v, cur: v * fx if (cur or "USD") == "USD" else v  # noqa: E731
    positions, missing = [], []
    for p in h.get("stocks", []):
        t = p["ticker"].upper()
        m = metrics.get(t) or {}
        row = now_rows.get(t) or {}
        px = m.get("price") or row.get("price")
        cur = m.get("currency") or row.get("currency") or ("SGD" if t.endswith(".SI") else "USD")
        if px is None:
            missing.append(t)
            continue
        q, c = float(p["qty"]), float(p["cost"])
        value, cost = sgd(px * q, cur), sgd(c * q, cur)
        fund = is_fund(m) if m else not row.get("sector")
        positions.append({
            "ticker": t, "name": m.get("name") or row.get("name") or t,
            "market": "SG" if t.endswith(".SI") else "US", "currency": cur,
            "sector": "Diversified fund/ETF" if fund else (m.get("sector") or row.get("sector") or "Other"),
            "industry": m.get("industry") or row.get("industry") or "",
            "is_fund": fund, "value_sgd": value, "cost_sgd": cost, "pl_sgd": value - cost,
            "pl_pct": pct(value, cost), "price": px, "avg_cost": c,
            "target_mean": m.get("target_mean") or row.get("target_mean"),
            "metrics": m, "review": review_reasons(m, row, old_rows.get(t)),
        })
    funds = [{"name": f["name"], "value_sgd": sgd(float(f["value"]), f.get("currency", "SGD")),
              "pl_sgd": sgd(float(f.get("pl", 0)), f.get("currency", "SGD"))} for f in h.get("funds", [])]
    s_val = sum(p["value_sgd"] for p in positions)
    f_val = sum(f["value_sgd"] for f in funds)
    total = s_val + f_val or 1.0
    for p in positions:
        p["weight_pct"] = p["value_sgd"] / total * 100
        up = pct(p["target_mean"], p["price"])
        p["upside_pct"] = up
        notes = []
        if p["weight_pct"] >= STOCK_HIGH:
            notes.append(f"too big: {p['weight_pct']:.0f}% of everything")
        elif p["weight_pct"] >= STOCK_WATCH:
            notes.append(f"large: {p['weight_pct']:.0f}% of everything")
        if p["weight_pct"] < ZOMBIE_WEIGHT and (p["pl_pct"] or 0) <= ZOMBIE_LOSS:
            notes.append("small and deep in loss")
        if up is not None and up <= -ABOVE_TARGET and not p["is_fund"]:
            notes.append(f"price {abs(up):.0f}% above analysts' average target")
        p["notes"] = notes
    for f in funds:
        f["weight_pct"] = f["value_sgd"] / total * 100
    sectors = {}
    for p in positions:
        sectors[p["sector"]] = sectors.get(p["sector"], 0) + p["value_sgd"]
    if f_val:
        sectors["Diversified fund/ETF"] = sectors.get("Diversified fund/ETF", 0) + f_val
    sectors = sorted(((k, v / total * 100) for k, v in sectors.items()), key=lambda x: -x[1])
    markets = {"US stocks": 0.0, "SG stocks": 0.0}
    for p in positions:
        markets[f"{p['market']} stocks"] += p["value_sgd"]
    markets["Funds"] = f_val
    cost = sum(p["cost_sgd"] for p in positions)
    return {
        "as_of": datetime.now(SGT).strftime("%Y-%m-%d"), "holdings_as_of": h.get("as_of"), "usdsgd": fx,
        "total_sgd": total, "stocks_sgd": s_val, "funds_sgd": f_val,
        "stocks_pl_sgd": s_val - cost, "stocks_pl_pct": pct(s_val, cost),
        "funds_pl_sgd": sum(f["pl_sgd"] for f in funds),
        "markets": {k: v / total * 100 for k, v in markets.items()},
        "sectors": sectors,
        "sector_flags": [(k, w) for k, w in sectors if w >= SECTOR_HIGH and k != "Diversified fund/ETF"],
        "positions": sorted(positions, key=lambda p: -p["value_sgd"]),
        "funds": funds, "missing": missing,
    }


# ---------------------------------------------------------------- AI review

SYSTEM = """You are a calm, practical portfolio coach for one Singapore-based retail investor.
They describe themselves as not an expert. They mostly buy and hold for the long term and sell only when they need money.
They own about 34 individual stocks (US tech, AI, cybersecurity and biotech names, plus some SGX REITs and stocks)
and a few diversified funds, and they read this once a month on their phone.

You get the findings of an automated monthly health check: each holding's weight in the portfolio, profit or loss,
sector, analyst data, earnings and dividend trends, and any warning flags the checker raised ("review" reasons and
"notes" such as concentration or small-and-deep-in-loss). Funds are listed separately.

Your job is to turn the findings into plain, sensible suggestions that help a buy-and-hold investor look after
the portfolio with as little trading as possible.

For each stock holding choose one action:
- "Hold": nothing to do; the reason to own it still looks intact.
- "Add": a sound, under-weight holding worth topping up with new money (use sparingly, at most three).
- "Trim": the holding has grown too big a share of the portfolio, or the price has run well past what analysts expect;
  suggest selling a part to bring it back to a comfortable size, not all of it.
- "Review": warning signs appeared; the investor should check the latest results or news before deciding.
- "Consider selling": the story looks broken or the position is a small, long-losing holding with a weak outlook,
  where the money would likely work better in a fund or a stronger holding.

Rules:
- Default to Hold. Buy-and-hold works; every suggested trade must have a clear reason in the data.
- Base everything on the data given and widely known, stable facts about what a company does. Never invent news or numbers.
- A price drop alone is not a reason to sell. Weakening business data (falling earnings or forecasts, dividend cuts,
  rising debt, repeated analyst cuts) is.
- Concentration matters: one stock above about 10-15% of everything, or one sector above about 30%, deserves a Trim suggestion
  or a note to direct new money elsewhere.
- Singapore has no capital gains tax, so selling has no tax cost; mention only if it helps.
- Speak to a beginner: short sentences, no jargon unless explained in a few words. Each reason at most 30 words.
- Suggestions are general guidance, not personal financial advice. Use "consider" rather than commands.
"""

SCHEMA = {
    "type": "object",
    "properties": {
        "overall_rating": {"type": "string", "enum": ["Healthy", "Needs some attention", "Needs action"]},
        "overall": {"type": "string", "description": "3-4 plain sentences on how the portfolio looks this month."},
        "top_actions": {
            "type": "array",
            "description": "The 1-3 most useful things to do this month, most important first.",
            "items": {
                "type": "object",
                "properties": {"action": {"type": "string"}, "why": {"type": "string"}},
                "required": ["action", "why"], "additionalProperties": False,
            },
        },
        "holdings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "ticker": {"type": "string"},
                    "action": {"type": "string", "enum": ["Hold", "Add", "Trim", "Review", "Consider selling"]},
                    "reason": {"type": "string"},
                    "watch_for": {"type": "string", "description": "One short thing to check next month."},
                },
                "required": ["ticker", "action", "reason", "watch_for"], "additionalProperties": False,
            },
        },
        "funds_note": {"type": "string", "description": "One sentence on the funds' role in the portfolio."},
    },
    "required": ["overall_rating", "overall", "top_actions", "holdings", "funds_note"],
    "additionalProperties": False,
}


def ai_input(r):
    """Compact, rounded view of the findings for the model."""
    rnd = lambda x, n=1: round(x, n) if isinstance(x, (int, float)) else x  # noqa: E731
    hold = []
    for p in r["positions"]:
        m = p["metrics"]
        hold.append({k: v for k, v in {
            "ticker": p["ticker"], "name": p["name"], "market": p["market"], "sector": p["sector"], "industry": p["industry"],
            "weight_pct": rnd(p["weight_pct"]), "value_sgd": rnd(p["value_sgd"], 0), "profit_loss_pct": rnd(p["pl_pct"]),
            "price": rnd(p["price"], 3), "avg_cost": rnd(p["avg_cost"], 3), "analyst_target": rnd(p["target_mean"], 2),
            "upside_to_target_pct": rnd(p["upside_pct"]), "analysts": m.get("analyst_count"),
            "analyst_rating": m.get("recommendation"), "change_12m_pct": rnd(m.get("change_12m_pct")),
            "change_6m_pct": rnd(m.get("change_6m_pct")), "from_52w_high_pct": rnd(m.get("from_52w_high_pct")),
            "earnings_growth_yoy_pct": rnd(m.get("earnings_growth_pct")), "revenue_growth_yoy_pct": rnd(m.get("revenue_growth_pct")),
            "profit_margin_pct": rnd(m.get("profit_margin_pct")), "forward_pe": rnd(m.get("forward_pe")),
            "eps_forecast_change_90d_pct": m.get("eps_estimate_change_90d_pct"),
            "analyst_actions_90d": m.get("analyst_actions_90d"), "is_fund_or_etf": p["is_fund"] or None,
            "review_reasons": p["review"] or None, "notes": p["notes"] or None,
            "what_it_does": m.get("summary") or None,
        }.items() if v not in (None, "", [], {})})
    return {
        "date": r["as_of"], "total_sgd": round(r["total_sgd"]), "stocks_profit_loss_pct": rnd(r["stocks_pl_pct"]),
        "split_pct": {k: rnd(v) for k, v in r["markets"].items()},
        "sector_weights_pct": {k: rnd(v) for k, v in r["sectors"]},
        "sector_flags": [k for k, _ in r["sector_flags"]],
        "funds": [{"name": f["name"], "weight_pct": rnd(f["weight_pct"]), "profit_loss_sgd": round(f["pl_sgd"])} for f in r["funds"]],
        "holdings": hold,
    }


def ai_review(r):
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("ANTHROPIC_API_KEY not set; sending the health check without the AI review.")
        return None, None
    import anthropic

    user = ("Here are this month's health-check findings. Give one entry per stock holding (every ticker), "
            "then the overall view and the top actions.\n\n" + json.dumps(ai_input(r), ensure_ascii=False))
    client = anthropic.Anthropic()
    try:
        with client.beta.messages.stream(
            model=MODEL,
            max_tokens=64000,
            system=SYSTEM,
            messages=[{"role": "user", "content": user}],
            thinking={"type": "adaptive"},
            output_config={"effort": EFFORT, "format": {"type": "json_schema", "schema": SCHEMA}},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",  # if a safety classifier declines, the API retries on a fallback model
        ) as stream:
            msg = stream.get_final_message()
    except anthropic.AuthenticationError:
        return None, "the API key was rejected"
    except anthropic.RateLimitError:
        return None, "rate limited"
    except anthropic.APIStatusError as e:
        return None, f"API error {e.status_code}"
    except anthropic.APIConnectionError:
        return None, "could not reach the API"
    if msg.stop_reason in ("refusal", "max_tokens"):
        return None, f"the reply was incomplete ({msg.stop_reason})"
    text = "".join(b.text for b in msg.content if b.type == "text")
    try:
        out = json.loads(text)
    except json.JSONDecodeError:
        return None, "the reply was not valid JSON"
    u = msg.usage
    cost = None
    if MODEL == "claude-opus-5-5":  # US$4 / US$20 per million input / output tokens
        cost = (u.input_tokens * 4 + u.output_tokens * 20) / 1e6
        print(f"AI review: {u.input_tokens} input + {u.output_tokens} output tokens, about US${cost:.2f}")
    out["_cost_usd"] = cost
    return out, None



# ---------------------------------------------------------------- copy-and-paste pack for a Claude chat

PACK_ASK = """Please review my portfolio. I'm a Singapore-based retail investor and not an expert. I mostly buy and hold
for the long term and sell only when I need money. Below is my monthly health check (Yahoo Finance data, {date}).

Act as a calm, practical portfolio coach and give me:
1. An overall rating (Healthy / Needs some attention / Needs action) and 3-4 plain sentences on how it looks.
2. The 1-3 most useful things to do this month, most important first.
3. For EVERY stock below, one action: Hold, Add, Trim, Review, or Consider selling, with a one-line reason
   and one thing to watch next month. Group them by action, Hold last.
4. One sentence on the funds' role.
5. For any Add, Trim or Consider selling, a rough amount (S$ or number of shares) and where that money could go instead.

At the very end, add this block exactly (one line per stock, plain text) so my dashboard can track your advice over time:
REVIEW SUMMARY
Rating: <your rating>
<TICKER>: <Hold / Add / Trim / Review / Consider selling>
END

Ground rules:
- Default to Hold. Buy-and-hold works; only suggest a trade when the data gives a clear reason.
- A price drop alone is not a reason to sell. Weakening business data is (falling earnings or profit forecasts,
  dividend cuts, rising debt, repeated analyst target cuts).
- One stock above about 10-15% of everything, or one sector above about 30%, deserves a Trim or a note to
  send new money elsewhere.
- Small positions that are deep in loss with a weak outlook: say whether the money would work better elsewhere.
- Singapore has no capital gains tax. Use plain words a beginner understands, and use "consider" rather than commands.
- Use only this data and well-known facts about what each company does. If something needs checking in the latest
  news or results, say so instead of guessing. This is general guidance, not personal financial advice."""


def prompt_pack(r):
    """Plain-text pack: the ask, then the findings in compact rows. Paste it into a Claude chat."""
    f1 = lambda v, d=0, sign=False: "-" if v is None else (f"{v:+.{d}f}" if sign else f"{v:.{d}f}")  # noqa: E731
    L = [PACK_ASK.format(date=r["as_of"]), "",
         f"=== PORTFOLIO (all values in S$; USD/SGD {r['usdsgd']}) ===",
         f"Total S${r['total_sgd']:,.0f} | Stocks S${r['stocks_sgd']:,.0f} (P/L {money(r['stocks_pl_sgd'])}, "
         f"{f1(r['stocks_pl_pct'], 1, True)}%) | Funds S${r['funds_sgd']:,.0f} (P/L {money(r['funds_pl_sgd'])})",
         "Split: " + " | ".join(f"{k} {v:.0f}%" for k, v in r["markets"].items()),
         "Sectors (% of everything): " + " | ".join(f"{k} {w:.0f}%" for k, w in r["sectors"]),
         f"Checker flags: stock >{STOCK_WATCH:.0f}% = large, >{STOCK_HIGH:.0f}% = too big; sector >{SECTOR_HIGH:.0f}% flagged; "
         f"<{ZOMBIE_WEIGHT:.0f}% and down >{abs(ZOMBIE_LOSS):.0f}% = small and deep in loss.", "",
         "=== STOCKS (largest first) ===",
         "Ticker | Name | Sector | Weight % | P/L % | Price | Avg cost | Analyst target (upside %, no. of analysts, rating) | "
         "12m price % | Revenue YoY % | Earnings YoY % | Profit forecast change 90d % | Fwd P/E | Warnings"]
    for p in r["positions"]:
        m = p["metrics"]
        est = m.get("eps_estimate_change_90d_pct") or {}
        est_s = ", ".join(f"{'this yr' if k == '0y' else 'next yr'} {v:+.0f}" for k, v in est.items()) or "-"
        tgt = "-"
        if p["target_mean"]:
            tgt = f"{p['target_mean']:.2f} ({f1(p['upside_pct'], 0, True)}%, {m.get('analyst_count') or '?'}, {(m.get('recommendation') or '-').replace('_', ' ')})"
        warn = "; ".join(p["review"] + p["notes"]) or "-"
        L.append(" | ".join(str(x) for x in [
            p["ticker"], (p["name"] or "")[:32], "ETF/fund" if p["is_fund"] else p["sector"], f1(p["weight_pct"], 1),
            f1(p["pl_pct"], 0, True), f"{p['price']:.2f}", f"{p['avg_cost']:.2f}", tgt, f1(m.get("change_12m_pct"), 0, True),
            f1(m.get("revenue_growth_pct"), 0, True), f1(m.get("earnings_growth_pct"), 0, True), est_s,
            f1(m.get("forward_pe"), 0), warn]))
    if r["funds"]:
        L += ["", "=== FUNDS ===", "Name | Weight % | P/L S$"]
        L += [f"{f['name']} | {f['weight_pct']:.1f} | {money(f['pl_sgd'])}" for f in r["funds"]]
    if r["missing"]:
        L += ["", "No price found for: " + ", ".join(r["missing"])]
    return "\n".join(L) + "\n"


# ---------------------------------------------------------------- Telegram


def money(v):
    return f"{'+' if v >= 0 else '−'}S${abs(v):,.0f}"


def report_text(r):
    e = html.escape
    P = r["positions"]
    L = [f"<b>🩺 Monthly portfolio health check, {datetime.now(SGT):%B %Y}</b>",
         f"Total S${r['total_sgd']:,.0f}: stocks S${r['stocks_sgd']:,.0f}, funds S${r['funds_sgd']:,.0f} "
         f"(holdings as of {e(str(r['holdings_as_of']))})",
         f"Stocks P/L {money(r['stocks_pl_sgd'])} ({r['stocks_pl_pct'] or 0:+.1f}%) · funds P/L {money(r['funds_pl_sgd'])}",
         "Split: " + " · ".join(f"{k} {v:.0f}%" for k, v in r["markets"].items()),
         "", "<b>Biggest positions</b>"]
    L += [f"{i + 1}. {e(p['ticker'])} {p['weight_pct']:.1f}% ({p['pl_pct'] or 0:+.0f}%)" for i, p in enumerate(P[:5])]
    L += ["", "<b>By sector</b>"]
    L += [f"{e(k)} {w:.0f}%" + (" ⚠️" if (k, w) in r["sector_flags"] else "") for k, w in r["sectors"][:7]]
    conc = [p for p in P if any(n.startswith(("too big", "large")) for n in p["notes"])]
    if conc or r["sector_flags"]:
        L += ["", "<b>⚠️ Concentration</b>"]
        L += [f"{e(p['ticker'])}: {e(p['notes'][0])}" for p in conc]
        L += [f"{e(k)} sector is {w:.0f}% of everything (aim under {SECTOR_HIGH:.0f}%)" for k, w in r["sector_flags"]]
    by_pl = sorted([p for p in P if p["pl_pct"] is not None], key=lambda p: -p["pl_pct"])
    if by_pl:
        L += ["", "<b>🏆 Best</b> " + ", ".join(f"{e(p['ticker'])} {p['pl_pct']:+.0f}%" for p in by_pl[:3]),
              "<b>📉 Worst</b> " + ", ".join(f"{e(p['ticker'])} {p['pl_pct']:+.0f}%" for p in reversed(by_pl[-3:]))]
    rev = [p for p in P if p["review"]]
    L += ["", f"<b>🔎 Review this ({len(rev)})</b>"]
    L += [f"{e(p['ticker'])}: {e('; '.join(p['review']))}" for p in rev] or ["Nothing: no holding's story looks weaker this month."]
    other = [(p, n) for p in P for n in p["notes"] if not n.startswith(("too big", "large"))]
    if other:
        L += ["", "<b>Other notes</b>"] + [f"{e(p['ticker'])}: {e(n)}" for p, n in other]
    if r["missing"]:
        L.append("\nNo price found for: " + e(", ".join(r["missing"])))
    return "\n".join(L)


ICON = {"Trim": "✂️", "Review": "🔎", "Consider selling": "🚪", "Add": "➕", "Hold": "✅"}


def ai_text(ai, err):
    e = html.escape
    if not ai:
        if err:
            return f"🤖 AI review skipped this month: {e(err)}. The health check above is complete."
        return None
    L = [f"<b>🤖 AI review: {e(ai['overall_rating'])}</b>", e(ai["overall"]), "", "<b>Top things to do</b>"]
    L += [f"{i + 1}. <b>{e(a['action'])}</b>: {e(a['why'])}" for i, a in enumerate(ai["top_actions"])]
    groups = {}
    for h in ai["holdings"]:
        groups.setdefault(h["action"], []).append(h)
    for act in ("Trim", "Consider selling", "Review", "Add"):
        if groups.get(act):
            L += ["", f"<b>{ICON[act]} {act}</b>"]
            L += [f"<b>{e(h['ticker'])}</b>: {e(h['reason'])}\n   <i>Watch: {e(h['watch_for'])}</i>" for h in groups[act]]
    if groups.get("Hold"):
        L += ["", f"<b>{ICON['Hold']} Hold ({len(groups['Hold'])})</b>: " + ", ".join(e(h["ticker"]) for h in groups["Hold"])]
    L += ["", f"<b>Funds</b>: {e(ai['funds_note'])}"]
    if ai.get("_cost_usd") is not None:
        L.append(f"\n<i>AI cost this month ≈ US${ai['_cost_usd']:.2f}</i>")
    return "\n".join(L)


def chunks(text, limit=3900):
    """Telegram caps messages at 4096 chars; split on whole lines so HTML tags stay balanced."""
    out, cur = [], ""
    for ln in text.split("\n"):
        if len(cur) + len(ln) + 1 > limit and cur:
            out.append(cur)
            cur = ""
        cur += ln + "\n"
    if cur.strip():
        out.append(cur)
    return out


def send(texts):
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("Telegram secrets not set; nothing sent.")
        return 0
    for t in texts:
        for part in chunks(t):
            r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                              json={"chat_id": chat, "text": part, "parse_mode": "HTML", "disable_web_page_preview": True},
                              timeout=20)
            if not r.ok:  # never echo the text: it holds your private portfolio figures
                print(f"Telegram error {r.status_code}", file=sys.stderr)
                return 1
    print(f"Sent the health check ({len(texts)} part(s)).")
    return 0


def send_pack(pack, month):
    """Send the copy-and-paste pack as a .txt file (one tap to open, select all, copy)."""
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return 0
    cap = ("📋 <b>Ask Claude for advice</b>: open this file, copy everything, and paste it into your Claude chat "
           "(or share the file to the Claude app). It holds the instructions and all the numbers above.")
    r = requests.post(f"https://api.telegram.org/bot{token}/sendDocument",
                      data={"chat_id": chat, "caption": cap, "parse_mode": "HTML"},
                      files={"document": (f"portfolio-check-{month}.txt", pack.encode("utf-8"), "text/plain")},
                      timeout=30)
    if not r.ok:
        print(f"Telegram error {r.status_code} sending the pack", file=sys.stderr)
        return 1
    print("Sent the copy-and-paste pack.")
    return 0


# ---------------------------------------------------------------- main


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--save", help="also write the findings (and AI review) to this local JSON file")
    ap.add_argument("--no-ai", action="store_true", help="skip the AI review")
    a = ap.parse_args()

    h = load_holdings()
    if not h or not h.get("stocks"):
        print("HOLDINGS_JSON secret is missing or empty; nothing to check.")
        return 0
    import contextlib
    import io
    import logging

    import yfinance as yf
    # yfinance prints ticker names on errors; this repo's Actions log is public, so keep it quiet
    logging.getLogger("yfinance").setLevel(logging.CRITICAL)

    now_rows, fx_saved = latest_screen()
    old_rows, _ = month_ago_snapshot()
    try:
        c = yf.Ticker("SGD=X").history(period="5d")["Close"]
        fx = round(float(c.iloc[-1]), 4)
    except Exception:  # noqa: BLE001
        fx = fx_saved.get("USDSGD") or 1.35
    metrics = {}
    for p in h["stocks"]:
        t = p["ticker"].strip().upper()
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                metrics[t] = fetch(t, yf)
        except Exception:  # noqa: BLE001
            metrics[t] = {}
        time.sleep(0.5)
    print(f"Fetched data for {sum(1 for m in metrics.values() if m.get('price'))} of {len(metrics)} holdings.")

    r = analyse(h, metrics, fx, now_rows, old_rows)
    ai, err = (None, None) if a.no_ai else ai_review(r)
    footer = "\n<i>General guidance, not personal financial advice. Check the latest results before you trade.</i>"
    texts = [report_text(r)]
    at = ai_text(ai, err)
    if at:
        texts.append(at)
    texts[-1] += footer
    pack = prompt_pack(r)
    if a.save:
        Path(a.save).write_text(json.dumps({"report": r, "ai": ai, "ai_error": err}, indent=1, default=str))
        Path(a.save).with_suffix(".txt").write_text(pack)
    return send(texts) or send_pack(pack, datetime.now(SGT).strftime("%Y-%m"))


if __name__ == "__main__":
    sys.exit(main())
