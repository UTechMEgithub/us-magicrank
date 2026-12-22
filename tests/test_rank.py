"""Offline tests: synthetic SEC company facts, no network needed.

Run:  python -m unittest discover -s tests -v
"""

import datetime as dt
import json
import os
import random
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import rank        # noqa: E402
import us_data     # noqa: E402

D = dt.date


def q_bounds(year, q):
    start = D(year, 3 * q - 2, 1)
    end = (D(year, 3 * q, 28) + dt.timedelta(days=4)).replace(day=1) \
        - dt.timedelta(days=1)
    return start, end


def fact(start, end, val, filed='2026-01-01', form='10-Q', accn='a'):
    f = dict(end=end.isoformat(), val=val, filed=filed, form=form, accn=accn)
    if start:
        f['start'] = start.isoformat()
    return f


def make_company_facts(quarterly, ytd_only=(), instants=None, shares=None,
                       years=(2024, 2025, 2026), last_q=(2026, 3)):
    """Build SEC-style companyfacts the way filers actually report them.

    quarterly: {concept: function(year, q) -> value}
    10-Qs report Q1..Q3 3-month values plus 6/9-month YTD; the 10-K reports
    only the 12-month total (so Q4 must be derived). Concepts in `ytd_only`
    (cash-flow items) are reported only as YTD.
    """
    usgaap = dict()
    for concept, fn in quarterly.items():
        facts = list()
        for y in years:
            for q in range(1, 5):
                if (y, q) > last_q:
                    break
                s, e = q_bounds(y, q)
                fy_start = D(y, 1, 1)
                ytd = sum(fn(y, k) for k in range(1, q + 1))
                if q < 4:
                    if concept not in ytd_only or q == 1:
                        facts.append(fact(s, e, fn(y, q)))
                    if q > 1:
                        facts.append(fact(fy_start, e, ytd))
                else:
                    facts.append(fact(fy_start, e, ytd, form='10-K'))
        usgaap[concept] = {'units': {'USD': facts}}
    for concept, fn in (instants or {}).items():
        facts = [fact(None, q_bounds(y, q)[1], fn(y, q))
                 for y in years for q in range(1, 5) if (y, q) <= last_q]
        usgaap[concept] = {'units': {'USD': facts}}
    result = {'facts': {'us-gaap': usgaap}}
    if shares:
        result['facts']['dei'] = {'EntityCommonStockSharesOutstanding': {
            'units': {'shares': [fact(None, D(2026, 10, 20), s, accn='x')
                                 for s in shares]}}}
    return result


def steady_company(scale=1.0, growth=0.02, margin=0.2):
    """Quarterly revenue growing `growth` per quarter."""
    def rev(y, q):
        n = (y - 2024) * 4 + q
        return scale * 1e9 * (1 + growth) ** n
    return make_company_facts(
        quarterly={
            'Revenues': rev,
            'OperatingIncomeLoss': lambda y, q: rev(y, q) * margin,
            'NetIncomeLoss': lambda y, q: rev(y, q) * margin * 0.75,
            'DepreciationDepletionAndAmortization': lambda y, q: 5e7 * scale,
            'IncomeTaxExpenseBenefit': lambda y, q: rev(y, q) * margin * 0.2,
            'IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest':
                lambda y, q: rev(y, q) * margin,
        },
        ytd_only={'DepreciationDepletionAndAmortization'},
        instants={
            'Assets': lambda y, q: 1e10 * scale,
            'LiabilitiesCurrent': lambda y, q: 2e9 * scale,
            'StockholdersEquity': lambda y, q: 5e9 * scale,
            'LongTermDebt': lambda y, q: 1e9 * scale,
            'CashAndCashEquivalentsAtCarryingValue': lambda y, q: 5e8 * scale,
        },
        shares=[6e8 * scale, 4e8 * scale])   # two share classes


class TestQuarters(unittest.TestCase):

    def test_q4_derived_from_annual(self):
        facts = steady_company(growth=0.0)
        periods = us_data.duration_periods(facts, ['Revenues'])
        quarters = us_data.discrete_quarters(periods)
        self.assertAlmostEqual(quarters[D(2025, 12, 31)][1], 1e9, places=0)
        self.assertEqual(quarters[D(2025, 12, 31)][0], D(2025, 10, 1))

    def test_ytd_only_concept(self):
        facts = steady_company()
        periods = us_data.duration_periods(
            facts, ['DepreciationDepletionAndAmortization'])
        end, cur, prev = us_data.ttm(periods)
        self.assertEqual(end, D(2026, 9, 30))
        self.assertAlmostEqual(cur, 2e8, places=0)
        self.assertAlmostEqual(prev, 2e8, places=0)

    def test_ttm_and_growth(self):
        facts = steady_company(growth=0.0)
        end, cur, prev = us_data.ttm(
            us_data.duration_periods(facts, ['Revenues']))
        self.assertAlmostEqual(cur, 4e9, places=0)
        self.assertAlmostEqual(us_data.growth(cur, prev), 0.0, places=6)

    def test_missing_10q_uses_ytd_method(self):
        # Like Cardinal Health: one 10-Q (and so two quarters) missing
        facts = steady_company(growth=0.0)
        usd = facts['facts']['us-gaap']['Revenues']['units']['USD']
        usd[:] = [f for f in usd if f['end'] != '2026-06-30']
        end, cur, prev = us_data.ttm(
            us_data.duration_periods(facts, ['Revenues']))
        self.assertEqual(end, D(2026, 9, 30))
        self.assertAlmostEqual(cur, 4e9, places=0)
        self.assertAlmostEqual(prev, 4e9, places=0)

    def test_gap_stops_series(self):
        periods = {(D(2026, 7, 1), D(2026, 9, 30)): 1.0,
                   (D(2026, 1, 1), D(2026, 3, 31)): 1.0}
        self.assertEqual(len(us_data.quarter_series(periods)), 1)

    def test_concept_switch_is_merged(self):
        facts = steady_company(growth=0.0)
        g = facts['facts']['us-gaap']
        old = [f for f in g['Revenues']['units']['USD'] if f['end'] < '2025']
        new = [f for f in g['Revenues']['units']['USD'] if f['end'] >= '2025']
        g['SalesRevenueNet'] = {'units': {'USD': old}}
        g['Revenues'] = {'units': {'USD': new}}
        periods = us_data.duration_periods(facts, us_data.CONCEPTS['revenue'])
        self.assertEqual(len(us_data.quarter_series(periods)), 8)


class TestFiscalCalendars(unittest.TestCase):

    def test_costco_style_12_and_16_week_quarters(self):
        # 52-week years: Q1-Q3 are 12 weeks, Q4 is 16 weeks; 10-K = 364 days
        periods = dict()
        start = D(2024, 9, 2)
        for year in range(3):
            fy_start = start + dt.timedelta(weeks=52 * year)
            ytd_end = fy_start
            for weeks, val in ((12, 12.0), (12, 12.0), (12, 12.0), (16, 16.0)):
                q_start = ytd_end
                ytd_end = ytd_end + dt.timedelta(weeks=weeks)
                end = ytd_end - dt.timedelta(days=1)
                if weeks == 12:
                    periods[(q_start, end)] = val
                cum = (ytd_end - fy_start).days / 7.0
                if cum > 12:
                    periods[(fy_start, end)] = cum
        end, cur, prev = us_data.ttm(periods)
        self.assertAlmostEqual(cur, 52.0)
        self.assertAlmostEqual(prev, 52.0)


class TestFallbacks(unittest.TestCase):

    def test_ebit_proxy_from_pretax_plus_interest(self):
        facts = steady_company(growth=0.0)
        g = facts['facts']['us-gaap']
        g.pop('OperatingIncomeLoss')
        g['InterestExpense'] = {'units': {'USD': [
            dict(f, val=f['val'] / 10) for f in
            g['IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest']['units']['USD']]}}
        company = dict(TestMetrics.company)
        m, reason = us_data.compute_metrics(company, facts, D(2026, 11, 28))
        self.assertIsNone(reason)
        self.assertAlmostEqual(m['op_profit'], 880)      # 800 + 80
        self.assertEqual(m['op_source'], 'pre-tax income + interest')

    def test_ebit_proxy_ignores_stale_interest(self):
        # Like Eli Lilly: interest tag stops a year early -> must not mix
        # an old fiscal year into the current EBIT
        facts = steady_company(growth=0.0)
        g = facts['facts']['us-gaap']
        g.pop('OperatingIncomeLoss')
        pretax = g['IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest']['units']['USD']
        g['InterestExpense'] = {'units': {'USD': [
            dict(f, val=1.0) for f in pretax if f['end'] < '2026']}}
        m, reason = us_data.compute_metrics(TestMetrics.company, facts,
                                            D(2026, 11, 28))
        self.assertIsNone(reason)
        self.assertAlmostEqual(m['op_profit'], 800)
        self.assertEqual(m['op_source'], 'pre-tax income')

    def test_ebit_from_net_income_plus_tax(self):
        # Like Phillips 66: no pre-tax tag at all
        facts = steady_company(growth=0.0)
        g = facts['facts']['us-gaap']
        g.pop('OperatingIncomeLoss')
        g.pop('IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest')
        m, reason = us_data.compute_metrics(TestMetrics.company, facts,
                                            D(2026, 11, 28))
        self.assertIsNone(reason)
        self.assertAlmostEqual(m['op_profit'], 600 + 160)   # NI + tax

    def test_financial_uses_pretax_not_ebit_proxy(self):
        facts = steady_company(growth=0.0)
        g = facts['facts']['us-gaap']
        g.pop('OperatingIncomeLoss')
        pretax = g['IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest']['units']['USD']
        # A bank's interest expense is large; it must NOT be added back
        g['InterestExpense'] = {'units': {'USD': [dict(f, val=f['val'] * 5)
                                                  for f in pretax]}}
        company = dict(TestMetrics.company, sector='Finance')
        m, reason = us_data.compute_metrics(company, facts, D(2026, 11, 28))
        self.assertIsNone(reason)
        self.assertTrue(m['financial'])
        self.assertEqual(m['op_source'], 'pre-tax income (financial)')
        self.assertAlmostEqual(m['op_profit'], 800)
        self.assertAlmostEqual(m['ev'], m['mcap'])              # EV = mcap
        self.assertAlmostEqual(m['roce'], 800 / 6000 * 100)     # equity + debt
        self.assertAlmostEqual(m['earnings_yield'], 800 / 50000 * 100)

    def test_bank_gross_revenue(self):
        # Revenue = interest & dividend income + non-interest income
        facts = steady_company(growth=0.0)
        g = facts['facts']['us-gaap']
        g.pop('OperatingIncomeLoss')
        rev = g.pop('Revenues')['units']['USD']
        g['InterestAndDividendIncomeOperating'] = {'units': {'USD': [
            dict(f, val=f['val'] * 0.75) for f in rev]}}
        g['NoninterestIncome'] = {'units': {'USD': [
            dict(f, val=f['val'] * 0.25) for f in rev]}}
        g['Deposits'] = {'units': {'USD': [fact(None, D(2026, 9, 30), 1e10)]}}
        company = dict(TestMetrics.company, sector='Real Estate')  # marker-based
        m, reason = us_data.compute_metrics(company, facts, D(2026, 11, 28))
        self.assertIsNone(reason)
        self.assertTrue(m['financial'])
        self.assertAlmostEqual(m['sales'], 4000)

    def test_markers_ignored_for_industrials(self):
        facts = steady_company(growth=0.0)
        facts['facts']['us-gaap'].pop('OperatingIncomeLoss')
        facts['facts']['us-gaap']['PremiumsEarnedNet'] = {'units': {'USD': []}}
        company = dict(TestMetrics.company, sector='Industrials')
        m, _ = us_data.compute_metrics(company, facts, D(2026, 11, 28))
        self.assertFalse(m['financial'])

    def test_financial_with_operating_income_is_normal(self):
        # e.g. payment networks report operating income: normal treatment
        company = dict(TestMetrics.company, sector='Finance')
        m, reason = us_data.compute_metrics(
            company, steady_company(growth=0.0), D(2026, 11, 28))
        self.assertIsNone(reason)
        self.assertFalse(m['financial'])
        self.assertEqual(m['op_source'], 'OperatingIncomeLoss')

    def test_partners_capital_as_equity(self):
        facts = steady_company(growth=0.0)
        g = facts['facts']['us-gaap']
        g['PartnersCapital'] = g.pop('StockholdersEquity')
        m, reason = us_data.compute_metrics(TestMetrics.company, facts,
                                            D(2026, 11, 28))
        self.assertIsNone(reason)
        self.assertAlmostEqual(m['equity'], 5000)


class TestMetrics(unittest.TestCase):
    company = dict(ticker='TEST', name='Test Corp', cik=1, sector='Tech',
                   industry='Software', price=50.0, mcap=50000.0)

    def test_compute_metrics(self):
        m, reason = us_data.compute_metrics(
            self.company, steady_company(growth=0.0), D(2026, 11, 28))
        self.assertIsNone(reason)
        self.assertAlmostEqual(m['sales'], 4000)
        self.assertAlmostEqual(m['op_profit'], 800)
        self.assertAlmostEqual(m['net_profit'], 600)
        self.assertAlmostEqual(m['mcap'], 50000)        # 50 * 1e9 shares
        self.assertAlmostEqual(m['roe'], 12.0)          # 600 / 5000
        self.assertAlmostEqual(m['roa'], 6.0)           # 600 / 10000
        self.assertAlmostEqual(m['roce'], 10.0)         # 800 / 8000
        self.assertAlmostEqual(m['roic'], 800 * 0.8 / 5500 * 100)
        self.assertAlmostEqual(m['pe'], 50000 / 600)
        self.assertAlmostEqual(m['pb'], 10.0)
        self.assertAlmostEqual(m['ev_ebitda'], 50500 / 1000)
        self.assertAlmostEqual(m['earnings_yield'], 800 / 50500 * 100)

    def test_partnership_flag(self):
        as_of = D(2026, 11, 28)
        facts = steady_company(growth=0.0)
        corp = dict(self.company, name='Chevron Corporation')
        self.assertFalse(us_data.is_partnership(corp, facts, as_of))
        for name in ('Cheniere Energy Partners LP Common Units',
                     'Enterprise Products Partners L.P.', 'MPLX LP'):
            self.assertTrue(us_data.is_partnership(
                dict(corp, name=name), facts, as_of), name)
        g = facts['facts']['us-gaap']
        g['PartnersCapital'] = g['StockholdersEquity']    # REIT-style OP
        self.assertFalse(us_data.is_partnership(corp, facts, as_of))
        self.assertFalse(us_data.is_partnership(
            dict(corp, name='PJT Partners Inc. Class A Common Stock'),
            steady_company(growth=0.0), as_of))
        pagp = dict(corp, ticker='PAGP', name='Plains GP Holdings L.P.')
        self.assertFalse(us_data.is_partnership(pagp, facts, as_of))
        m, _ = us_data.compute_metrics(dict(corp, name='MPLX LP'), facts, as_of)
        self.assertTrue(m['partnership'])

    def test_mcap_falls_back_to_sec_shares(self):
        company = dict(self.company, mcap=0.0, price=10.0)
        m, _ = us_data.compute_metrics(
            company, steady_company(growth=0.0), D(2026, 11, 28))
        self.assertAlmostEqual(m['mcap'], 10000)        # 10 * (6e8 + 4e8)

    def test_stale_filings_rejected(self):
        m, reason = us_data.compute_metrics(
            self.company, steady_company(), D(2027, 12, 1))
        self.assertIsNone(m)
        self.assertIn('stale', reason)

    def test_clean_name(self):
        for raw, want in [
                ('Micron Technology, Inc. Common Stock', 'Micron Technology, Inc.'),
                ('Alphabet Inc. Class A Common Stock', 'Alphabet Inc.'),
                ('Kennametal Inc. Capital Stock', 'Kennametal Inc.'),
                ('Dorian LPG Ltd.', 'Dorian LPG Ltd.'),
                ('Brookfield Asset Management Inc Class A Limited Voting Shares',
                 'Brookfield Asset Management Inc')]:
            self.assertEqual(us_data.clean_name(raw), want)

    def test_universe_one_listing_per_company(self):
        rows = [dict(ticker='BRK-A', cik=7, name='BERKSHIRE', exchange='NYSE'),
                dict(ticker='BRK-B', cik=7, name='BERKSHIRE', exchange='NYSE'),
                dict(ticker='TINY', cik=9, name='TINY CO', exchange='Nasdaq'),
                dict(ticker='NOPX', cik=11, name='NO PRICE', exchange='NYSE')]
        prices = {'BRK-A': dict(price=860000.0, volume=60, name=''),
                  'BRK-B': dict(price=575.0, volume=1.2e6,
                                name='Berkshire Hathaway Inc.'),
                  'TINY': dict(price=1.0, volume=1.0, name='Tiny Inc.')}
        u = {x['ticker']: x for x in us_data.build_universe(rows, prices)}
        self.assertEqual(set(u), {'BRK-B', 'TINY'})
        self.assertEqual(u['BRK-B']['name'], 'Berkshire Hathaway Inc.')
        self.assertEqual([c[0] for c in u['BRK-B']['classes']],
                         ['BRK-B', 'BRK-A'])

    def test_market_cap_multi_class(self):
        def facts(counts):
            return {'facts': {'dei': {'EntityCommonStockSharesOutstanding': {
                'units': {'shares': [fact(None, D(2026, 10, 20), n, accn='x')
                                     for n in counts]}}}}}
        brk = dict(ticker='BRK-B', price=575.0, dollar_volume=575.0 * 1.2e6,
                   classes=[('BRK-B', 575.0, 575.0 * 1.2e6),
                            ('BRK-A', 860000.0, 860000.0 * 60)])
        mcap = us_data.market_cap(brk, facts([1.3e9, 5.4e5]))
        self.assertAlmostEqual(mcap, 860000.0 * 5.4e5 + 575.0 * 1.3e9)
        goog = dict(ticker='GOOGL', price=290.0, dollar_volume=290.0 * 2e7,
                    classes=[('GOOGL', 290.0, 290.0 * 2e7),
                             ('GOOG', 286.0, 286.0 * 1.2e7)])
        # three classes (A, B unlisted, C) at about the same price
        mcap = us_data.market_cap(goog, facts([5.8e9, 0.86e9, 5.4e9]))
        self.assertAlmostEqual(mcap, 290.0 * (5.8e9 + 0.86e9 + 5.4e9))
        quoted = dict(brk, quote_mcap=1.224e12)       # Yahoo's figure wins
        self.assertAlmostEqual(us_data.market_cap(quoted, facts([1.0])),
                               1.224e12)
        pref = dict(ticker='BAC', price=50.0, dollar_volume=50.0 * 3e7,
                    classes=[('BAC', 50.0, 50.0 * 3e7),
                             ('BAC-PL', 1200.0, 1200.0 * 10)])  # preferred
        self.assertAlmostEqual(us_data.market_cap(pref, facts([7.6e9])),
                               50.0 * 7.6e9)

    def test_sector_for_sic(self):
        for sic, sector in [(6021, 'Finance'), (6331, 'Finance'),
                            (6798, 'Real Estate'), (1311, 'Energy'),
                            (2911, 'Energy'), (2834, 'Health Care'),
                            (3674, 'Technology'), (7372, 'Technology'),
                            (3711, 'Consumer Discretionary'),
                            (3721, 'Industrials'), (4911, 'Utilities'),
                            (5411, 'Consumer Staples'), (3312, 'Basic Materials'),
                            (0, '')]:
            self.assertEqual(us_data.sector_for_sic(sic), sector, sic)


def synthetic_metric(i, rnd):
    sales = rnd.uniform(1e3, 1e5)
    op = sales * rnd.uniform(0.05, 0.4)
    return dict(ticker='T{:03d}'.format(i), name='Co {}'.format(i), cik=i,
                sector='S', industry='I', price=rnd.uniform(5, 500),
                period_end='2026-09-30', mcap=rnd.uniform(500, 3e6), ev=1.0,
                sales=sales, op_profit=op, net_profit=op * 0.7, ebitda=op,
                equity=1.0, roe=rnd.uniform(-5, 40), roa=rnd.uniform(1, 20),
                roce=rnd.uniform(1, 40), roic=rnd.uniform(1, 40),
                sales_growth=rnd.uniform(-5, 30),
                profit_growth=rnd.uniform(1, 50),
                op_profit_growth=rnd.uniform(1, 50), pe=rnd.uniform(5, 60),
                pb=rnd.uniform(0.5, 20), ev_ebitda=rnd.uniform(3, 40),
                earnings_yield=rnd.uniform(1, 15))


class TestRanking(unittest.TestCase):

    def test_screen(self):
        m = synthetic_metric(1, random.Random(1))
        m.update(roe=10, sales_growth=5, mcap=5000)
        self.assertTrue(rank.passes_screen(m, 1000))
        self.assertFalse(rank.passes_screen(dict(m, roe=-1), 1000))
        self.assertFalse(rank.passes_screen(dict(m, mcap=900), 1000))
        self.assertFalse(rank.passes_screen(dict(m, net_profit=m['sales']),
                                            1000))

    def test_best_stock_ranks_first(self):
        rnd = random.Random(7)
        metrics = [synthetic_metric(i, rnd) for i in range(50)]
        for m in metrics:
            m.update(roe=abs(m['roe']) + 1, sales_growth=abs(m['sales_growth']) + 1)
        best = dict(metrics[0], ticker='BEST', roe=99, roa=99, roce=99,
                    roic=99, sales_growth=99, profit_growth=99,
                    op_profit_growth=99, pe=1, pb=0.1, ev_ebitda=1,
                    earnings_yield=99)
        ranked = rank.build_ranking(metrics + [best], 500, 100)
        self.assertEqual(ranked[0]['ticker'], 'BEST')
        self.assertEqual([r['rank'] for r in ranked],
                         list(range(1, len(ranked) + 1)))

    def test_largest_only(self):
        rnd = random.Random(3)
        metrics = [synthetic_metric(i, rnd) for i in range(40)]
        for m in metrics:
            m.update(roe=10, sales_growth=10)
        ranked = rank.build_ranking(metrics, 10, 0)
        top10 = sorted(metrics, key=lambda m: m['mcap'], reverse=True)[:10]
        self.assertEqual({r['ticker'] for r in ranked},
                         {m['ticker'] for m in top10})

    def test_size_buffer_keeps_previous_near_cutoff(self):
        rnd = random.Random(5)
        metrics = [synthetic_metric(i, rnd) for i in range(60)]
        for i, m in enumerate(metrics):
            m.update(roe=10, sales_growth=10, mcap=10000 - i)   # T000 largest
        # T052 is the 53rd largest: outside a top 50, inside 50 + 5
        ranked = rank.build_ranking(metrics, 50, 0, {'T052', 'T058'}, 5)
        tickers = {r['ticker'] for r in ranked}
        self.assertIn('T052', tickers)          # previous, within buffer
        self.assertNotIn('T058', tickers)       # previous, beyond buffer
        self.assertNotIn('T051', tickers)       # new, outside top 50
        self.assertEqual(len(ranked), 51)

    def test_departures_guard(self):
        prev = [dict(ticker='T%03d' % i, mcap=1000.0 * (i + 1)) for i in range(30)]
        keep = [dict(ticker='T%03d' % i) for i in range(30) if i < 25]
        rank.check_departures(prev, keep, 10)            # 5 gone: fine
        with self.assertRaises(SystemExit):
            rank.check_departures(prev, keep[:5], 10)    # 25 gone
        small = [dict(ticker='S%03d' % i, mcap=100.0) for i in range(30)]
        rank.check_departures(prev + small, keep, 10)    # small ones ignored

    def test_sold_tracking(self):
        def rows(order):
            return [dict(ticker=t, rank=i + 1) for i, t in enumerate(order)]
        now = 1_800_000_000
        prev = dict(data=rows('ABCDEFGH'),
                    sold={'Z': now - 86400 * 100, 'C': now - 86400})
        sold = rank.update_sold(prev, rows('CDABEFGH'), now, 0.25)
        # A, B were top-2 and fell out; C is back in; Z expired (>90 days)
        self.assertEqual(sold, {'A': now, 'B': now})

    def test_sold_ignores_old_india_format(self):
        prev = dict(data=[dict(name='C P C L', rank=1)], sold={'X': 1})
        self.assertEqual(rank.update_sold(prev, [dict(ticker='A', rank=1)],
                                          2_000_000_000, 0.25), {})

    def test_end_to_end_cli(self):
        rnd = random.Random(11)
        metrics = [synthetic_metric(i, rnd) for i in range(700)]
        with tempfile.TemporaryDirectory() as tmp:
            mfile = os.path.join(tmp, 'metrics.json')
            out = os.path.join(tmp, 'magicrank.json')
            with open(mfile, 'w') as fd:
                json.dump(metrics, fd)
            rank.main(['--metrics-file', mfile, '--output', out,
                       '--min-count', '10', '--max-median-age', '0'])
            with open(out) as fd:
                result = json.load(fd)
        self.assertEqual(result['currency'], 'USD')
        self.assertTrue(10 <= len(result['data']) <= 500)
        self.assertEqual(result['data'][0]['rank'], 1)

    def test_freshness_guard(self):
        rows = [dict(period_end='2026-09-30')] * 3
        rank.check_freshness(rows, D(2026, 11, 30), 150)          # 61 days: ok
        with self.assertRaises(SystemExit):
            rank.check_freshness(rows, D(2027, 6, 1), 150)        # 244 days

    def test_min_count_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            mfile = os.path.join(tmp, 'metrics.json')
            with open(mfile, 'w') as fd:
                json.dump([], fd)
            with self.assertRaises(SystemExit):
                rank.main(['--metrics-file', mfile,
                           '--output', os.path.join(tmp, 'o.json')])


if __name__ == '__main__':
    unittest.main()
