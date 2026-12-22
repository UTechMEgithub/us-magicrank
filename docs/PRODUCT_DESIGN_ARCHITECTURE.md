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
* Intraday prices or real-time data.
* Foreign private issuers that file in IFRS (20-F/40-F), since the pipeline reads US-GAAP data only.

## 3. Design

### 3.1 Data sources (free, no API keys)

| Need | Source | Notes |
|---|---|---|
| Universe (tickers, names, exchange) | `sec.gov/files/company_tickers_exchange.json` | Listings on NYSE, Nasdaq and Cboe; OTC is excluded. Also maps tickers to SEC CIK numbers. |
| Price, volume, display name, market cap | Yahoo Finance quote API (`query1.finance.yahoo.com/v7/finance/quote`, 200 tickers a call, with a session cookie and "crumb" token) | Unofficial but keyless; about 40 calls a night, with retries. Fallback: Yahoo's chart API (`/v7/finance/spark`, 20 tickers a call), which has prices but no market cap. A run aborts if fewer than 1,000 prices arrive. |
| Fundamentals and shares outstanding | SEC EDGAR XBRL **companyfacts**: the bulk `companyfacts.zip` (rebuilt nightly, about 1 GB+) in CI, or the per-company API `data.sec.gov/api/xbrl/companyfacts/CIK##########.json` locally | Official 10-K/10-Q figures. SEC fair-access policy: a User-Agent with contact details and at most 10 requests per second. |
| Sector and industry | SEC submissions (`data.sec.gov/submissions/CIK##########.json`): the SIC industry code, mapped to a broad sector (Finance, Real Estate, Energy, …) | Cached between runs (`.cache/sic.json` via `actions/cache`) and refreshed every 180 days, so only new companies are looked up. |

**Market cap** is Yahoo's company-wide figure, the same on every share class (BRK-A and BRK-B both show about $1.22T). When Yahoo has none, it is price × SEC shares outstanding from the latest 10-K/10-Q cover page. That fallback is unreliable for multi-class companies: the SEC data set doesn't carry their per-class counts in usable form (Berkshire's last usable count there is from 2011). When a company's share classes trade at very different prices (Berkshire A at about 1,500× B), each class's price is paired with its share count (highest price with the smallest count). Classes at similar prices (GOOGL/GOOG) use the main price for all shares. Preferred shares and warrants are ignored.

When a company has several listed share classes, it appears **once**, under the class with the highest dollar volume.

Until Dec 2026 the universe, prices, market caps and sectors came from the Nasdaq screener API. On Dec 17, 2026 nasdaq.com started refusing all connections from GitHub's servers, so the pipeline moved to the sources above.

### 3.2 Trailing-twelve-month (TTM) figures from XBRL
Filers report quarter and year-to-date (YTD) values in 10-Qs. Cash-flow items
such as D&A are often YTD only. 10-Ks report only the full year. For each
concept the pipeline:
1. Collects all duration facts and keeps the latest-filed value per (start, end).
2. Merges fallback concepts in priority order, so a company that switched tags (for example `SalesRevenueNet` → `RevenueFromContractWithCustomer…`) keeps a continuous history.
3. Derives single quarters: direct quarter facts first, then *longer YTD − shorter YTD* of the same fiscal year when they end one quarter apart. The last resort is *FY − (Q1+Q2+Q3)*. Lengths are measured in days (a quarter is 80–125 days), so 52/53-week years with 12- and 16-week quarters (Costco) work.
4. TTM ending at the latest reported date uses the first method that works:
   * the sum of four consecutive quarters;
   * **latest fiscal year + current YTD − prior-year YTD**, which still works when a 10-Q is missing from the SEC data set (seen for Cardinal Health, United Rentals and Con Edison).
5. The prior-year TTM (for growth) is computed the same way for the date one year earlier.
6. Every other figure (operating income, net income, D&A, tax) is computed for **exactly the same twelve months** as revenue. A figure whose tag stops earlier counts as missing; it is never mixed in from an older period.

A company whose latest reported period ended more than **280 days** ago is excluded as stale. That is long enough to tolerate two 10-Qs missing from the SEC data set, which happens for several utilities and REITs that file combined parent/subsidiary reports. The site flags any stock whose data is more than 200 days old.

#### Operating income when it isn't tagged
Many large non-financial companies (Eli Lilly, Merck, Pfizer, IBM, GE, Chevron, Nucor, Nike and others) don't report an `OperatingIncomeLoss` line. For them EBIT is derived, in order of preference:
1. pre-tax income + interest expense (or − net interest income). When pre-tax income isn't tagged, net income + income tax stands in for it.
2. the same without interest, when no current interest line is tagged;
3. revenue − total costs and expenses.

Each stock's `op_source` field records which one was used. Financial companies never get this derived EBIT. For banks, brokers and insurers interest is an operating cost, so adding it back would overstate profit. They use the definitions in section 3.6 instead.

Equity also accepts partners' capital and members' equity (MLPs and LLCs). Revenue also accepts utility, mining, oil and gas, healthcare and lease revenue tags.

#### Who is out of scope
Running `tools/diagnose.py` on the first run showed these remaining skips. All of them are intentionally out of scope:
* foreign private issuers filing IFRS, or annual-only 20-F/40-F reports;
* financial companies whose filings lack the line items in section 3.6 (some brokers and business-development companies);
* pre-revenue biotech, closed-end funds and ETFs (no XBRL financial statements);
* new listings and spin-offs with less than a year of history.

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
1. Keep the 500 largest qualifying companies by market cap (`--count`). A company that was in the previous ranking stays as long as it is still among the 550 largest that qualify (`--size-buffer 50`). Without this, a highly ranked company near the cutoff (White Mountains, about $5B, ranked #7) dropped out and came back on small price moves, and the trade plan sold and re-bought it. So the list can hold a few more than 500 stocks.
2. For each of the 11 metrics, rank all 500 (0 = best). Higher is better, except P/E, P/B and EV/EBITDA, where lower is better.
3. Score = mean(quality ranks) + mean(growth ranks) + mean(value ranks). Each bucket carries one-third of the weight.
4. Sort ascending: lowest score = rank #1.
5. **Buy** = top `buy_fraction` (25%). A stock that was in the previous run's Buy group but not this run's is added to `sold` with a timestamp. A stock is removed from `sold` when it re-enters the Buy group or after 90 days.

Differences from the original, kept deliberately small:
* Stocks are keyed by **ticker**, not company name (US names are not unique short codes).
* The original page sized positions on the top 20% but coloured the top 25%. The port uses 25% for both.
* The run refuses to publish if fewer than 300 stocks qualify (`--min-count`), so a broken data source can't wipe out the site. The original used `assert len == 500`.

### 3.6 Financial companies
The original ranks banks, NBFCs, insurers and asset managers in the same 500 as everyone else. screener.in supplies bank-specific figures for its columns, and banks typically land between ranks 240 and 400 because of their low returns on capital. The US version does the same with these definitions.

A company is treated as **financial** when its sector is Finance (SIC industry codes for banks, brokers, insurers and asset managers). It is also treated as financial when its sector is Real Estate, Miscellaneous or no sector, and its filings contain bank or insurer line items (deposits, interest-and-dividend income, premiums earned, policyholder benefits); this catches mortgage REITs. The line items alone aren't trusted for other sectors, because industrials such as GE (run-off insurance) report some of them too. The financial definitions apply only if it does **not** report an operating-income line. Companies that do, such as payment networks, are treated like any other company.

| Field | Financial definition |
|---|---|
| Sales | Interest & dividend income + non-interest income (gross, like screener.in's "Revenue" for banks). Falls back to total revenue (insurers: premiums + investment income) or revenue net of interest expense. |
| Operating profit | Pre-tax income (or net income + income tax). Interest is **not** added back. |
| EBITDA | = operating profit |
| EV | = market cap. Deposits, loans, cash and borrowings are the business itself, not financing. |
| ROCE / ROIC | Operating profit (after tax for ROIC) ÷ (equity + borrowed debt), deposits excluded |
| ROE, ROA, P/E, P/B, growth | Same as for other companies |

Financial companies go through the same screen and scoring. They are marked **FIN** on the site, and `financial: true` in `magicrank.json`.

### 3.7 Partnerships (Schedule K-1)
Publicly traded partnerships, mostly energy MLPs such as Cheniere Energy Partners and Enterprise Products Partners, send investors a Schedule K-1 instead of a Form 1099. That can mean late tax forms, state returns and, in retirement accounts, unrelated business taxable income. They stay in the ranking, marked **K-1** on the site and `partnership: true` in `magicrank.json`. The trade planner can skip them (`exclude_partnerships`).

The flag is best effort and based on the listing name: "L.P."/"LP" or "Units". Partners' capital in the filings isn't used, because corporations and REITs with partnership subsidiaries (Blackstone, UDR, Regency Centers) report it too. A few companies are legally partnerships but taxed as corporations and send a 1099; known ones are listed in `TAXED_AS_CORPORATION` (Plains GP Holdings). The broker's order screen has the final word: Fidelity, for example, shows an MLP warning before you place the order. Add anything the flag misses to the planner's `exclude_tickers`.

## 4. Architecture

```mermaid
flowchart LR
  subgraph GA["GitHub Actions: MagicRank workflow, weekdays 11:17 UTC"]
    A[rank.py] -->|prices| N[(Yahoo Finance quotes)]
    A -->|tickers, industries| X[(SEC tickers and submissions)]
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
| `us_data.py` | Downloads (SEC, Yahoo), universe building, market cap, XBRL parsing, TTM derivation, metric computation. Pure functions where possible. |
| `rank.py` | CLI and orchestration: screen, size filter, scoring, sold tracking, output with a safety guard. `--metrics-file` re-ranks from cached metrics without any network calls. |
| `index.html` | Static UI with no build step (jQuery 3.7, DataTables 1.13, Bootstrap 4 from CDNs). Loads `magicrank.json` by relative path, so it works as a user site (`<user>.github.io`) or a project site (`<user>.github.io/<repo>`). |
| `rebalance.py` | Local rebalancing plan from a broker CSV. Standard library only. |
| `tests/` | Offline unit tests with synthetic SEC facts. They cover quarter derivation (incl. 52/53-week years and missing 10-Qs), TTM, the EBIT fallback, metrics, screen, ranking, sold tracking and the CLI. |
| `tools/diagnose.py` | Explains skipped companies: groups skip reasons, lists the largest affected companies with the US-GAAP labels they use instead, and optionally dumps raw revenue facts per ticker. |
| `.github/workflows/magicrank.yml` | Nightly job: test → rank → commit only if the file changed. |
| `.github/workflows/tests.yml` | Runs the tests on every push and PR. |
| `.github/workflows/diagnose.yml` | Manual: runs the ranking without publishing, then `tools/diagnose.py`. Optional input `dump` = comma-separated tickers. Output is in the job log. |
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
    "price": 12.34, "period_end": "2026-09-30", "op_source": "OperatingIncomeLoss", "financial": false,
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
| Yahoo or SEC unreachable or changed | The job fails before writing (fewer than 1,000 prices also counts as failing). The site keeps yesterday's file. |
| Too few qualifying stocks | Aborts without writing (`--min-count`). |
| One malformed filing | That company is skipped. The reason is written to `.cache/skipped.json`, which is uploaded as the run's **diagnostics** file. Run the **Diagnose** workflow for a full explanation. |
| No change in the ranking on a scheduled run | The run **fails** after committing nothing. Prices move every trading day, so an unchanged ranking means stale source data. Expect a false alarm on US market holidays. |
| SEC bulk file stops updating | Aborts without writing when the median latest filing period is more than 180 days old (`--max-median-age`). Normally it is 60–150 days. |
| Many large companies vanish at once (more than 10 whose market cap was at least twice the cutoff) | Aborts without writing (`--max-large-departures`): a data problem, not real exits. The faulty Dec 21, 2026 run had 19 such departures; a normal day has 0–2. |
| Several of your holdings vanish at once (more than 3) | The trade plan has no trades that day (`max_missing` in the planner). |
| Workflow stops running entirely (disabled, scheduler outage) | No failure email is possible. The site shows a warning banner once the data is more than 100 hours old (the normal gap is up to about 80 hours, Saturday to Tuesday). |

### 4.6 Alerts
GitHub emails the user GitHub records as triggering the scheduled runs (the repository owner here) when a run fails. Every guard above ends in a failed run, so that email is the main alert. It requires email to be on for Actions in GitHub's notification settings. GitHub can also disable scheduled workflows in repositories without recent activity; re-enable it from the Actions tab if that happens.

### 4.7 Security
* No credentials are needed. The original committed screener.in session cookies in plain text. **Do not copy them into the new repo.**
* The workflow token has `contents: write` only, to push `magicrank.json`.

### 4.8 Known limitations and ideas
* XBRL tagging varies between companies. A derived EBIT (section 3.2) is close to, but not identical with, a reported operating income.
* The SEC bulk data set occasionally lacks individual 10-Qs, so some companies' figures lag by a quarter or two. They are flagged on the site.
* Yahoo's quote API is public but undocumented, and could block GitHub's servers as Nasdaq did. The fallback would be an official market-data API with a free key, such as Massive (formerly Polygon), whose grouped-daily endpoint returns every US closing price in one call. Only `download_prices()` would change.
* Ideas: multi-year quality/growth metrics (as `old_rank.py` used), sector-neutral ranking, a back-test of the Buy basket against the S&P 500, a CSV download button.
