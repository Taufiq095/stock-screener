#!/usr/bin/env python3
"""
Daily US + SGX undervalued-stock screener agent.

What it does, once per run:
  1. Reads a watchlist (agent/watchlist.json).
  2. Pulls price, analyst targets, book value, yield and valuation ratios from
     Yahoo Finance via the free `yfinance` library.
  3. Pulls recent news headlines (yfinance first, Google News RSS as fallback).
  4. Scores each stock, flags the undervalued ones and writes a one-line thesis.
  5. Writes docs/data/screener.json (read by the dashboard) and a dated copy in
     docs/data/history/.

Usage:
  pip install -r requirements.txt
  python agent/screener_agent.py                     # normal daily run
  python agent/screener_agent.py --min-upside 20     # stricter upside filter
  python agent/screener_agent.py --tickers CRWD D05.SI   # quick test on a few names

Not financial advice. Analyst targets are consensus opinions, not guarantees.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests

try:
    import yfinance as yf
except ImportError:  # pragma: no cover
    sys.exit("yfinance is not installed. Run: pip install -r requirements.txt")

SGT = timezone(timedelta(hours=8), "SGT")
ROOT = Path(__file__).resolve().parent.parent
DEFAULT_WATCHLIST = ROOT / "agent" / "watchlist.json"
DEFAULT_OUT = ROOT / "docs" / "data" / "screener.json"
UA = {"User-Agent": "Mozilla/5.0 (compatible; personal-screener/1.0)"}

# ---------------------------------------------------------------- helpers


def num(x):
    """Return a finite float or None."""
    try:
        f = float(x)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def pct(a, b):
    """Percentage change from b to a."""
    if a is None or b in (None, 0):
        return None
    return round((a - b) / b * 100, 1)


def with_retry(fn, tries=3, wait=4):
    """Yahoo rate-limits bursts; back off and retry."""
    for i in range(tries):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            if i == tries - 1:
                raise
            print(f"    retry {i + 1} after error: {e}", file=sys.stderr)
            time.sleep(wait * (i + 1))


# ---------------------------------------------------------------- news


def yf_news(tk, limit=3):
    """Parse yfinance news; handles both the old flat and new nested formats."""
    out = []
    try:
        items = tk.news or []
    except Exception:  # noqa: BLE001
        return out
    for it in items:
        c = it.get("content", it)
        title = c.get("title")
        url = (
            (c.get("canonicalUrl") or {}).get("url")
            or (c.get("clickThroughUrl") or {}).get("url")
            or c.get("link")
        )
        publisher = (c.get("provider") or {}).get("displayName") or c.get("publisher")
        when = c.get("pubDate") or c.get("providerPublishTime")
        if isinstance(when, (int, float)):
            when = datetime.fromtimestamp(when, timezone.utc).isoformat()
        if title and url:
            out.append({"title": title, "url": url, "publisher": publisher or "Yahoo Finance",
                        "published": when, "kind": "news"})
        if len(out) >= limit:
            break
    return out


def google_news(query, limit=3):
    """Free Google News RSS search, used when Yahoo has little coverage (common for SGX)."""
    q = urllib.parse.quote(query)
    url = f"https://news.google.com/rss/search?q={q}+when:14d&hl=en-SG&gl=SG&ceid=SG:en"
    out = []
    try:
        r = requests.get(url, headers=UA, timeout=15)
        r.raise_for_status()
        root = ET.fromstring(r.content)
        for item in root.iter("item"):
            title = item.findtext("title") or ""
            link = item.findtext("link")
            src = item.find("source")
            pub = item.findtext("pubDate")
            try:
                pub = parsedate_to_datetime(pub).isoformat() if pub else None
            except (TypeError, ValueError):
                pass
            publisher = src.text if src is not None else "Google News"
            # Google appends " - Publisher" to titles; trim it.
            if publisher and title.endswith(" - " + publisher):
                title = title[: -len(publisher) - 3]
            if title and link:
                out.append({"title": title, "url": link, "publisher": publisher,
                            "published": pub, "kind": "news"})
            if len(out) >= limit:
                break
    except Exception as e:  # noqa: BLE001
        print(f"    google news failed for {query!r}: {e}", file=sys.stderr)
    return out


def reference_links(ticker, market):
    """Stable links that back up the numbers: consensus page and filings."""
    links = [{"title": "Analyst targets and estimates", "publisher": "Yahoo Finance",
              "url": f"https://finance.yahoo.com/quote/{ticker}/analysis/", "kind": "data"}]
    if market == "US":
        links.append({"title": "SEC filings (10-K, 10-Q, 8-K)", "publisher": "SEC EDGAR",
                      "kind": "filing",
                      "url": f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={ticker}&type=10-&dateb=&owner=include&count=40"})
    else:
        links.append({"title": "SGX company announcements", "publisher": "SGX", "kind": "filing",
                      "url": "https://www.sgx.com/securities/company-announcements"})
    return links


# ---------------------------------------------------------------- analysis


def build_thesis(s, min_upside, max_pb):
    """One plain sentence explaining why the stock screens cheap (or not)."""
    cur = "S$" if s["currency"] == "SGD" else ("US$" if s["currency"] == "USD" else s["currency"] + " ")
    parts = []
    up, pb, n = s["upside_pct"], s["price_to_book"], s["analyst_count"]
    if up is not None and up >= min_upside:
        rec = (s["recommendation"] or "").replace("_", " ")
        who = f"{n}-analyst" if n else "consensus"
        parts.append(f"{up:.0f}% upside to the {who} mean target of {cur}{s['target_mean']:.2f}"
                     + (f" ({rec})" if rec and rec != "none" else ""))
    if pb is not None and pb <= max_pb:
        parts.append(f"priced at {pb:.2f}x book, a {(1 - pb) * 100:.0f}% discount to net asset value")
    if s["dividend_yield_pct"] and s["dividend_yield_pct"] >= 4:
        parts.append(f"paying a {s['dividend_yield_pct']:.1f}% trailing yield")
    if s["from_52w_high_pct"] is not None and s["from_52w_high_pct"] <= -25:
        parts.append(f"{abs(s['from_52w_high_pct']):.0f}% under its 52-week high")
    if not parts:
        if up is not None:
            return f"Fairly valued on consensus: {up:+.0f}% to the mean target of {cur}{s['target_mean']:.2f}; hold on the watchlist."
        return "No analyst target or usable book value from the data source; check the links before acting."
    if len(parts) > 1:
        parts = [", ".join(parts[:-1]) + ("," if len(parts) > 2 else "") + " and " + parts[-1]]
    sentence = parts[0]
    return sentence[0].upper() + sentence[1:] + "."


def gearing(tk):
    """Approximate REIT gearing: total debt / total assets from Yahoo's latest balance sheet (%).

    Close to the MAS aggregate leverage measure (regulatory limit 50%), though Yahoo's total debt
    includes lease liabilities, so treat it as approximate.
    """
    for get in (lambda: tk.quarterly_balance_sheet, lambda: tk.balance_sheet):
        try:
            bs = get()
        except Exception:  # noqa: BLE001
            continue
        if bs is None or bs.empty or "Total Debt" not in bs.index or "Total Assets" not in bs.index:
            continue
        for col in bs.columns:  # newest first; skip columns with gaps
            debt, assets = num(bs.loc["Total Debt", col]), num(bs.loc["Total Assets", col])
            if debt is not None and assets:
                return round(debt / assets * 100, 1), str(getattr(col, "date", lambda: col)())
    return None, None


def known_for(entry, info):
    """Short 'what is this company' line: your own text first, else Yahoo's description."""
    if entry.get("known_for"):
        return entry["known_for"]
    text = (info.get("longBusinessSummary") or "").strip()
    if not text:
        return ""
    text = re.sub(r",? together with its subsidiaries,?", "", text)
    # split at the first full stop that isn't part of "Inc.", "Ltd.", "S.A." and similar
    first = re.split(r"(?<!\bInc)(?<!\bLtd)(?<!\bCo)(?<!\bCorp)(?<!\bS\.A)(?<!\bN\.V)(?<!\bBhd)\.\s", text)[0].rstrip(".") + "."
    return first if len(first) <= 200 else first[:197].rsplit(" ", 1)[0] + "..."


def build_outlook(s, info):
    """Forward-looking line from growth data and analyst expectations (refreshed daily)."""
    parts = []
    rg, eg = num(info.get("revenueGrowth")), num(info.get("earningsGrowth"))
    if rg is not None:
        parts.append(f"revenue {rg * 100:+.0f}% year on year")
    elif eg is not None:
        parts.append(f"earnings {eg * 100:+.0f}% year on year")
    t, f = s["trailing_pe"], s["forward_pe"]
    if s["type"] == "reit":
        pass  # REIT P/E swings with property revaluations, so it says little about the outlook
    elif t and f and t > 0 and f > 0:
        g = (t / f - 1) * 100
        if g > 100:
            parts.append("analysts expect earnings to more than double next year")
        elif g >= 3:
            parts.append(f"analysts expect earnings to grow about {g:.0f}% over the next year")
        elif g <= -3:
            parts.append(f"analysts expect earnings to fall about {abs(g):.0f}% over the next year")
        else:
            parts.append("earnings expected to be roughly flat next year")
    elif f and f > 0 and (num(info.get("trailingEps")) or 0) < 0:
        parts.append("expected to return to profit over the next year")
    if s.get("gearing_pct") is not None:
        parts.append(f"gearing about {s['gearing_pct']:.0f}% of assets (MAS limit 50%)")
    rec, n = (s["recommendation"] or "").replace("_", " "), s["analyst_count"]
    if rec and rec != "none" and n:
        parts.append(f"{n} analysts rate it {rec}")
    if not parts:
        return "Not enough growth or analyst data for an outlook."
    out = "; ".join(parts)
    return out[0].upper() + out[1:] + "."


def score(s, min_upside, max_pb):
    """0-100 composite. Upside dominates; book discount and yield add; thin coverage discounts."""
    pts, signals = 0.0, []
    up, pb, y, n = s["upside_pct"], s["price_to_book"], s["dividend_yield_pct"], s["analyst_count"] or 0
    if up is not None:
        # Upside above 80% is usually a stale or outlier target: count at most 30 points and flag it.
        pts += max(0, min(up, 30 if up > 80 else 60)) * 1.0
        if up > 80:
            signals.append("Check target")
        if up >= min_upside:
            signals.append("Upside to target")
    if pb is not None and pb < 1:
        pts += (1 - pb) * 100 * (0.8 if s["type"] == "reit" else 0.5)
        if pb <= max_pb:
            signals.append("Below book")
    if y:
        pts += min(y, 8) * 1.5
        if y >= 5:
            signals.append("High yield")
    if s["from_52w_high_pct"] is not None and s["from_52w_high_pct"] <= -25:
        pts += 5
        signals.append("Off 52w high")
    gr = s.get("gearing_pct")
    if gr is not None and gr > 45:
        pts *= 0.5
        signals.append("High debt")
    elif gr is not None and gr >= 40:
        pts *= 0.8
        signals.append("Elevated debt")
    if up is not None and n < 3:
        pts *= 0.7
        signals.append("Thin coverage")
    return round(min(pts, 100), 1), signals


def analyse(entry, min_upside, max_pb):
    t = entry["ticker"]
    tk = yf.Ticker(t)
    info = with_retry(lambda: tk.info) or {}

    price = num(info.get("currentPrice")) or num(info.get("regularMarketPrice"))
    prev = num(info.get("previousClose")) or num(info.get("regularMarketPreviousClose"))
    if price is None:  # fall back to the last daily close
        hist = with_retry(lambda: tk.history(period="5d"))
        if not hist.empty:
            price = num(hist["Close"].iloc[-1])
            if len(hist) > 1:
                prev = num(hist["Close"].iloc[-2])

    book = num(info.get("bookValue"))
    pb = num(info.get("priceToBook"))
    if pb is None and price and book and book > 0:
        pb = price / book
    fin_cur, px_cur = info.get("financialCurrency"), info.get("currency")
    if fin_cur and px_cur and fin_cur != px_cur:
        pb = None  # e.g. ADRs: book value is in another currency, so Yahoo's P/B is unreliable
    if pb is not None and not (0.05 < pb < 60):  # currency mismatches give nonsense
        pb = None

    # trailingAnnualDividendYield is a fraction; dividendYield is already a percent in yfinance >= 0.2.54
    mismatch = bool(fin_cur and px_cur and fin_cur != px_cur)
    y = num(info.get("trailingAnnualDividendYield"))
    y = y * 100 if y is not None else None
    if mismatch or y is None:
        # ADRs (e.g. TSM): the trailing yield mixes home-currency dividends with the USD price,
        # so use Yahoo's own dividendYield, which is already a percent.
        y = num(info.get("dividendYield"))
    if y is not None and (y > 25 or (mismatch and y > 12)):
        y = None  # implausible: usually a currency mix-up or a one-off special dividend

    tgt = num(info.get("targetMeanPrice"))
    industry = info.get("industry") or ""
    etype = "reit" if "REIT" in industry.upper() else entry.get("type", "equity")
    ets = info.get("earningsTimestampStart") or info.get("earningsTimestamp")
    next_earn = None
    if isinstance(ets, (int, float)):
        d = datetime.fromtimestamp(ets, SGT).date()
        if d >= datetime.now(SGT).date():
            next_earn = d.isoformat()
    gear, gear_date = gearing(tk) if etype == "reit" else (None, None)
    s = {
        "ticker": t,
        "name": info.get("longName") or info.get("shortName") or t,
        "market": entry["market"],
        "exchange": info.get("exchange"),
        "currency": info.get("currency") or ("SGD" if entry["market"] == "SG" else "USD"),
        "theme": entry.get("theme", ""),
        "sector": info.get("sector") or "",
        "industry": industry,
        "type": etype,
        "next_earnings": next_earn,
        "gearing_pct": gear,
        "gearing_as_of": gear_date,
        "avg_volume": num(info.get("averageVolume")),
        "price": round(price, 3) if price else None,
        "change_1d_pct": pct(price, prev),
        "target_mean": round(tgt, 3) if tgt else None,
        "target_high": num(info.get("targetHighPrice")),
        "target_low": num(info.get("targetLowPrice")),
        "analyst_count": info.get("numberOfAnalystOpinions"),
        "recommendation": info.get("recommendationKey"),
        "upside_pct": pct(tgt, price),
        "book_value": book,
        "price_to_book": round(pb, 2) if pb else None,
        "forward_pe": round(num(info.get("forwardPE")), 1) if num(info.get("forwardPE")) else None,
        "trailing_pe": round(num(info.get("trailingPE")), 1) if num(info.get("trailingPE")) else None,
        "dividend_yield_pct": round(y, 2) if y else None,
        "market_cap": num(info.get("marketCap")),
        "from_52w_high_pct": pct(price, num(info.get("fiftyTwoWeekHigh"))),
        "note": entry.get("note", ""),
    }
    s["score"], s["signals"] = score(s, min_upside, max_pb)
    s["undervalued"] = (("Upside to target" in s["signals"]) or ("Below book" in s["signals"])) \
        and "High debt" not in s["signals"]
    s["thesis"] = build_thesis(s, min_upside, max_pb)
    s["known_for"] = known_for(entry, info)
    s["outlook"] = build_outlook(s, info)

    news = yf_news(tk)
    if len(news) < 2:
        short = s["name"].split(",")[0].replace(" Limited", "").replace(" Ltd", "")
        news += google_news(f'"{short}"', limit=3 - len(news))
    s["sources"] = news[:3] + reference_links(t, entry["market"])
    return s


def fx_usdsgd():
    try:
        h = yf.Ticker("SGD=X").history(period="5d")  # USD -> SGD
        return round(float(h["Close"].iloc[-1]), 4) if not h.empty else None
    except Exception:  # noqa: BLE001
        return None


def discover(market, max_price, min_mcap, min_vol, exclude, limit=40):
    """Find cheap-looking stocks outside the watchlist with Yahoo's free equity screener.

    Filters: price between a floor and max_price (local currency), a minimum market cap and
    average volume (to avoid illiquid micro-caps), and either P/E 0-15 or price/book under 1.
    Returns watchlist-style entries for the most liquid matches.
    """
    from yfinance import EquityQuery as Q
    if market == "US":
        where = [Q("eq", ["region", "us"]), Q("is-in", ["exchange", "NMS", "NYQ", "NGM", "NCM", "ASE"]),
                 Q("btwn", ["intradayprice", 1, max_price])]
    else:
        where = [Q("eq", ["region", "sg"]), Q("btwn", ["intradayprice", 0.05, max_price])]
    where += [Q("gte", ["intradaymarketcap", min_mcap]), Q("gte", ["avgdailyvol3m", min_vol]),
              Q("or", [Q("btwn", ["peratio.lasttwelvemonths", 0, 15]), Q("lt", ["pricebookratio.quarterly", 1])])]
    res = with_retry(lambda: yf.screen(Q("and", where), size=100, sortField="avgdailyvol3m", sortAsc=False))
    out = []
    for qd in (res or {}).get("quotes", []):
        sym = qd.get("symbol")
        if not sym or sym.upper() in exclude or qd.get("quoteType", "EQUITY") != "EQUITY":
            continue
        out.append({"ticker": sym, "market": market, "theme": "New find", "type": "equity", "note": ""})
        if len(out) >= limit:
            break
    return out


def holding_tickers():
    """Tickers from the private HOLDINGS_JSON secret, so everything you own is screened daily.

    Only the ticker symbols are used here. Quantities and costs never go into the public output
    or the logs; the Telegram step and your own browser use them privately.
    """
    raw = os.environ.get("HOLDINGS_JSON", "").strip()
    if not raw:
        return []
    try:
        return [h["ticker"].strip().upper() for h in json.loads(raw).get("stocks", []) if h.get("ticker")]
    except Exception:  # noqa: BLE001
        print("HOLDINGS_JSON is not valid JSON; ignoring it.", file=sys.stderr)
        return []


def previous(path):
    try:
        return json.loads(path.read_text())
    except Exception:  # noqa: BLE001
        return {}


# ---------------------------------------------------------------- main


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--watchlist", type=Path, default=DEFAULT_WATCHLIST)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--min-upside", type=float, default=25.0, help="%% upside to mean target to flag (default 25)")
    ap.add_argument("--max-pb", type=float, default=0.95, help="price/book at or below this flags (default 0.95)")
    ap.add_argument("--tickers", nargs="*", help="only run these tickers from the watchlist")
    ap.add_argument("--pause", type=float, default=1.2, help="seconds between tickers, to stay polite to Yahoo")
    ap.add_argument("--no-discover", action="store_true", help="skip the daily search for new cheap stocks")
    ap.add_argument("--max-price-us", type=float, default=20.0, help="new finds: max US price in US$ (default 20)")
    ap.add_argument("--max-price-sg", type=float, default=10.0, help="new finds: max SGX price in S$ (default 10)")
    ap.add_argument("--discover-top", type=int, default=8, help="new finds to keep per market (default 8)")
    a = ap.parse_args()

    watch = json.loads(a.watchlist.read_text())["stocks"]
    if a.tickers:
        wanted = {t.upper() for t in a.tickers}
        watch = [w for w in watch if w["ticker"].upper() in wanted]

    if not a.tickers:
        have = {w["ticker"].upper() for w in watch}
        extra = [t for t in holding_tickers() if t not in have]
        watch += [{"ticker": t, "market": "SG" if t.endswith(".SI") else "US", "theme": "", "type": "equity", "note": ""}
                  for t in extra]
        if extra:
            print(f"Also screening {len(extra)} extra tracked tickers")

    started = datetime.now(SGT)
    print(f"Screener run {started:%Y-%m-%d %H:%M} SGT, {len(watch)} tickers")
    rows, errors = [], []
    for i, w in enumerate(watch, 1):
        print(f"  [{i}/{len(watch)}] {w['ticker']}")
        try:
            r = analyse(w, a.min_upside, a.max_pb)
            if not r["theme"]:
                r["theme"] = r["sector"] or ("ETF" if "ETF" in r["name"].upper() or r["exchange"] == "PCX" else "Other")
            rows.append(r)
        except Exception as e:  # noqa: BLE001  keep going; one bad ticker shouldn't kill the run
            errors.append({"ticker": w["ticker"], "error": str(e)[:200]})
            print(f"    FAILED: {e}", file=sys.stderr)
        time.sleep(a.pause)

    prev = previous(a.out)
    prev_uv = {r["ticker"] for r in prev.get("stocks", []) if r.get("undervalued")}
    prev_disc = {r["ticker"] for r in prev.get("discoveries", [])}
    for r in rows:
        r["new_today"] = bool(prev) and r["undervalued"] and r["ticker"] not in prev_uv

    finds = []
    if not a.no_discover and not a.tickers:
        known = {w["ticker"].upper() for w in watch}
        for mkt, mx, mcap, vol in (("US", a.max_price_us, 300e6, 500_000), ("SG", a.max_price_sg, 150e6, 200_000)):
            try:
                cands = discover(mkt, mx, mcap, vol, known)
            except Exception as e:  # noqa: BLE001
                errors.append({"ticker": f"discover-{mkt}", "error": str(e)[:200]})
                print(f"  discovery {mkt} FAILED: {e}", file=sys.stderr)
                continue
            print(f"  discovery {mkt}: {len(cands)} candidates under {mx}")
            got = []
            for c in cands:
                try:
                    r = analyse(c, a.min_upside, a.max_pb)
                except Exception as e:  # noqa: BLE001
                    print(f"    {c['ticker']} FAILED: {e}", file=sys.stderr)
                    continue
                finally:
                    time.sleep(a.pause)
                r["theme"] = r["sector"] or "New find"
                r["new_today"] = r["ticker"] not in prev_disc
                if r["undervalued"] and r["price"] and r["price"] <= mx and "Check target" not in r["signals"]:
                    got.append(r)
            got.sort(key=lambda r: -(r["score"] or 0))
            finds += got[: a.discover_top]

    rows.sort(key=lambda r: (not r["undervalued"], -(r["score"] or 0)))
    ups = [r["upside_pct"] for r in rows if r["upside_pct"] is not None]
    payload = {
        "generated_at": started.isoformat(timespec="seconds"),
        "is_sample": False,
        "source": "Yahoo Finance via yfinance; news from Yahoo Finance and Google News",
        "criteria": {"min_upside_pct": a.min_upside, "max_price_to_book": a.max_pb,
                     "discover_max_price_us": a.max_price_us, "discover_max_price_sg": a.max_price_sg},
        "fx": {"USDSGD": fx_usdsgd()},
        "summary": {
            "count": len(rows),
            "undervalued": sum(r["undervalued"] for r in rows),
            "median_upside_pct": round(sorted(ups)[len(ups) // 2], 1) if ups else None,
            "us": sum(r["market"] == "US" for r in rows),
            "sg": sum(r["market"] == "SG" for r in rows),
        },
        "stocks": rows,
        "discoveries": finds,
        "errors": errors,
        "disclaimer": "Personal research tool. Not financial advice.",
    }

    if watch and not rows:
        print("Every ticker failed; keeping yesterday's screener.json untouched.", file=sys.stderr)
        return 1
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(json.dumps(payload, indent=2, ensure_ascii=False))
    # Same data as a script file, so docs/index.html also works when opened straight from disk (file://).
    a.out.with_suffix(".js").write_text("window.SCREENER_DATA = " + json.dumps(payload, ensure_ascii=False).replace("</", "<\\/") + ";\n")
    hist = a.out.parent / "history" / f"{started:%Y-%m-%d}.json"
    hist.parent.mkdir(parents=True, exist_ok=True)
    hist.write_text(json.dumps(payload, ensure_ascii=False))
    print(f"Wrote {a.out} ({len(rows)} ok, {len(errors)} failed, {payload['summary']['undervalued']} undervalued)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
