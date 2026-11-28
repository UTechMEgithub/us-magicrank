#!/usr/bin/env python3
"""Explain why companies were skipped, using the cache left by rank.py.

Prints, per skip reason, the largest affected companies and the US-GAAP
labels they report instead, so missing concept mappings can be spotted.

    python rank.py && python tools/diagnose.py
"""

import collections
import datetime as dt
import json
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import us_data   # noqa: E402

CACHE = sys.argv[1] if len(sys.argv) > 1 else '.cache'
GROUPS = {
    'revenue': re.compile(r'Revenue|Sales', re.I),
    'operating_income': re.compile(r'OperatingIncome|OperatingExpenses|CostsAndExpenses', re.I),
    'net_income': re.compile(r'NetIncome|ProfitLoss', re.I),
    'equity': re.compile(r'StockholdersEquity|PartnersCapital|MembersEquity', re.I),
}


def recent_concepts(facts, since):
    found = collections.defaultdict(list)
    for taxonomy, concepts in (facts or {}).get('facts', {}).items():
        for name, body in concepts.items():
            for unit, items in body.get('units', {}).items():
                ends = [f['end'] for f in items]
                if ends and max(ends) >= since:
                    for group, pattern in GROUPS.items():
                        if taxonomy == 'us-gaap' and pattern.search(name):
                            found[group].append(name)
    return found


def durations(facts, concept):
    out = collections.Counter()
    for f in us_data._facts(facts, concept):
        if 'start' in f and f['end'] >= '2025':
            days = (us_data._date(f['end']) - us_data._date(f['start'])).days + 1
            out[days] += 1
    return dict(out.most_common(8))


def dump(tickers, universe, source):
    """Print raw revenue periods and derived quarters for a few tickers."""
    for t in tickers:
        u = universe.get(t)
        facts = source.get(u['cik']) if u else None
        if not facts:
            print('== DUMP', t, 'no facts')
            continue
        print('== DUMP', t, u['name'], '| price', u['price'],
              '| nasdaq mcap $%.0fM' % u['nasdaq_mcap'])
        try:
            rows = json.load(open(os.path.join(CACHE, 'nasdaq.json')))
            ciks = json.load(open(os.path.join(CACHE, 'sec_tickers.json')))
            for r in rows:
                if ciks.get(us_data.normalize_ticker(r['symbol'])) == u['cik']:
                    print('   listing', r['symbol'], r.get('lastsale'),
                          r.get('marketCap'), r.get('volume'))
        except (OSError, ValueError):
            pass
        for f in us_data._facts(facts, 'EntityCommonStockSharesOutstanding',
                                taxonomy='dei', unit='shares')[-6:]:
            print('   shares', f['end'], f['val'], f.get('accn'), f.get('form'))
        for concept in us_data.CONCEPTS['revenue']:
            items = [f for f in us_data._facts(facts, concept)
                     if 'start' in f and f['end'] >= '2024-06']
            for f in sorted(items, key=lambda f: (f['end'], f['start'])):
                print('   {:45.45} {} {} {:>4}d {:>16,.0f} {} {}'.format(
                    concept, f['start'], f['end'],
                    (us_data._date(f['end']) - us_data._date(f['start'])).days + 1,
                    f['val'], f.get('form'), f.get('filed')))
        periods = us_data.duration_periods(facts, us_data.CONCEPTS['revenue'])
        q = us_data.discrete_quarters(periods)
        for end in sorted(q):
            if end.isoformat() >= '2024-06':
                print('   Q {} -> {} {:>16,.0f}'.format(q[end][0], end, q[end][1]))
        print('   series:', [(e.isoformat(), round(v)) for e, v in
                             us_data.quarter_series(periods, 8)])
        for key in ('operating_income', 'net_income', 'pretax_income',
                    'interest_expense', 'income_tax'):
            for concept in us_data.CONCEPTS[key]:
                p = us_data.duration_periods(facts, [concept])
                if p:
                    end, cur, prev = us_data.ttm(p)
                    recent = sorted((k for k in p if k[1].isoformat() >= '2025-06'),
                                    key=lambda k: (k[1], k[0]))
                    print('   {:16} {:60.60} ttm {} {} prev {} | {}'.format(
                        key, concept, end, _m(cur), _m(prev),
                        ' '.join('{}..{}={}'.format(a.strftime('%y%m%d'),
                                 b.strftime('%y%m%d'), _m(p[(a, b)]))
                                 for a, b in recent[-8:])))


def check(tickers, skipped):
    """Why specific tickers are not in the ranking: skip reason or the
    screen conditions they fail."""
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
    import rank
    metrics = {m['ticker']: m for m in
               json.load(open(os.path.join(CACHE, 'metrics.json')))}
    for t in tickers:
        if t in skipped:
            print('== CHECK {:6} skipped: {}'.format(t, skipped[t]))
            continue
        m = metrics.get(t)
        if m is None:
            print('== CHECK {:6} not in universe'.format(t))
            continue
        failed = [k for k in rank.POSITIVE if m.get(k) is None or m[k] <= 0]
        if not m['sales'] > m['op_profit'] > m['net_profit']:
            failed.append('sales > op_profit > net_profit')
        print('== CHECK {:6} {} | fails: {} | op {:.0f} ni {:.0f} sales {:.0f} '
              'sg {} pg {} opg {} roe {} ({}, {})'.format(
                  t, 'PASSES' if not failed else '', failed or '-',
                  m['op_profit'], m['net_profit'], m['sales'],
                  _r(m['sales_growth']), _r(m['profit_growth']),
                  _r(m['op_profit_growth']), _r(m['roe']),
                  m['op_source'], m['period_end']))


def _m(v):
    return None if v is None else round(v / 1e6)


def _r(v):
    return None if v is None else round(v, 1)


def main():
    skipped = json.load(open(os.path.join(CACHE, 'skipped.json')))
    universe = {u['ticker']: u for u in
                json.load(open(os.path.join(CACHE, 'universe.json')))}
    source = us_data.BulkFacts(os.path.join(CACHE, 'companyfacts.zip'))
    if os.environ.get('DUMP'):
        dump(os.environ['DUMP'].split(','), universe, source)
        check(os.environ['DUMP'].split(','), skipped)
    since = (dt.date.today() - dt.timedelta(days=400)).isoformat()

    printed = collections.Counter()
    by_reason = collections.defaultdict(list)
    for ticker, reason in skipped.items():
        key = re.sub(r'\(.*\)', '', reason)
        key = 'error' if key.startswith('error') else key.strip()
        by_reason[key].append(ticker)

    print('== SKIP REASONS')
    for reason, tickers in sorted(by_reason.items(), key=lambda x: -len(x[1])):
        mcap = sum(universe.get(t, {}).get('nasdaq_mcap', 0) for t in tickers)
        print('{:5d}  ${:>9,.0f}M  {}'.format(len(tickers), mcap, reason))

    for reason, tickers in by_reason.items():
        tickers.sort(key=lambda t: -universe.get(t, {}).get('nasdaq_mcap', 0))
        concept_freq = collections.defaultdict(collections.Counter)
        details = collections.Counter(
            re.sub(r'\d{4}-\d\d-\d\d|\d+', 'N', skipped[t])
            for t in tickers)
        print('-- details:', details.most_common(12))
        taxonomies = collections.Counter()
        sectors = collections.Counter()
        print('\n== {} ({})'.format(reason, len(tickers)))
        for i, t in enumerate(tickers):
            u = universe.get(t, {})
            facts = source.get(u['cik']) if u else None
            sectors[u.get('sector') or '?'] += 1
            taxonomies.update((facts or {}).get('facts', {}).keys() or ['none'])
            found = recent_concepts(facts, since)
            for group, names in found.items():
                concept_freq[group].update(set(names))
            foreign = 'ifrs-full' in (facts or {}).get('facts', {}) or \
                not facts
            if foreign:
                concept_freq['_foreign'].update(['n'])
            if not foreign and printed[reason] < 40:
                printed[reason] += 1
                rev = [c for c in us_data.CONCEPTS['revenue']
                       if us_data._facts(facts or {}, c)]
                print('{:6} ${:>8,.0f}M {:24.24} | {} | rev:{} dur:{} | {}'.format(
                    t, u.get('nasdaq_mcap', 0), u.get('name', ''),
                    u.get('sector', ''), rev[:1],
                    durations(facts or {}, rev[0]) if rev else {},
                    skipped[t][:80]))
                for group in ('revenue', 'operating_income', 'net_income'):
                    print('         {}: {}'.format(
                        group, sorted(set(found.get(group, [])))[:8]))
        print('-- sectors:', sectors.most_common(10))
        print('-- taxonomies:', taxonomies.most_common())
        print('-- foreign/IFRS or no facts:', concept_freq.pop('_foreign', {}))
        for group, counter in concept_freq.items():
            print('-- {} concepts:'.format(group), counter.most_common(15))


if __name__ == '__main__':
    main()
