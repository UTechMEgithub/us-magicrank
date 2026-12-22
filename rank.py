#!/usr/bin/env python3
"""US MagicRank - rank large, profitable, growing US companies.

Port of https://github.com/magicray/magicray.github.io (Indian market) to the
US market. Same method:

1. Universe  : US-listed companies whose filings pass basic sanity filters
               (profitable, growing, positive returns and valuations).
2. Size      : keep the N (default 500) largest by market cap. A stock
               already in the previous ranking stays while it is within the
               largest N + 50 (size buffer, avoids churn at the cutoff).
3. Score     : rank every stock on 11 metrics in three equal-weight buckets
               Quality (ROE, ROCE, ROIC, ROA)
               Growth  (sales, net profit, operating profit growth)
               Value   (P/E, P/B, EV/EBITDA, earnings yield)
               Final score = mean quality rank + mean growth rank
                             + mean value rank. Lowest score is rank #1.
4. Publish   : write magicrank.json (consumed by index.html). Stocks that
               fall out of the top quarter are listed under "sold" for 90 days.

Usage:
    SEC_USER_AGENT="Your Name you@example.com" python rank.py
"""

import argparse
import datetime as dt
import json
import logging
import os
import sys
import time

import us_data

log = logging.getLogger('magicrank')

OUTPUT = 'magicrank.json'
SOLD_RETENTION_DAYS = 90

# (field, higher_is_better)
QUALITY = [('roe', True), ('roce', True), ('roic', True), ('roa', True)]
GROWTH = [('profit_growth', True), ('op_profit_growth', True),
          ('sales_growth', True)]
VALUE = [('pe', False), ('pb', False), ('ev_ebitda', False),
         ('earnings_yield', True)]

# Mirrors the screener.in "universe" screen of the original:
# every one of these must be present and > 0 ...
POSITIVE = ['roa', 'roe', 'roic', 'roce',
            'sales_growth', 'profit_growth', 'op_profit_growth',
            'earnings_yield', 'pe', 'pb', 'ev_ebitda',
            'equity', 'net_profit']


def passes_screen(m, min_mcap):
    """The original's SCREENER filter, expressed on US metrics."""
    if any(m.get(k) is None or m[k] <= 0 for k in POSITIVE):
        return False
    # ... plus margin ordering and a minimum size
    return m['sales'] > m['op_profit'] > m['net_profit'] and \
        m['mcap'] > min_mcap


def rank(field, data, descending=True):
    """{key: 0-based rank position} for one metric (ties broken by key)."""
    ordered = sorted(((v[field], k) for k, v in data.items()),
                     reverse=descending)
    return {key: i for i, (_, key) in enumerate(ordered)}


def score(data):
    """[(score, key)] ascending -- lowest score is the best stock."""
    def bucket(metrics):
        ranks = [rank(f, data, hi) for f, hi in metrics]
        return {k: sum(r[k] for r in ranks) / len(ranks) for k in data}

    q, g, v = bucket(QUALITY), bucket(GROWTH), bucket(VALUE)
    return sorted((q[k] + g[k] + v[k], k) for k in data)


def select_largest(data, count, previous=(), size_buffer=0):
    """The `count` largest by market cap, plus any stock from the previous
    ranking that is still within the largest `count + size_buffer`.

    The buffer stops stocks near the size cutoff (e.g. White Mountains at
    ~$5B) from dropping out and back in on small price moves.
    """
    largest = sorted(data, key=lambda k: data[k]['mcap'], reverse=True)
    keep = set(largest[:count])
    kept = [k for k in largest[count:count + size_buffer] if k in previous]
    if kept:
        log.info('size buffer keeps %d previous stock(s): %s', len(kept),
                 ', '.join(kept))
    keep.update(kept)
    return {k: data[k] for k in keep}


def build_ranking(metrics, count, min_mcap, previous=(), size_buffer=0):
    screened = {m['ticker']: m for m in metrics if passes_screen(m, min_mcap)}
    log.info('%d of %d companies pass the screen', len(screened), len(metrics))
    data = select_largest(screened, count, set(previous), size_buffer)

    stock_list = list()
    for position, (total, key) in enumerate(score(data), start=1):
        row = {k: (round(v, 2) if isinstance(v, float) else v)
               for k, v in data[key].items()}
        row['score'] = round(total, 2)
        row['rank'] = position
        stock_list.append(row)
    return stock_list


def update_sold(prev, stock_list, now, buy_fraction):
    """Track stocks that dropped out of the 'buy' group (top quarter)."""
    def buy_set(rows):
        cutoff = int(len(rows) * buy_fraction)
        return {r['ticker'] for r in rows if r['rank'] <= cutoff}

    prev_rows = prev.get('data', [])
    prev_buy = buy_set(prev_rows) if prev_rows and 'ticker' in prev_rows[0] \
        else set()
    curr_buy = buy_set(stock_list)

    sold = dict(prev.get('sold', {}))
    sold.update({t: now for t in prev_buy - curr_buy})
    for t in list(sold):
        if t in curr_buy or sold[t] + 86400 * SOLD_RETENTION_DAYS <= now:
            sold.pop(t)
    return sold


def check_freshness(stock_list, today, max_median_age):
    """Abort if the median latest-filing date is too old: a sign that the
    SEC bulk file stopped updating. US companies file 10-Qs within ~45 days
    of quarter end (60 for large companies' 10-Ks), so the median is
    normally 60-150 days old."""
    if not stock_list or not max_median_age:
        return
    ages = sorted((today - dt.date.fromisoformat(r['period_end'])).days
                  for r in stock_list)
    median = ages[len(ages) // 2]
    log.info('median filing age %d days', median)
    if median > max_median_age:
        sys.exit('median filing age {} days > {}: SEC data looks stale; '
                 'not publishing'.format(median, max_median_age))


def check_departures(prev_rows, stock_list, max_large):
    """Abort if many large companies from the previous ranking vanish at
    once. Large = previous market cap at least twice the previous cutoff.
    One or two leaving (a profit drop fails the screen) is normal; ten at
    once points to a data problem, like the Dec 2026 multi-class market-cap
    bug that dropped Brookfield, Expedia and AppLovin overnight."""
    if not prev_rows or not max_large:
        return
    cutoff = min(r['mcap'] for r in prev_rows)
    current = {r['ticker'] for r in stock_list}
    gone = sorted(r['ticker'] for r in prev_rows
                  if r['mcap'] >= 2 * cutoff and r['ticker'] not in current)
    log.info('large departures since last run: %d %s', len(gone), gone[:20])
    if len(gone) > max_large:
        sys.exit('{} large companies left the ranking at once ({}...): '
                 'likely a data problem; not publishing'.format(
                     len(gone), ', '.join(gone[:10])))


def collect_metrics(args):
    ua = args.user_agent
    sec_rows = us_data.download_sec_tickers(ua)
    prices = us_data.download_prices([r['ticker'] for r in sec_rows])
    if len(prices) < 1000:
        sys.exit('only {} prices downloaded: price source failing; not '
                 'publishing'.format(len(prices)))
    universe = us_data.build_universe(sec_rows, prices)

    if args.facts == 'bulk':
        path = us_data.download_bulk_facts(
            ua, os.path.join(args.cache, 'companyfacts.zip'))
        source = us_data.BulkFacts(path)
    else:
        source = us_data.ApiFacts(ua, os.path.join(args.cache, 'facts'))

    # Market cap needs SEC shares, so read each company's facts once here
    sized = list()
    for company in universe:
        facts = source.get(company['cik'])
        if facts is None:
            continue
        company['mcap'] = us_data.market_cap(company, facts) / 1e6
        if company['mcap'] >= args.universe_min_mcap:
            sized.append(company)
    log.info('universe : %d companies with market cap >= $%dM',
             len(sized), args.universe_min_mcap)

    sic = us_data.download_sic([c['cik'] for c in sized], ua,
                               os.path.join(args.cache, 'sic.json'))
    for company in sized:
        code, description = sic.get(company['cik'], (0, ''))
        company['sector'] = us_data.sector_for_sic(code)
        company['industry'] = description.title()
    os.makedirs(args.cache, exist_ok=True)
    with open(os.path.join(args.cache, 'universe.json'), 'w') as fd:
        json.dump(sized, fd)

    today = dt.date.today()
    metrics, skipped = list(), dict()
    for i, company in enumerate(sized, start=1):
        try:
            facts = source.get(company['cik'])
            m, reason = us_data.compute_metrics(company, facts, today)
        except Exception as e:    # one bad filing must not kill the run
            m, reason = None, 'error: {}'.format(e)
        if m:
            metrics.append(m)
        else:
            skipped[company['ticker']] = reason
        if i % 250 == 0:
            log.info('processed %d / %d', i, len(sized))

    log.info('metrics for %d companies, %d skipped', len(metrics), len(skipped))
    return metrics, skipped


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    p.add_argument('--count', type=int, default=500,
                   help='number of largest qualifying stocks to rank')
    p.add_argument('--max-large-departures', type=int, default=10,
                   help='abort if more large previous stocks vanish at once; '
                        '0 disables')
    p.add_argument('--size-buffer', type=int, default=50,
                   help='keep a stock from the previous ranking while it is '
                        'within the largest count + this many')
    p.add_argument('--min-count', type=int, default=300,
                   help='abort without writing if fewer stocks qualify '
                        '(protects the site from a broken data source)')
    p.add_argument('--min-mcap', type=float, default=1000,
                   help='minimum market cap in $M for the screen')
    p.add_argument('--universe-min-mcap', type=float, default=500,
                   help='skip companies smaller than this ($M) before '
                        'reading their filings')
    p.add_argument('--max-median-age', type=int, default=180,
                   help='abort if the median filing period is older (days); '
                        '0 disables')
    p.add_argument('--buy-fraction', type=float, default=0.25,
                   help='top fraction shown as "buy" and tracked for sells')
    p.add_argument('--facts', choices=['bulk', 'api'], default='bulk',
                   help='bulk: nightly companyfacts.zip (CI); '
                        'api: per-company requests (local, cached)')
    p.add_argument('--cache', default='.cache')
    p.add_argument('--metrics-file',
                   help='skip downloads; load pre-computed metrics JSON')
    p.add_argument('--output', default=OUTPUT)
    p.add_argument('--user-agent', default=os.environ.get('SEC_USER_AGENT'))
    args = p.parse_args(argv)

    logging.basicConfig(level=logging.INFO,
                        format='%(asctime)s %(levelname)s %(message)s')

    if args.metrics_file:
        with open(args.metrics_file) as fd:
            metrics = json.load(fd)
    else:
        if not args.user_agent or '@' not in args.user_agent:
            sys.exit('SEC requires a User-Agent with contact details: set '
                     'SEC_USER_AGENT="Your Name you@example.com"')
        metrics, skipped = collect_metrics(args)
        os.makedirs(args.cache, exist_ok=True)
        with open(os.path.join(args.cache, 'metrics.json'), 'w') as fd:
            json.dump(metrics, fd)
        with open(os.path.join(args.cache, 'skipped.json'), 'w') as fd:
            json.dump(skipped, fd, indent=1, sort_keys=True)

    try:
        with open(args.output) as fd:
            prev = json.load(fd)
    except (OSError, ValueError):
        prev = dict()
    previous = {r['ticker'] for r in prev.get('data', []) if 'ticker' in r}

    stock_list = build_ranking(metrics, args.count, args.min_mcap,
                               previous, args.size_buffer)
    if len(stock_list) < args.min_count:
        sys.exit('only {} stocks qualified (< {}); not publishing'.format(
            len(stock_list), args.min_count))
    check_freshness(stock_list, dt.date.today(), args.max_median_age)
    check_departures([r for r in prev.get('data', []) if 'ticker' in r],
                     stock_list, args.max_large_departures)

    now = int(time.time())
    result = dict(
        data=stock_list,
        date=now,
        sold=update_sold(prev, stock_list, now, args.buy_fraction),
        buy_fraction=args.buy_fraction,
        currency='USD',
        units='USD millions; ratios and growth in percent',
        sources=['https://www.sec.gov/edgar (XBRL company facts)',
                 'https://finance.yahoo.com (prices)'],
        url='docs/PRODUCT_DESIGN_ARCHITECTURE.md#ranking-method')
    with open(args.output, 'w') as fd:
        json.dump(result, fd, sort_keys=True, indent=1)
    log.info('wrote %s with %d stocks', args.output, len(stock_list))


if __name__ == '__main__':
    main()
