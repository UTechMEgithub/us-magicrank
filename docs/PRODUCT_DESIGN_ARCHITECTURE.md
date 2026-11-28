# US MagicRank: Product, Design and Architecture

US MagicRank is a static website, refreshed every night, that ranks the 500 largest
**profitable and growing** US-listed companies on quality, growth and valuation.
It is a port of [magicray/magicray.github.io](https://github.com/magicray/magicray.github.io)
(live at <https://magicray.github.io>), which does the same for the Indian market.

> For research and education only. This is not investment advice.

---

## 1. Background: how the original works

| Piece | What it does |
|---|---|
| `rank.py` | Scrapes screen #290555 ("universe") from **screener.in**, authenticating with a session cookie that is hardcoded in the file. The screen returns Indian stocks with positive returns, growth, valuations and margins and a market cap above ₹5,000 Cr. The script keeps the 500 largest, ranks them on 11 metrics, and writes `magicrank.json`. |
| `.github/workflows/magicrank.yml` | Cron at 23:00 UTC every day. Runs `rank.py` and commits `magicrank.json` back to `master`. |
| `pages-build-deployment` | Not a file in the repo. GitHub creates this workflow automatically when Pages is set to *Deploy from a branch*, and runs it on every push. The nightly commit therefore republishes the site. |
| `index.html` | The whole website: a static jQuery + DataTables page that fetches `magicrank.json`. It shows the ranked table (top 25% green/"Buy", the rest red/"Sell"), the median of each metric for each group, a "Recently Sold" list, and an amount box that works out share quantities. |
| `buysell.py` | Rebalancing calculator for an ICICI Direct holdings CSV. It is now broken because it reads a `symbol` key that `magicrank.json` no longer has. |
| `icicidirect.py` | Selenium script that places buy orders on the ICICI Direct website. |
| `old_rank.py`, `old_magicrank.json`, `tmp.magicrank.json`, `quality`, `screener/*.txt`, `2021_all_funds.txt` | Leftovers: an earlier 5-screen version that weighted value at 50%, saved screener.in query text, and a list of 2021 Indian mutual-fund returns (benchmark notes). |

**The real external dependency is screener.in**, a paid Indian fundamentals
site. The GitHub Pages workflow only publishes. screener.in has no US
coverage, so a US port needs its own data pipeline. That pipeline is most of
the work in this project.

## 2. Product

### Purpose
Give a long-term investor a simple, transparent, mechanical shortlist. The
question it answers: *"Among large US companies that are clearly profitable
and growing, which offer the best mix of quality, growth and price right now?"*

### Users
* A do-it-yourself investor running an equal-weight "quality + growth + value" basket.
* Anyone who wants a quick snapshot of how large US companies compare on fundamentals.

### Features (same as the original)
1. A ranked table of the 500 largest qualifying stocks, refreshed every weekday.
2. Buy/Sell split: the top 25% are shown green ("Buy"), the rest red ("Sell").
3. Median of every metric for the Buy group, the Sell group and all stocks.
4. Live search by ticker, name or sector.
5. Position sizing: enter a USD amount to see the share quantity for each Buy stock at equal weight.
6. "Recently sold": stocks that dropped out of the Buy group in the last 90 days, grouped by week. A ticker in **bold** has left the 500 entirely.
7. `rebalance.py`: a command-line calculator that compares your holdings CSV with the ranking. It prints a plan and never trades.

### Non-goals
* Placing trades (`icicidirect.py` is not ported).
* Banks, insurers and other companies without an operating-income line. They fail the screen naturally, as most banks did on screener.in.
* Intraday prices or real-time data.
* Foreign private issuers that file in IFRS (20-F/40-F), since the pipeline reads US-GAAP data only.

## 3. Design

### 3.1 Data sources (free, no API keys)

| Need | Source | Notes |
|---|---|---|
| Universe, price, market cap, sector | Nasdaq stock screener JSON (`api.nasdaq.com/api/screener/stocks?download=true`) | One request returns every NYSE, NASDAQ and AMEX listing. Needs browser-like headers. |
| Ticker → SEC CIK | `sec.gov/files/company_tickers.json` | |
| Fundamentals | SEC EDGAR XBRL **companyfacts**: the bulk `companyfacts.zip` (rebuilt nightly, about 1 GB+) in CI, or the per-company API `data.sec.gov/api/xbrl/companyfacts/CIK##########.json` locally | Official figures from 10-K and 10-Q filings. SEC fair-access policy: a User-Agent with contact details and at most 10 requests per second. |
| Shares outstanding | `dei:EntityCommonStockSharesOutstanding` from the latest cover page | Summed across share classes. Market cap = price × total shares, falling back to Nasdaq's market cap. |

When a company has several listed share classes (GOOG/GOOGL, BRK-A/BRK-B), it appears **once**, under
the class with the highest dollar volume.

### 3.2 Trailing-twelve-month (TTM) figures from XBRL
Filers report 3-month and year-to-date (YTD) values in 10-Qs. Cash-flow items
such as D&A are often YTD only. 10-Ks report only the full year. For each
concept the pipeline:
1. Collects all duration facts and keeps the latest-filed value per (start, end).
2. Merges fallback concepts in priority order, so a company that switched tags (for example `SalesRevenueNet` → `RevenueFromContractWithCustomer…`) keeps a continuous history.
3. Derives discrete quarters: direct 3-month facts first, then *(N+3)-month YTD − N-month YTD* with the same fiscal-year start (this gives Q2, Q3 and Q4). The last resort is *FY − (Q1+Q2+Q3)*.
4. Takes the latest **8 consecutive** quarters. TTM is the newest 4; the prior-year TTM is the 4 before them.

A company whose latest quarter ended more than 200 days ago is excluded as stale.

### 3.3 Metric definitions (India → US mapping)

| Bucket | Original screener.in field | US definition |
|---|---|---|
| Quality | ROE | TTM net income ÷ average equity (latest and one year earlier) |
| | ROA (12M) | TTM net income ÷ average total assets |
| | ROCE | TTM operating income (EBIT) ÷ (total assets − current liabilities) |
| | ROIC | TTM EBIT × (1 − effective tax rate) ÷ (equity + debt − cash). Tax rate clamped to 0–50%, default 21%. |
| Growth | Sales growth | TTM revenue vs. the TTM a year earlier, % |
| | Profit growth | TTM net income vs. the prior TTM (prior must be > 0) |
| | Operating profit growth | TTM operating income vs. the prior TTM (prior must be > 0) |
| Value | P/E | Market cap ÷ TTM net income |
| | P/B (CMP/BV) | Market cap ÷ latest equity |
| | EV/EBITDA | (Market cap + debt − cash and short-term investments) ÷ (TTM EBIT + D&A) |
| | Earnings yield | TTM EBIT ÷ EV, % (the same definition screener.in uses) |

Debt = long-term debt + current portion + short-term borrowings and commercial paper.

### 3.4 Screen (the original's `SCREENER` text, translated)
All must hold: ROA, ROE, ROIC, ROCE > 0; sales, profit and operating-profit growth > 0;
earnings yield, P/E, P/B, EV/EBITDA > 0; equity > 0; net income > 0;
**sales > operating income > net income**; market cap > **$1B** (`--min-mcap`).
The original's ₹5,000 Cr floor is about $0.6B. The ranking keeps only the
largest 500 anyway, so the floor rarely matters.

### 3.5 Ranking method
Same as the original `rank.py`:
1. Keep the 500 largest qualifying companies by market cap (`--count`).
2. For each of the 11 metrics, rank all 500 (0 = best). Higher is better, except P/E, P/B and EV/EBITDA, where lower is better.
3. Score = mean(quality ranks) + mean(growth ranks) + mean(value ranks). Each bucket carries one-third of the weight.
4. Sort ascending: lowest score = rank #1.
5. **Buy** = top `buy_fraction` (25%). A stock that was in the previous run's Buy group but not this run's is added to `sold` with a timestamp. A stock is removed from `sold` when it re-enters the Buy group or after 90 days.

Differences from the original, kept deliberately small:
* Stocks are keyed by **ticker**, not company name (US names are not unique short codes).
* The original page sized positions on the top 20% but coloured the top 25%. The port uses 25% for both.
* The run refuses to publish if fewer than 300 stocks qualify (`--min-count`), so a broken data source can't wipe out the site. The original used `assert len == 500`.

## 4. Architecture

```mermaid
flowchart LR
  subgraph GA["GitHub Actions: MagicRank workflow, weekdays 11:17 UTC"]
    A[rank.py] -->|universe, prices| N[(Nasdaq screener API)]
    A -->|ticker to CIK| T[(SEC company_tickers.json)]
    A -->|fundamentals| S[(SEC companyfacts.zip)]
    A --> J[magicrank.json]
    J -->|git commit and push| R[(main branch)]
  end
  R -->|push triggers| P["pages-build-deployment (automatic)"]
  P --> W["GitHub Pages: index.html + magicrank.json"]
  U[Browser] --> W
  U -. optional .-> C[rebalance.py on your machine]
```

### 4.1 Components

| File | Responsibility |
|---|---|
| `us_data.py` | Downloads (Nasdaq, SEC), universe building, XBRL parsing, TTM derivation, metric computation. Pure functions where possible. |
| `rank.py` | CLI and orchestration: screen, size filter, scoring, sold tracking, output with a safety guard. `--metrics-file` re-ranks from cached metrics without any network calls. |
| `index.html` | Static UI with no build step (jQuery 3.7, DataTables 1.13, Bootstrap 4 from CDNs). Loads `magicrank.json` by relative path, so it works as a user site (`<user>.github.io`) or a project site (`<user>.github.io/<repo>`). |
| `rebalance.py` | Local rebalancing plan from a broker CSV. Standard library only. |
| `tests/` | Offline unit tests with synthetic SEC facts. They cover quarter derivation, TTM, metrics, screen, ranking, sold tracking and the CLI. |
| `.github/workflows/magicrank.yml` | Nightly job: test → rank → commit only if the file changed. |
| `.github/workflows/tests.yml` | Runs the tests on every push and PR. |
| `.nojekyll` | Serves files as-is (no Jekyll build step). |

### 4.2 `magicrank.json` schema
```jsonc
{
  "date": 1795755001,               // unix time of the run
  "buy_fraction": 0.25,
  "currency": "USD",
  "units": "USD millions; ratios and growth in percent",
  "sold": {"TICKER": 1795755001},   // left the buy group within 90 days
  "sources": ["..."],
  "url": "docs/PRODUCT_DESIGN_ARCHITECTURE.md#ranking-method",
  "data": [{
    "rank": 1, "score": 123.4,
    "ticker": "XYZ", "name": "...", "cik": 123, "sector": "...", "industry": "...",
    "price": 12.34, "period_end": "2026-09-30",
    "mcap": 0, "ev": 0, "sales": 0, "op_profit": 0, "net_profit": 0, "ebitda": 0, "equity": 0,
    "roe": 0, "roa": 0, "roce": 0, "roic": 0,
    "sales_growth": 0, "profit_growth": 0, "op_profit_growth": 0,
    "pe": 0, "pb": 0, "ev_ebitda": 0, "earnings_yield": 0
  }]
}
```

### 4.3 Schedule
The job runs at 11:17 UTC, Tuesday to Saturday. By then the previous US
session has closed (21:00 UTC), so prices are final, and SEC has rebuilt the
bulk file overnight. The minute is off the hour because GitHub delays jobs
scheduled at :00. GitHub disables scheduled workflows after 60 days without
repository activity. The nightly commit counts as activity whenever the
ranking changes.

### 4.4 Configuration
* **Repository variable** `SEC_USER_AGENT` (Settings → Secrets and variables → Actions → Variables), for example `Jane Doe jane@example.com`. It is required by the SEC and is not secret.
* CLI flags on `rank.py`: `--count`, `--min-count`, `--min-mcap`, `--universe-min-mcap`, `--buy-fraction`, `--facts bulk|api`, `--cache`, `--metrics-file`.

### 4.5 Failure modes

| Failure | Behaviour |
|---|---|
| Nasdaq or SEC unreachable or changed | The job fails before writing. The site keeps yesterday's file. |
| Too few qualifying stocks | Aborts without writing (`--min-count`). |
| One malformed filing | That company is skipped. The reason is written to `.cache/skipped.json`. |
| No change in the ranking | Nothing is committed and the Pages deploy is skipped. |

### 4.6 Security
* No credentials are needed. The original committed screener.in session cookies in plain text. **Do not copy them into the new repo.**
* The workflow token has `contents: write` only, to push `magicrank.json`.

### 4.7 Known limitations and ideas
* XBRL tagging varies between companies. Some legitimate companies are skipped because of missing or unusual tags (see `skipped.json`).
* The Nasdaq endpoint is public but undocumented. If it starts blocking runners, alternatives are a paid API (Financial Modeling Prep, Polygon, Tiingo) or SEC shares × end-of-day prices from another feed. Only `download_nasdaq_universe()` would change.
* Ideas: multi-year quality/growth metrics (as `old_rank.py` used), sector-neutral ranking, a back-test of the Buy basket against the S&P 500, a CSV download button.
