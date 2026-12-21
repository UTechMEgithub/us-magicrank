# US MagicRank

A nightly ranking of the 500 largest **profitable and growing** US companies on
**quality** (ROE, ROCE, ROIC, ROA), **growth** (sales, profit and operating-profit
growth) and **value** (P/E, P/B, EV/EBITDA, earnings yield). It is published as a
static GitHub Pages site.

This is a US-market port of [magicray/magicray.github.io](https://github.com/magicray/magicray.github.io).
It is an independent repository and uses free data: SEC EDGAR for the stock
list, industries and fundamentals, and Yahoo Finance for prices.

Full write-up: [docs/PRODUCT_DESIGN_ARCHITECTURE.md](docs/PRODUCT_DESIGN_ARCHITECTURE.md)

> For research and education only. This is not investment advice.

## How it works
1. `rank.py` (run by GitHub Actions every weekday) downloads the universe and filings, computes TTM metrics, screens, ranks and writes `magicrank.json`.
2. The workflow commits `magicrank.json`. GitHub's automatic `pages-build-deployment` then republishes the site.
3. `index.html` renders the table in the browser.

## Setup (new repository)
1. Push this folder to a new GitHub repository. Name it `<username>.github.io` for a root site, or anything else for `<username>.github.io/<repo>/`.
2. **Settings → Pages** → Source: *Deploy from a branch* → `main` / `(root)`.
3. **Settings → Secrets and variables → Actions → Variables** → add `SEC_USER_AGENT`, for example `Jane Doe jane@example.com`. The SEC requires a contact User-Agent.
4. **Actions → MagicRank → Run workflow** to publish the first ranking.

## Run locally
```bash
pip install -r requirements.txt
export SEC_USER_AGENT="Jane Doe jane@example.com"
python rank.py --facts api          # per-company SEC API with cache in .cache/
python rank.py                      # or the nightly bulk zip (~1 GB download)
python -m http.server               # then open http://localhost:8000
python -m unittest discover -s tests -v
```
Re-rank from cached metrics without any network calls: `python rank.py --metrics-file .cache/metrics.json`.

Rebalancing plan from a broker holdings CSV (it prints a plan and never trades):
```bash
python rebalance.py holdings.csv 100000 --symbol-col Symbol --value-col "Market Value"
```

## Daily trade plan (optional)
`planner.py` turns the ranking into a daily plan for a "buy the top 100, hold while in the top 125" strategy: up to 5 trades a day, sells first, equal-dollar positions. It runs in a separate **private** repository that holds your positions; see the `us-magicrank-portfolio` template described in `planner.py`. Each weekday it posts the plan as a GitHub issue, which GitHub emails to you. Ticking a trade after you place it at your broker records it. It never contacts a broker.

## Files
| File | Purpose |
|---|---|
| `rank.py` | Screen, rank, track sells, write `magicrank.json` |
| `us_data.py` | SEC and Yahoo downloads, XBRL → TTM metrics |
| `index.html` | The website |
| `rebalance.py` | Local rebalancing calculator |
| `planner.py` | Daily trade plan (max N trades/day) and trade recording for the private portfolio repo |
| `tests/` | Offline unit tests |
| `.github/workflows/` | Nightly ranking and CI tests |
