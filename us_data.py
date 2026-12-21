"""Data acquisition and fundamental-metric computation for the US market.

Replaces the screener.in scraper of the original (Indian) MagicRank with two
free, keyless public sources:

* SEC company tickers    -> universe (NYSE, Nasdaq, Cboe listings)
* SEC submissions        -> industry (SIC code) -> sector
* SEC EDGAR XBRL facts   -> reported fundamentals (10-K / 10-Q, US-GAAP)
                            and shares outstanding
* Yahoo Finance          -> last price, volume, company name and
                            company-wide market cap

(The Nasdaq screener was used until Dec 2026, when nasdaq.com started
refusing connections from GitHub's servers.)

All monetary values produced here are in **USD millions**; ratios and growth
rates are in **percent** (except P/E, P/B, EV/EBITDA which are multiples).
"""

import datetime as dt
import io
import json
import logging
import os
import re
import time
import zipfile

log = logging.getLogger('magicrank')

SEC_TICKERS_URL = 'https://www.sec.gov/files/company_tickers_exchange.json'
SEC_SUBMISSIONS_URL = 'https://data.sec.gov/submissions/CIK{:010d}.json'
YAHOO_SPARK_URL = 'https://query1.finance.yahoo.com/v7/finance/spark'
YAHOO_QUOTE_URL = 'https://query1.finance.yahoo.com/v7/finance/quote'
YAHOO_CRUMB_URL = 'https://query1.finance.yahoo.com/v1/test/getcrumb'
LISTED_EXCHANGES = {'NYSE', 'Nasdaq', 'CBOE'}
SEC_BULK_URL = ('https://www.sec.gov/Archives/edgar/daily-index/xbrl/'
                'companyfacts.zip')
SEC_FACTS_URL = 'https://data.sec.gov/api/xbrl/companyfacts/CIK{:010d}.json'

BROWSER_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/120.0 Safari/537.36')

# US-GAAP concepts, in priority order. For duration concepts the first
# concept that reports a given period wins, so companies that switched tags
# over the years (e.g. SalesRevenueNet -> RevenueFromContract...) still get a
# continuous history.
CONCEPTS = {
    'revenue': [
        'Revenues',
        'RevenueFromContractWithCustomerExcludingAssessedTax',
        'RevenueFromContractWithCustomerIncludingAssessedTax',
        'SalesRevenueNet',
        'SalesRevenueGoodsNet',
        'SalesRevenueServicesNet',
        'RegulatedAndUnregulatedOperatingRevenue',
        'ElectricUtilityRevenue',
        'RevenueMineralSales',
        'OilAndGasRevenue',
        'HealthCareOrganizationRevenue',
        'OperatingLeasesIncomeStatementLeaseRevenue',
    ],
    # Financial companies (banks, insurers, brokers, asset managers):
    # gross revenue = interest & dividend income + non-interest income
    'interest_income': ['InterestAndDividendIncomeOperating',
                        'InterestIncomeOperating',
                        'InvestmentIncomeInterestAndDividend',
                        'InvestmentIncomeInterest',
                        'GrossInvestmentIncomeOperating'],
    'noninterest_income': ['NoninterestIncome'],
    'financial_revenue': ['Revenues', 'RevenuesNetOfInterestExpense',
                          'RevenueFromContractWithCustomerExcludingAssessedTax'],
    'operating_income': ['OperatingIncomeLoss'],
    'net_income': [
        'NetIncomeLoss',
        'NetIncomeLossAvailableToCommonStockholdersBasic',
        'ProfitLoss',
    ],
    'depreciation': [
        'DepreciationDepletionAndAmortization',
        'DepreciationAndAmortization',
        'DepreciationAmortizationAndAccretionNet',
        'Depreciation',
    ],
    'income_tax': ['IncomeTaxExpenseBenefit'],
    'pretax_income': [
        'IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest',
        'IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments',
    ],
    'interest_expense': [
        'InterestExpense',
        'InterestExpenseNonoperating',
        'InterestExpenseDebt',
        'InterestAndDebtExpense',
        'InterestExpenseNet',
    ],
    'costs_and_expenses': ['CostsAndExpenses', 'OperatingCostsAndExpenses'],
    # Instant (balance sheet) concepts
    'assets': ['Assets'],
    'current_liabilities': ['LiabilitiesCurrent'],
    'equity': [
        'StockholdersEquity',
        'StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest',
        'PartnersCapital',
        'PartnersCapitalIncludingPortionAttributableToNoncontrollingInterest',
        'MembersEquity',
    ],
    'long_term_debt': ['LongTermDebt', 'LongTermDebtNoncurrent'],
    'current_debt': ['LongTermDebtCurrent', 'DebtCurrent'],
    'short_term_borrowings': ['ShortTermBorrowings', 'CommercialPaper'],
    'cash': [
        'CashAndCashEquivalentsAtCarryingValue',
        'CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents',
        'Cash',
    ],
    'short_term_investments': [
        'ShortTermInvestments',
        'MarketableSecuritiesCurrent',
        'AvailableForSaleSecuritiesDebtSecuritiesCurrent',
    ],
}

DEFAULT_TAX_RATE = 0.21     # US federal statutory rate, used when unknown


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def _date(s):
    return dt.date.fromisoformat(s)


def parse_money(text):
    """'$1,234.50' -> 1234.5 ; '' / 'NA' -> None"""
    if text is None:
        return None
    if isinstance(text, (int, float)):
        return float(text)
    text = str(text).replace('$', '').replace(',', '').strip()
    try:
        return float(text)
    except ValueError:
        return None


_NAME_SUFFIXES = re.compile(
    r'\s+(-\s+)?((Class|Series) [A-Z0-9]+\s+)?(Common|Ordinary|Capital)\s+'
    r'(Stock|Shares)\b.*$|\s+(American Depositary|ADS|ADR)\b.*$'
    r'|\s+Class [A-Z]\b.*(Shares|Stock)\b.*$',
    re.IGNORECASE)


def clean_name(name):
    """'Micron Technology, Inc. Common Stock' -> 'Micron Technology, Inc.'"""
    cleaned = _NAME_SUFFIXES.sub('', name.strip()).strip(' ,-')
    return cleaned or name.strip()


def normalize_ticker(symbol):
    """Nasdaq uses 'BRK/B' or 'BRK^A'; SEC uses 'BRK-B'."""
    return symbol.strip().upper().replace('/', '-').replace('^', '-')


# --------------------------------------------------------------------------
# Downloads
# --------------------------------------------------------------------------

def _session(user_agent):
    import requests
    s = requests.Session()
    s.headers.update({'User-Agent': user_agent,
                      'Accept-Encoding': 'gzip, deflate'})
    return s


def download_sec_tickers(user_agent):
    """Exchange-listed tickers: [dict(ticker, cik, name, exchange)]"""
    r = _session(user_agent).get(SEC_TICKERS_URL, timeout=60)
    r.raise_for_status()
    body = r.json()
    rows = [dict(zip(body['fields'], row)) for row in body['data']]
    out = [dict(ticker=normalize_ticker(r['ticker']), cik=int(r['cik']),
                name=r['name'], exchange=r['exchange'])
           for r in rows if r.get('exchange') in LISTED_EXCHANGES
           and r.get('ticker')]
    log.info('sec tickers : %d exchange-listed', len(out))
    return out


def download_quotes(tickers, batch=200, pause=0.3):
    """{ticker: dict(price, volume, name, mcap)} from Yahoo's quote API.

    Needs a session cookie and "crumb" token. `mcap` is the whole company's
    market cap in USD, the same on every share class (BRK-A and BRK-B).
    Returns {} if the endpoint can't be used.
    """
    s = _session(BROWSER_UA)
    try:
        s.get('https://fc.yahoo.com', timeout=30)        # sets the cookie
        crumb = s.get(YAHOO_CRUMB_URL, timeout=30).text.strip()
        if not crumb or '<' in crumb or ' ' in crumb:
            raise ValueError('no crumb')
    except Exception as e:
        log.warning('yahoo quote API unavailable: %s', e)
        return {}
    quotes = dict()
    tickers = sorted(set(tickers))
    for i in range(0, len(tickers), batch):
        chunk = tickers[i:i + batch]
        for attempt in range(3):
            try:
                r = s.get(YAHOO_QUOTE_URL, timeout=30, params=dict(
                    symbols=','.join(chunk), crumb=crumb,
                    fields='regularMarketPrice,regularMarketVolume,marketCap,'
                           'longName,shortName,quoteType'))
                r.raise_for_status()
                results = r.json()['quoteResponse']['result'] or []
                break
            except Exception as e:
                if attempt == 2:
                    log.warning('quotes failed for %s: %s', chunk[0], e)
                    results = []
                time.sleep(2 * (attempt + 1))
        for q in results:
            price = q.get('regularMarketPrice')
            if price and price > 0 and q.get('quoteType') == 'EQUITY':
                quotes[q['symbol']] = dict(
                    price=float(price),
                    volume=float(q.get('regularMarketVolume') or 0),
                    name=q.get('longName') or q.get('shortName') or '',
                    mcap=float(q.get('marketCap') or 0))
        time.sleep(pause)
    log.info('quotes : %d of %d tickers (%d with market cap)', len(quotes),
             len(tickers), sum(1 for q in quotes.values() if q['mcap']))
    return quotes


def download_prices(tickers, batch=20, pause=0.2, retries=3):
    """{ticker: dict(price, volume, name, mcap)}: Yahoo's quote API, falling
    back to its chart ("spark") API, which has prices but no market cap."""
    quotes = download_quotes(tickers)
    if len(quotes) >= 0.5 * len(set(tickers)):
        return quotes
    log.warning('falling back to spark prices (market cap from SEC shares)')
    s = _session(BROWSER_UA)
    prices = dict()
    tickers = sorted(set(tickers))
    for i in range(0, len(tickers), batch):
        chunk = tickers[i:i + batch]
        for attempt in range(retries):
            try:
                r = s.get(YAHOO_SPARK_URL, timeout=30, params=dict(
                    symbols=','.join(chunk), range='1d', interval='1d'))
                r.raise_for_status()
                results = r.json()['spark']['result'] or []
                break
            except Exception as e:      # retry transient errors
                if attempt == retries - 1:
                    log.warning('prices failed for %s: %s', chunk[0], e)
                    results = []
                time.sleep(2 * (attempt + 1))
        for item in results:
            try:
                meta = item['response'][0]['meta']
            except (KeyError, IndexError, TypeError):
                continue
            price = meta.get('regularMarketPrice')
            if price and price > 0 and meta.get('instrumentType') == 'EQUITY':
                prices[item['symbol']] = dict(
                    price=float(price),
                    volume=float(meta.get('regularMarketVolume') or 0),
                    name=meta.get('longName') or meta.get('shortName') or '',
                    mcap=0.0)
        time.sleep(pause)
    log.info('prices : %d of %d tickers', len(prices), len(tickers))
    return prices


def download_sic(ciks, user_agent, cache_path, max_age_days=180):
    """{cik: (sic:int, description)} from SEC submissions, cached on disk."""
    try:
        with open(cache_path) as fd:
            cache = json.load(fd)
    except (OSError, ValueError):
        cache = dict()
    today = dt.date.today()
    s = _session(user_agent)
    fetched = 0
    for cik in ciks:
        entry = cache.get(str(cik))
        if entry and (today - dt.date.fromisoformat(entry[2])).days \
                < max_age_days:
            continue
        time.sleep(0.12)   # SEC fair-access policy: <= 10 requests/second
        try:
            r = s.get(SEC_SUBMISSIONS_URL.format(cik), timeout=30)
            r.raise_for_status()
            body = r.json()
            sic = int(body.get('sic') or 0)
            cache[str(cik)] = [sic, body.get('sicDescription') or '',
                               today.isoformat()]
            fetched += 1
        except Exception as e:
            log.warning('sic for %s: %s', cik, e)
    os.makedirs(os.path.dirname(cache_path) or '.', exist_ok=True)
    with open(cache_path, 'w') as fd:
        json.dump(cache, fd)
    log.info('sic codes : %d fetched, %d cached', fetched, len(cache) - fetched)
    return {int(k): (v[0], v[1]) for k, v in cache.items()}


def sector_for_sic(sic):
    """Broad sector, in the style of the Nasdaq screener, from a SIC code."""
    if not sic:
        return ''
    div, grp = sic // 100, sic // 10
    if sic == 6798:
        return 'Real Estate'                      # REITs
    if 6000 <= sic <= 6499 or 6700 <= sic <= 6799:
        return 'Finance'
    if 6500 <= sic <= 6599:
        return 'Real Estate'
    if div in (12, 13, 29) or sic in (4922, 4923):
        return 'Energy'           # coal, oil & gas, refining, gas pipelines
    if div in (1, 2, 7, 8, 9, 10, 14, 24, 26, 32, 33):
        return 'Basic Materials'
    if div == 28:
        return 'Health Care' if grp == 283 else 'Basic Materials'
    if div in (20, 21):
        return 'Consumer Staples'
    if div == 54:
        return 'Consumer Staples'
    if div in (22, 23, 25, 27, 31, 39, 52, 53, 55, 56, 57, 58, 59, 70, 72,
               78, 79):
        return 'Consumer Discretionary'
    if div == 37:
        return 'Consumer Discretionary' if grp in (371, 375) else 'Industrials'
    if div == 35:
        return 'Technology' if grp == 357 else 'Industrials'
    if div in (36,) or grp in (737,):
        return 'Technology'
    if div == 38:
        return 'Health Care' if grp == 384 or sic == 3851 else 'Technology'
    if div == 80:
        return 'Health Care'
    if div == 48:
        return 'Telecommunications'
    if div == 49:
        return 'Utilities'
    if div == 99:
        return 'Miscellaneous'
    return 'Industrials'


def download_bulk_facts(user_agent, path, max_age_hours=20):
    """Download the nightly SEC companyfacts.zip (~1+ GB) unless cached."""
    if os.path.exists(path):
        age = (time.time() - os.path.getmtime(path)) / 3600
        if age < max_age_hours:
            log.info('using cached %s (%.1f hours old)', path, age)
            return path
    os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
    tmp = path + '.part'
    with _session(user_agent).get(SEC_BULK_URL, stream=True, timeout=600) as r:
        r.raise_for_status()
        with open(tmp, 'wb') as fd:
            for chunk in r.iter_content(1 << 20):
                fd.write(chunk)
    os.replace(tmp, path)
    log.info('downloaded %s (%d MB)', path, os.path.getsize(path) >> 20)
    return path


class BulkFacts:
    """Random access to CIK##########.json members of companyfacts.zip"""

    def __init__(self, path):
        self.zip = zipfile.ZipFile(path)
        self.names = set(self.zip.namelist())

    def get(self, cik):
        name = 'CIK{:010d}.json'.format(cik)
        if name not in self.names:
            return None
        with self.zip.open(name) as fd:
            return json.load(io.TextIOWrapper(fd, 'utf-8'))


class ApiFacts:
    """Per-company companyfacts API with an on-disk cache (for local runs)."""

    def __init__(self, user_agent, cache_dir, max_age_hours=20):
        self.session = _session(user_agent)
        self.cache_dir = cache_dir
        self.max_age = max_age_hours * 3600
        os.makedirs(cache_dir, exist_ok=True)

    def get(self, cik):
        path = os.path.join(self.cache_dir, '{}.json'.format(cik))
        if os.path.exists(path) and \
                time.time() - os.path.getmtime(path) < self.max_age:
            with open(path) as fd:
                return json.load(fd)
        time.sleep(0.12)   # SEC fair-access policy: <= 10 requests/second
        r = self.session.get(SEC_FACTS_URL.format(cik), timeout=60)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        with open(path, 'w') as fd:
            fd.write(r.text)
        return r.json()


# --------------------------------------------------------------------------
# Universe
# --------------------------------------------------------------------------

def build_universe(sec_rows, prices):
    """One listing per company (CIK), with its listed share classes.

    The listing with the highest dollar volume represents the company
    (common stock rather than preferreds, warrants or a thin share class).
    """
    by_cik = dict()
    for row in sec_rows:
        quote = prices.get(row['ticker'])
        if not quote:
            continue
        item = dict(ticker=row['ticker'], cik=row['cik'], price=quote['price'],
                    name=clean_name(quote['name'] or row['name']),
                    quote_mcap=quote.get('mcap', 0.0),
                    dollar_volume=quote['price'] * quote['volume'])
        by_cik.setdefault(row['cik'], []).append(item)
    universe = list()
    for cik, listings in by_cik.items():
        listings.sort(key=lambda x: -x['dollar_volume'])
        rep = dict(listings[0])
        rep['classes'] = [(x['ticker'], x['price'], x['dollar_volume'])
                          for x in listings]
        universe.append(rep)
    log.info('universe : %d priced companies', len(universe))
    return universe


def market_cap(company, companyfacts):
    """Market cap in USD: Yahoo's company-wide figure when available, else
    from SEC shares outstanding and listed prices.

    Share classes trading at similar prices (GOOGL/GOOG) use the main price
    for all shares. Classes at very different prices (BRK-A ~1,500x BRK-B)
    are paired by order: highest price with the smallest share count.
    """
    if company.get('quote_mcap'):
        return company['quote_mcap']
    counts = shares_by_class(companyfacts)
    if not counts:
        return 0.0
    listed = [c for c in company.get('classes', [])
              if c[2] >= 0.001 * company.get('dollar_volume', 0)]  # no prefs
    listed = listed[:len(counts)] or [(company['ticker'], company['price'], 0)]
    prices = sorted((c[1] for c in listed), reverse=True)
    if len(counts) == 1 or len(prices) == 1 or prices[0] < 1.5 * prices[-1]:
        return company['price'] * sum(counts)
    counts = sorted(counts)
    total = sum(p * n for p, n in zip(prices, counts))
    total += prices[-1] * sum(counts[len(prices):])   # unlisted classes
    return total


# --------------------------------------------------------------------------
# XBRL fact processing
# --------------------------------------------------------------------------

def _facts(companyfacts, concept, taxonomy='us-gaap', unit='USD'):
    try:
        return companyfacts['facts'][taxonomy][concept]['units'][unit]
    except (KeyError, TypeError):
        return []


def duration_periods(companyfacts, concepts):
    """{(start, end): value} merged across concepts (priority order)."""
    result = dict()
    for concept in concepts:
        latest = dict()
        for f in _facts(companyfacts, concept):
            if 'start' not in f or f.get('val') is None:
                continue
            key = (_date(f['start']), _date(f['end']))
            if key not in latest or f.get('filed', '') >= latest[key][0]:
                latest[key] = (f.get('filed', ''), float(f['val']))
        for key, (_, val) in latest.items():
            result.setdefault(key, val)
    return result


def instant_values(companyfacts, concepts):
    """{end: value} merged across concepts (priority order)."""
    result = dict()
    for concept in concepts:
        latest = dict()
        for f in _facts(companyfacts, concept):
            if 'start' in f or f.get('val') is None:
                continue
            key = _date(f['end'])
            if key not in latest or f.get('filed', '') >= latest[key][0]:
                latest[key] = (f.get('filed', ''), float(f['val']))
        for key, (_, val) in latest.items():
            result.setdefault(key, val)
    return result


QUARTER_DAYS = (80, 125)      # 12..17 weeks: 13-week, 12- and 16-week quarters
YEAR_DAYS = (350, 380)        # incl. 52/53-week fiscal years


def _days(start, end):
    return (end - start).days + 1


def _is_quarter(days):
    return QUARTER_DAYS[0] <= days <= QUARTER_DAYS[1]


def discrete_quarters(periods):
    """Derive single-quarter values {end: (start, value)} from durations.

    10-Qs report quarter and year-to-date (YTD) figures (cash-flow items
    often YTD only); 10-Ks report only the full year. Missing quarters,
    including Q4, are derived by subtraction: a longer YTD minus a shorter
    YTD of the same fiscal year whose end is one quarter earlier. Lengths
    are measured in days, so 52/53-week years with 12- or 16-week quarters
    (e.g. Costco) work too.
    """
    facts = [(s, e, v, _days(s, e)) for (s, e), v in periods.items()]
    quarters = {e: (s, v) for s, e, v, d in facts if _is_quarter(d)}

    tol = dt.timedelta(days=7)
    for s_long, e_long, v_long, d_long in sorted(facts, key=lambda f: f[3]):
        if e_long in quarters or d_long <= QUARTER_DAYS[1] or \
                d_long > YEAR_DAYS[1]:
            continue
        best = None
        for s_short, e_short, v_short, d_short in facts:
            if abs(s_short - s_long) <= tol and e_short < e_long and \
                    _is_quarter((e_long - e_short).days):
                if best is None or e_short > best[0]:
                    best = (e_short, v_short)
        if best:
            quarters[e_long] = (best[0] + dt.timedelta(days=1),
                                v_long - best[1])

    # Fallback: full year minus the three quarters inside it
    for s, e, v, d in facts:
        if e in quarters or not YEAR_DAYS[0] <= d <= YEAR_DAYS[1]:
            continue
        inner = sorted((qe, qv) for qe, (qs, qv) in quarters.items()
                       if qs >= s - tol and qe < e - dt.timedelta(days=60))
        if len(inner) == 3:
            quarters[e] = (inner[-1][0] + dt.timedelta(days=1),
                           v - sum(qv for _, qv in inner))
    return quarters


def quarter_series(periods, count=8):
    """Latest `count` consecutive quarters, newest first: [(end, value)]"""
    quarters = discrete_quarters(periods)
    series = list()
    for end in sorted(quarters, reverse=True):
        if series:
            gap = (series[-1][0] - end).days
            if gap < 75:
                continue        # duplicate / overlapping period
            if gap > QUARTER_DAYS[1] + 7:
                break           # hole in the history
        series.append((end, quarters[end][1]))
        if len(series) == count:
            break
    return series


def _near(a, b, days):
    return abs((a - b).days) <= days


def ttm_at(periods, quarters, end):
    """Trailing-twelve-month total for the period ending `end`, or None.

    1. Sum of four consecutive single quarters ending at `end`.
    2. Latest fiscal year + current YTD - prior-year YTD. This still works
       when a single 10-Q is missing from the SEC data set.
    """
    total, cursor = 0.0, end
    for _ in range(4):
        match = next((e for e in quarters if _near(e, cursor, 3)), None)
        if match is None:
            break
        q_start, value = quarters[match]
        total += value
        cursor = q_start - dt.timedelta(days=1)
    else:
        return total

    years = [(s, e, v) for (s, e), v in periods.items()
             if YEAR_DAYS[0] <= _days(s, e) <= YEAR_DAYS[1]
             and e <= end + dt.timedelta(days=3)
             and (end - e).days < YEAR_DAYS[1]]
    if not years:
        return None
    fy_start, fy_end, fy_value = max(years, key=lambda y: y[1])
    if _near(fy_end, end, 3):
        return fy_value
    current = [(s, e, v) for (s, e), v in periods.items()
               if _near(s, fy_end + dt.timedelta(days=1), 7)
               and _near(e, end, 3)]
    if not current:
        return None
    c_start, c_end, c_value = current[0]
    length = _days(c_start, c_end)
    prior = [v for (s, e), v in periods.items()
             if _near(s, fy_start, 7) and abs(_days(s, e) - length) <= 10]
    if not prior:
        return None
    return fy_value + c_value - prior[0]


def ttm(periods):
    """(latest_period_end, ttm_value, prior_year_ttm_value or None)"""
    quarters = discrete_quarters(periods)
    ends = sorted({e for (s, e) in periods
                   if _days(s, e) <= YEAR_DAYS[1]}, reverse=True)
    for end in ends[:3]:
        current = ttm_at(periods, quarters, end)
        if current is None:
            continue
        prior_end = next((e for e in ends
                          if _near(e, end - dt.timedelta(days=365), 10)), None)
        prior = ttm_at(periods, quarters, prior_end) if prior_end else None
        return end, current, prior
    return None, None, None


def ttm_pair(periods, end):
    """(ttm, prior-year ttm) for the twelve months ending at `end`, so that
    every figure of a company covers exactly the same period."""
    if not periods or end is None:
        return None, None
    quarters = discrete_quarters(periods)
    current = ttm_at(periods, quarters, end)
    if current is None:
        return None, None
    prior_end = next((e for (_, e) in sorted(periods, key=lambda k: k[1])
                      if _near(e, end - dt.timedelta(days=365), 10)), None)
    prior = ttm_at(periods, quarters, prior_end) if prior_end else None
    return current, prior


def combine(*period_maps, signs=None):
    """Signed sum of duration maps over the periods present in all of them."""
    signs = signs or [1] * len(period_maps)
    keys = set(period_maps[0]).intersection(*period_maps[1:])
    return {k: sum(sg * m[k] for sg, m in zip(signs, period_maps))
            for k in keys}


def latest_instant(values, near=None, max_gap_days=120):
    """Latest value, or the one closest to `near` (within max_gap_days)."""
    if not values:
        return None
    if near is None:
        return values[max(values)]
    end = min(values, key=lambda d: abs((d - near).days))
    return values[end] if abs((end - near).days) <= max_gap_days else None


def shares_by_class(companyfacts):
    """Shares outstanding per class from the latest cover page."""
    facts = _facts(companyfacts, 'EntityCommonStockSharesOutstanding',
                   taxonomy='dei', unit='shares')
    if not facts:
        return []
    last_end = max(f['end'] for f in facts)
    latest = [f for f in facts if f['end'] == last_end]
    accn = max(latest, key=lambda f: f.get('filed', ''))['accn']
    return [float(f['val']) for f in latest
            if f['accn'] == accn and float(f['val']) > 0]


def shares_outstanding(companyfacts):
    """Total common shares from the latest cover page (sums share classes)."""
    return sum(shares_by_class(companyfacts)) or None


# Banks, brokers, insurers and asset managers: interest is an operating cost
# for them, so "pre-tax income + interest" would overstate EBIT. Unless they
# report an operating income line themselves, they use the financial
# definitions in compute_metrics (operating profit = pre-tax income).
NO_EBIT_PROXY_SECTORS = {'Finance'}
FINANCIAL_MARKERS = ['InterestAndDividendIncomeOperating',
                     'InterestIncomeOperating', 'InterestExpenseDeposits',
                     'GrossInvestmentIncomeOperating',
                     'Deposits', 'PremiumsEarnedNet',
                     'PolicyholderBenefitsAndClaimsIncurredNet']


MARKER_SECTORS = {'Real Estate', 'Miscellaneous', ''}


def looks_financial(company, companyfacts):
    """Nasdaq 'Finance' sector, or bank/insurer line items in the filings
    (catches e.g. mortgage REITs classified as Real Estate)."""
    sector = company.get('sector') or ''
    if sector in NO_EBIT_PROXY_SECTORS:
        return True
    # Line items alone are not enough: industrials such as GE (run-off
    # insurance) or Nucor also report a few of them. Only trust them where
    # Nasdaq's sector is ambiguous (mortgage REITs sit under Real Estate).
    if sector not in MARKER_SECTORS:
        return False
    gaap = (companyfacts or {}).get('facts', {}).get('us-gaap', {})
    return any(c in gaap for c in FINANCIAL_MARKERS)


def financial_revenue(dur):
    """Candidate revenue series for a financial company, best first."""
    return [combine(dur('interest_income'), dur('noninterest_income')),
            dur('financial_revenue')]


def pretax_or_derived(dur, end):
    """Pre-tax income, else net income + income tax, for `end`."""
    pretax = dur('pretax_income')
    if ttm_pair(pretax, end)[0] is None:
        pretax = combine(dur('net_income'), dur('income_tax'))
    return pretax


def _describe(periods):
    series = quarter_series(periods, 8)
    if not periods:
        return 'no recognised revenue tag'
    if not series:
        return 'no quarterly data'
    return '{} consecutive quarters to {}'.format(len(series), series[0][0])


def operating_income_proxy(companyfacts, dur, end):
    """EBIT for companies that don't tag OperatingIncomeLoss, for the twelve
    months ending at `end`. Pre-tax income (or net income + income tax when
    pre-tax isn't tagged) plus interest expense; else revenue - total costs
    and expenses. Returns (ttm, prior_ttm, source) or (None, None, None).
    """
    pretax = pretax_or_derived(dur, end)
    if ttm_pair(pretax, end)[0] is not None:
        net = duration_periods(companyfacts,
                               ['InterestIncomeExpenseNonoperatingNet'])
        candidates = [
            (combine(pretax, dur('interest_expense')),
             'pre-tax income + interest'),
            (combine(pretax, net, signs=[1, -1]), 'pre-tax income + interest'),
            (pretax, 'pre-tax income'),
        ]
        results = [(ttm_pair(c, end), label) for c, label in candidates]
        # prefer a result with a prior year (needed for growth)
        for (cur, prev), label in sorted(results, key=lambda r: r[0][1] is None):
            if cur is not None:
                return cur, prev, label
    cur, prev = ttm_pair(combine(dur('revenue'), dur('costs_and_expenses'),
                                 signs=[1, -1]), end)
    if cur is not None:
        return cur, prev, 'revenue - costs and expenses'
    return None, None, None


# Publicly traded partnerships (MLPs and other LPs taxed as partnerships)
# send investors a Schedule K-1 instead of a Form 1099. Detected by name:
# 'L.P.' / 'LP' or 'Units'. ('Partners' alone is not enough: PJT Partners
# Inc. is a corporation. Partners' capital in the XBRL facts is not used
# either: corporations and REITs with partnership subsidiaries, such as
# Blackstone or UDR, report it too.)
PARTNERSHIP_NAME = re.compile(r'\bL\.?\s?P\.?(\s|,|$)|\bUnits\b')
# Legally partnerships but taxed as corporations: investors get a 1099.
# Source: Plains All American investor relations ("Investors in PAGP
# receive a 1099, versus a K-1").
TAXED_AS_CORPORATION = {'PAGP'}


def is_partnership(company, companyfacts=None, as_of=None):
    """Best-effort flag for Schedule K-1 issuers, from the listing name."""
    if company['ticker'] in TAXED_AS_CORPORATION:
        return False
    return bool(PARTNERSHIP_NAME.search(company.get('name', '')))


def growth(current, prior):
    if current is None or prior is None or prior <= 0:
        return None
    return 100.0 * (current - prior) / prior


# Latest reported period may be this old. 280 days tolerates up to two
# 10-Qs missing from the SEC data set (seen for multi-registrant utilities
# and REITs); the site flags anything older than STALE_FLAG_DAYS.
MAX_STALENESS_DAYS = 280
STALE_FLAG_DAYS = 200


def compute_metrics(company, companyfacts, as_of,
                    max_staleness_days=MAX_STALENESS_DAYS):
    """All ranking metrics for one company, or (None, reason)."""
    M = 1e6

    def dur(key):
        return duration_periods(companyfacts, CONCEPTS[key])

    def inst(key):
        return instant_values(companyfacts, CONCEPTS[key])

    financial = looks_financial(company, companyfacts)
    revenue = dur('revenue')
    q_end, sales, sales_prev = ttm(revenue)
    if financial:
        # Use the most recent series; on a tie prefer gross interest +
        # non-interest income, then total revenue.
        for candidate in reversed(financial_revenue(dur)):
            end, cur, prev = ttm(candidate)
            if end is not None and (q_end is None or end >= q_end):
                revenue, q_end, sales, sales_prev = candidate, end, cur, prev
    if q_end is None:
        return None, 'no revenue history ({})'.format(_describe(revenue))
    if (as_of - q_end).days > max_staleness_days:
        return None, 'stale financials ({})'.format(q_end)

    op_source = 'OperatingIncomeLoss'
    op, op_prev = ttm_pair(dur('operating_income'), q_end)
    bank_mode = False
    if op is None and financial:
        # Financial definitions: operating profit = pre-tax income
        op, op_prev = ttm_pair(pretax_or_derived(dur, q_end), q_end)
        op_source, bank_mode = 'pre-tax income (financial)', True
    elif op is None:
        op, op_prev, op_source = operating_income_proxy(companyfacts, dur,
                                                        q_end)
    ni, ni_prev = ttm_pair(dur('net_income'), q_end)
    if op is None or ni is None:
        return None, 'no {} history'.format(
            'operating income' if op is None else 'net income')

    dep, _ = ttm_pair(dur('depreciation'), q_end)
    tax, _ = ttm_pair(dur('income_tax'), q_end)
    pretax, _ = ttm_pair(dur('pretax_income'), q_end)

    year_ago = q_end - dt.timedelta(days=365)
    assets_v, equity_v = inst('assets'), inst('equity')
    assets = latest_instant(assets_v)
    equity = latest_instant(equity_v)
    if not assets or equity is None:
        return None, 'no balance sheet'
    assets_avg = (assets + (latest_instant(assets_v, year_ago) or assets)) / 2
    equity_avg = (equity + (latest_instant(equity_v, year_ago) or equity)) / 2

    cur_liab = latest_instant(inst('current_liabilities')) or 0.0
    debt = (latest_instant(inst('long_term_debt')) or 0.0) + \
           (latest_instant(inst('current_debt')) or 0.0) + \
           (latest_instant(inst('short_term_borrowings')) or 0.0)
    cash = (latest_instant(inst('cash')) or 0.0) + \
           (latest_instant(inst('short_term_investments')) or 0.0)

    mcap = company.get('mcap', 0.0) * M or market_cap(company, companyfacts)
    if not mcap or mcap <= 0:
        return None, 'no market cap'

    tax_rate = DEFAULT_TAX_RATE
    if tax is not None and pretax and pretax > 0:
        tax_rate = min(max(tax / pretax, 0.0), 0.5)

    if bank_mode:
        # Deposits, loans, cash and borrowings are the business itself, so
        # enterprise value is just the market cap and capital is equity +
        # borrowed debt (deposits excluded).
        ebitda = op
        ev = mcap
        capital_employed = invested_capital = equity + debt
    else:
        ebitda = op + (dep or 0.0)
        ev = mcap + debt - cash
        capital_employed = assets - cur_liab
        invested_capital = equity + debt - cash

    def pct(num, den):
        return 100.0 * num / den if den and den > 0 else None

    def multiple(num, den):
        return num / den if den and den > 0 else None

    m = dict(
        ticker=company['ticker'], name=company['name'], cik=company['cik'],
        sector=company['sector'], industry=company['industry'],
        price=round(company['price'], 2),
        period_end=q_end.isoformat(),
        op_source=op_source,
        financial=bank_mode,
        partnership=is_partnership(company, companyfacts, as_of),

        mcap=mcap / M, ev=ev / M,
        sales=sales / M, op_profit=op / M, net_profit=ni / M,
        ebitda=ebitda / M, equity=equity / M,

        # Quality
        roe=pct(ni, equity_avg),
        roa=pct(ni, assets_avg),
        roce=pct(op, capital_employed),
        roic=pct(op * (1 - tax_rate), invested_capital),

        # Growth (TTM vs. the TTM one year earlier)
        sales_growth=growth(sales, sales_prev),
        profit_growth=growth(ni, ni_prev),
        op_profit_growth=growth(op, op_prev),

        # Valuation
        pe=multiple(mcap, ni),
        pb=multiple(mcap, equity),
        ev_ebitda=multiple(ev, ebitda),
        earnings_yield=pct(op, ev),          # EBIT / EV, as on screener.in
    )
    return m, None
