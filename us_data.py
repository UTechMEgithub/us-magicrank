"""Data acquisition and fundamental-metric computation for the US market.

Replaces the screener.in scraper of the original (Indian) MagicRank with two
free, keyless public sources:

* Nasdaq stock screener  -> universe, last price, market cap, sector
* SEC EDGAR XBRL facts   -> reported fundamentals (10-K / 10-Q, US-GAAP)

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

NASDAQ_URL = ('https://api.nasdaq.com/api/screener/stocks'
              '?tableonly=true&limit=25&offset=0&download=true')
SEC_TICKERS_URL = 'https://www.sec.gov/files/company_tickers.json'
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
    ],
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
    # Instant (balance sheet) concepts
    'assets': ['Assets'],
    'current_liabilities': ['LiabilitiesCurrent'],
    'equity': [
        'StockholdersEquity',
        'StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest',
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


def _months(start, end):
    return round(((end - start).days + 1) / 30.44)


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
    r'(Stock|Shares)\b.*$|\s+(American Depositary|ADS|ADR)\b.*$',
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


def download_nasdaq_universe():
    """All US-listed stocks from the Nasdaq screener (NYSE, NASDAQ, AMEX)."""
    s = _session(BROWSER_UA)
    s.headers.update({'Accept': 'application/json, text/plain, */*',
                      'Origin': 'https://www.nasdaq.com',
                      'Referer': 'https://www.nasdaq.com/'})
    r = s.get(NASDAQ_URL, timeout=60)
    r.raise_for_status()
    rows = r.json()['data']['rows']
    log.info('nasdaq universe : %d rows', len(rows))
    return rows


def download_sec_tickers(user_agent):
    """{TICKER: cik:int}"""
    r = _session(user_agent).get(SEC_TICKERS_URL, timeout=60)
    r.raise_for_status()
    return {v['ticker'].upper(): int(v['cik_str']) for v in r.json().values()}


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

def build_universe(nasdaq_rows, ticker_to_cik, min_mcap_musd):
    """One listing per company (CIK), with price and market cap.

    When a company has several listed share classes, the one with the
    highest dollar volume is kept as the representative ticker.
    """
    best = dict()
    for row in nasdaq_rows:
        ticker = normalize_ticker(row.get('symbol', ''))
        cik = ticker_to_cik.get(ticker)
        price = parse_money(row.get('lastsale'))
        mcap = parse_money(row.get('marketCap'))
        volume = parse_money(row.get('volume')) or 0
        if not cik or not price or price <= 0:
            continue
        item = dict(ticker=ticker, cik=cik, price=price,
                    name=clean_name(row.get('name') or ticker),
                    sector=(row.get('sector') or '').strip(),
                    industry=(row.get('industry') or '').strip(),
                    nasdaq_mcap=(mcap or 0) / 1e6,
                    dollar_volume=price * volume)
        if cik not in best or item['dollar_volume'] > best[cik]['dollar_volume']:
            best[cik] = item
    universe = [u for u in best.values() if u['nasdaq_mcap'] >= min_mcap_musd]
    log.info('universe : %d companies with market cap >= $%dM',
             len(universe), min_mcap_musd)
    return universe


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


def discrete_quarters(periods):
    """Derive 3-month values {end: (start, value)} from reported durations.

    10-Qs report 3-month and year-to-date figures (cash-flow items often
    YTD only); 10-Ks report only the full year. Q4 and missing quarters are
    derived by subtraction: (N+3)-month YTD minus N-month YTD of the same
    fiscal year.
    """
    by_len = {3: [], 6: [], 9: [], 12: []}
    for (start, end), val in periods.items():
        m = _months(start, end)
        if m in by_len:
            by_len[m].append((start, end, val))

    quarters = {end: (start, val) for start, end, val in by_len[3]}
    # Treat the quarter itself as a 3-month "YTD" for Q1 of each fiscal year
    ytd = {m: by_len[m] for m in (6, 9, 12)}
    ytd[3] = by_len[3]

    tol = dt.timedelta(days=7)
    for longer in (6, 9, 12):
        shorter = longer - 3
        for s_long, e_long, v_long in ytd[longer]:
            if e_long in quarters:
                continue
            for s_short, e_short, v_short in ytd[shorter]:
                if abs(s_short - s_long) <= tol and e_short < e_long:
                    quarters[e_long] = (e_short + dt.timedelta(days=1),
                                        v_long - v_short)
                    break

    # Fallback: full year minus the three quarters inside it
    for s, e, v in by_len[12]:
        if e in quarters:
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
            if gap > 105:
                break           # hole in the history
        series.append((end, quarters[end][1]))
        if len(series) == count:
            break
    return series


def ttm(periods):
    """(latest_quarter_end, ttm_value, prior_year_ttm_value or None)"""
    series = quarter_series(periods, 8)
    if len(series) < 4:
        return None, None, None
    current = sum(v for _, v in series[:4])
    prior = sum(v for _, v in series[4:8]) if len(series) == 8 else None
    return series[0][0], current, prior


def latest_instant(values, near=None, max_gap_days=120):
    """Latest value, or the one closest to `near` (within max_gap_days)."""
    if not values:
        return None
    if near is None:
        return values[max(values)]
    end = min(values, key=lambda d: abs((d - near).days))
    return values[end] if abs((end - near).days) <= max_gap_days else None


def shares_outstanding(companyfacts):
    """Total common shares from the latest cover page (sums share classes)."""
    facts = _facts(companyfacts, 'EntityCommonStockSharesOutstanding',
                   taxonomy='dei', unit='shares')
    if not facts:
        return None
    last_end = max(f['end'] for f in facts)
    latest = [f for f in facts if f['end'] == last_end]
    accn = max(latest, key=lambda f: f.get('filed', ''))['accn']
    total = sum(float(f['val']) for f in latest if f['accn'] == accn)
    return total or None


def growth(current, prior):
    if current is None or prior is None or prior <= 0:
        return None
    return 100.0 * (current - prior) / prior


def compute_metrics(company, companyfacts, as_of, max_staleness_days=200):
    """All ranking metrics for one company, or (None, reason)."""
    M = 1e6

    def dur(key):
        return duration_periods(companyfacts, CONCEPTS[key])

    def inst(key):
        return instant_values(companyfacts, CONCEPTS[key])

    q_end, sales, sales_prev = ttm(dur('revenue'))
    if q_end is None:
        return None, 'no revenue history'
    if (as_of - q_end).days > max_staleness_days:
        return None, 'stale financials ({})'.format(q_end)

    _, op, op_prev = ttm(dur('operating_income'))
    _, ni, ni_prev = ttm(dur('net_income'))
    if op is None or ni is None:
        return None, 'no operating/net income history'

    _, dep, _ = ttm(dur('depreciation'))
    _, tax, _ = ttm(dur('income_tax'))
    _, pretax, _ = ttm(dur('pretax_income'))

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

    shares = shares_outstanding(companyfacts)
    mcap = company['price'] * shares if shares else company['nasdaq_mcap'] * M
    if not mcap or mcap <= 0:
        return None, 'no market cap'

    tax_rate = DEFAULT_TAX_RATE
    if tax is not None and pretax and pretax > 0:
        tax_rate = min(max(tax / pretax, 0.0), 0.5)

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
