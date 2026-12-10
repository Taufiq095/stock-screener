# Daily US + SGX undervalued-stock screener

A small personal "financial agent" that runs every weekday at 7:30 AM Singapore time, screens a US and SGX watchlist for undervalued names, and refreshes a dashboard you read at 8:00 AM.

> Personal research tool, not financial advice. Analyst targets are opinions that change, and free Yahoo data can be late, missing or wrong (especially for smaller SGX names). Check the source links before you put money in.

## What's in this folder

```
agent/screener_agent.py      the daily data-gathering agent (Python)
agent/health_check.py        the monthly portfolio health check + AI review (Telegram only)
agent/watchlist.json         your tickers, themes and catalyst notes; edit freely
docs/index.html              the dashboard (Tailwind, one file)
docs/data/screener.json      today's output (starts as SAMPLE data until the first real run)
docs/data/screener.js        same data, so index.html also works when opened from disk
docs/data/history/           one dated JSON per run
.github/workflows/daily-screener.yml   the 7:30 AM SGT schedule
.github/workflows/monthly-health-check.yml   10 AM SGT on the 1st of each month
requirements.txt
```

## How the agent decides "undervalued"

For each ticker it pulls price, mean/low/high analyst target, number of analysts, recommendation, book value, P/B, forward P/E, trailing yield and 52-week high from Yahoo Finance (`yfinance`), plus up to three recent headlines (Yahoo first, Google News RSS as a fallback for thin SGX coverage).

A stock is flagged **undervalued** when either:

* upside to the mean analyst **12-month** price target is at least **25%** (`--min-upside`), or
* price is at or below **0.95x book value** (`--max-pb`), which matters most for REITs.

The **score (0 to 100)** weights upside most, then book discount (more for REITs), yield, and being 25%+ below the 52-week high. Names with fewer than three analysts are discounted 30%, because one stale target can create fake upside. The **thesis** column is generated from those numbers; your own `note` from `watchlist.json` is shown under it as the catalyst.

## Daily new finds (cheap stocks outside your watchlist)

After the watchlist, the agent uses Yahoo's free equity screener to search **every** US and SGX stock for new ideas:

* price under **US$20** (US) or **S$10** (SGX); change with `--max-price-us` / `--max-price-sg`
* market value at least US$300M / S$150M and average volume at least 500k / 200k shares a day, so you can actually trade them and they aren't shell companies
* either a P/E between 0 and 15 or a price below book value

The 40 most-traded matches per market are then run through the same checks as your watchlist. Up to 8 per market that pass the undervalued rules (and don't have a suspicious 80%+ target) appear in the **New finds** section of the dashboard, tagged "New today" the first time they show up. Turn it off with `--no-discover`.

Low-priced stocks are not cheaper in value terms by default; they are usually smaller, more volatile and followed by fewer analysts. Treat new finds as research leads.

## Step 1: run it once on your computer

You need Python 3.10 or newer.

```bash
cd stock-screener
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python agent/screener_agent.py --tickers CRWD D05.SI C38U.SI   # quick 3-ticker test
python agent/screener_agent.py                                   # full watchlist, about 1 minute
```

Then open `docs/index.html` in your browser. The magenta "Sample data" banner disappears once real data is loaded.

## Step 2 (recommended): automate with GitHub Actions + GitHub Pages, free

This runs in GitHub's cloud, so your computer can be off, and the dashboard gets a permanent URL you can open on your phone.

1. **Create a repository** on github.com (for example `stock-screener`). Free GitHub Pages needs a **public** repo, which means your watchlist and data are visible to anyone with the link. If you want it private, see "Private option" below.
2. **Upload this folder** to it, keeping the folder structure (`.github/workflows/...` must be at the repo root). From a terminal:
   ```bash
   cd stock-screener
   git init && git add . && git commit -m "Screener"
   git branch -M main
   git remote add origin https://github.com/<you>/stock-screener.git
   git push -u origin main
   ```
3. **Allow the workflow to commit**: repo **Settings → Actions → General → Workflow permissions → Read and write permissions → Save**.
4. **Turn on Pages**: **Settings → Pages → Build and deployment → Source: GitHub Actions**.
5. **Run it once by hand**: **Actions tab → Daily stock screener → Run workflow**. After about two minutes the run shows a link to your dashboard, `https://<you>.github.io/stock-screener/`. Bookmark it.

### The schedule

```yaml
- cron: "30 23 * * 0-4"
```

GitHub's cron is in **UTC**. Singapore is UTC+8 with no daylight saving, so 23:30 UTC is 07:30 SGT the *next* day, and Sunday to Thursday in UTC is Monday to Friday mornings in Singapore. US markets close at 4 or 5 AM SGT, so the 7:30 run picks up the final US closing prices and the SGX pre-open picture.

**Timing caveat:** GitHub starts scheduled jobs on a best-effort basis, usually within 5 to 15 minutes, occasionally later at busy times (the top of the hour is busiest, which is why this uses :30). The run itself takes about 2 minutes. If you want to be certain it's ready by 8:00, either move the cron earlier (`"0 23 * * 0-4"` = 7:00 SGT) or use the exact-time trigger below.

### Backup runs

GitHub sometimes skips scheduled runs entirely (it did on the first morning). The workflow therefore also schedules backups at 07:50 and 08:20 SGT. A backup checks whether today's screen already exists and exits in seconds if so, so you never get duplicate Telegram messages.

### Exact-time trigger (optional, free): cron-job.org

1. On GitHub: **Settings (your profile) → Developer settings → Fine-grained personal access tokens → Generate**. Repository access: only `stock-screener`. Permissions: **Actions: Read and write**. Copy the token.
2. On cron-job.org (free account), create a job:
   * URL: `https://api.github.com/repos/<you>/stock-screener/actions/workflows/daily-screener.yml/dispatches`
   * Method: **POST**; Body: `{"ref":"main"}`
   * Headers: `Authorization: Bearer <token>`, `Accept: application/vnd.github+json`, `Content-Type: application/json`
   * Schedule: 07:30, Monday to Friday, time zone **Asia/Singapore**.
3. Remove the `schedule:` block from the workflow so it doesn't run twice.

### Make.com instead of cron-job.org

Make.com can't run Python itself, but it can fire the same trigger: create a scenario with an **HTTP → Make a request** module using the URL, method, headers and body above, and set the scenario schedule to "Every day" at 07:30, days Mon to Fri, with your Make time zone set to Singapore. The free plan's operations are more than enough for one call a day. Useful if you later want Make to also email or Telegram you the top three picks.

### Things that keep it healthy

* GitHub pauses scheduled workflows in a public repo after **60 days without repository activity**. The daily data commit counts as activity, so this normally never triggers; if a run fails for weeks, re-enable it from the Actions tab.
* If every ticker fails (for example, Yahoo is rate-limiting), the agent leaves yesterday's file in place and the dashboard shows a "more than 30 hours old" warning instead of going blank.
* You get an email from GitHub when a run fails.

### Private option

Keep the repo private and skip Pages: each morning the workflow still commits `docs/data/screener.json`. Pull it (`git pull`) or download the repo and open `docs/index.html` locally, or use the dashboard's "Load a different screener.json" box. (Pages on private repos needs a paid GitHub plan.)

## Alternative: run it on your own computer with cron

Only works if the computer is awake at 7:30.

**macOS or Linux** (`crontab -e`, and make sure your system time zone is Singapore):

```cron
30 7 * * 1-5 cd /path/to/stock-screener && .venv/bin/python agent/screener_agent.py >> screener.log 2>&1
```

On a Mac, also allow cron Full Disk Access (System Settings → Privacy & Security), and set **Energy → Schedule → Wake** to 7:25 on weekdays if the Mac sleeps overnight.

**Windows** Task Scheduler: Create Basic Task → Weekly, Mon to Fri, 7:30 AM → Start a program: `C:\path\to\stock-screener\.venv\Scripts\python.exe`, arguments `agent\screener_agent.py`, start in `C:\path\to\stock-screener`. Tick "Wake the computer to run this task".

Then open `docs/index.html` at 8:00; it reads `docs/data/screener.js`, so no web server is needed.

## Telegram morning summary (free)

After each run the workflow sends you the top 5 watchlist picks and top 5 new finds on Telegram, with a link to the dashboard.

1. In Telegram, open **@BotFather**, send `/newbot`, pick a name and a username ending in `bot`. Copy the **token** it gives you (looks like `123456:ABC-...`). Keep it private.
2. Open your new bot and press **Start** (or send it "hi"). Bots can only message people who wrote to them first.
3. In a browser, open `https://api.telegram.org/bot<TOKEN>/getUpdates` (paste your token). Find `"chat":{"id":123456789` — that number is your **chat ID**.
4. In the repo: **Settings → Secrets and variables → Actions → New repository secret**. Add `TELEGRAM_BOT_TOKEN` (the token) and `TELEGRAM_CHAT_ID` (the number).
5. **Actions → Daily stock screener → Run workflow** to get a test message.

Secrets are encrypted and never visible in the public repo or the logs. Without them the step is skipped.

## Monthly portfolio health check (Telegram, private)

On the 1st of every month at about 10 AM SGT, a second workflow checks what you own and sends a report to Telegram.
It uses the same `HOLDINGS_JSON` secret as the daily run. Nothing goes on the public dashboard or into the Actions log.

**What it checks**

* **Weights**: each stock's share of your whole portfolio (stocks + funds), the split by sector and by US / SG / funds.
  A stock above 10% is "large", above 15% "too big"; a sector above 30% is flagged (diversified funds/ETFs don't count).
* **Winners and losers** by profit or loss since you bought.
* **🔎 Review this**: holdings whose story may be weakening, with the reason:
  analysts' average target cut 10%+ in a month, repeated target cuts or downgrades in 90 days, a "sell" consensus,
  profit forecasts cut 10%+ in 90 days, earnings down 20%+ or revenue down 10%+ year on year,
  dividends paid down 20%+ on the year before, REIT gearing at 40%+ or up 3+ points in a month,
  or down 30%+ over a year and still under its 200-day average.
* **Other notes**: small positions (under 1%) that are down more than 40%, and prices already well above analysts' targets.

A flag is a prompt to look, not a sell signal. All thresholds are plain numbers at the top of `agent/health_check.py`.

**Ask Claude for advice, free**: the report ends with a `portfolio-check-YYYY-MM.txt` file on Telegram. It holds ready-made
instructions plus all the numbers. Open it, copy everything and paste it into a Claude chat (or share the file to the Claude app),
and Claude suggests Hold / Add / Trim / Review / Consider selling for each stock. The dashboard's **My portfolio** section has a
**Copy for Claude** button that builds a lighter version from today's data any day.

**Automatic AI review via the API (optional, paid)**: with an `ANTHROPIC_API_KEY` secret, Claude (Opus 5.5) reads the findings and suggests, for each
stock, **Hold / Add / Trim / Review / Consider selling** with a one-line reason and what to watch next month, plus the top
1-3 things to do. It is told to default to Hold and to suggest a trade only when the data gives a clear reason.
Each run costs about US$0.30-0.60 (the message shows the actual cost). The findings are sent to Anthropic's API for this.

To turn the AI review on:
1. Create an API key at [platform.claude.com](https://platform.claude.com/) (Settings → API keys) and add some credit.
   Setting a low monthly spend limit there (e.g. US$5) is a good safety net.
2. In the repo: **Settings → Secrets and variables → Actions → New repository secret**, name `ANTHROPIC_API_KEY`, paste the key.
3. **Actions → Monthly portfolio health check → Run workflow** to get one now.

Without the key you still get the full health check, just without the AI part.
General guidance, not personal financial advice.

## Customising

* **Watchlist**: edit `agent/watchlist.json`. Use Yahoo symbols (`.SI` for SGX). `type: "reit"` makes P/B count more. `note` is your own catalyst line.
* **Thresholds**: add flags to the workflow's run line, e.g. `python agent/screener_agent.py --min-upside 20 --max-pb 0.9`.
* **Rate limits**: if you add many tickers and see `429 Too Many Requests`, raise `--pause` to 2 or 3 seconds.

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| Dashboard still shows "Sample data" | The first run hasn't finished, or Pages isn't set to "GitHub Actions". Check the Actions tab. |
| "No target" for an SGX name | Yahoo has no consensus for it. It can still qualify on P/B. |
| A REIT shows no P/B | Yahoo's book value was missing or in another currency, so the agent dropped it rather than show a wrong number. |
| Push step fails with 403 | Workflow permissions aren't set to "Read and write" (Step 2.3). |
| Run starts at 7:50 instead of 7:30 | GitHub scheduler delay; use the cron-job.org trigger. |
