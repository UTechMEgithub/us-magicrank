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


# Publicly traded partnerships (MLPs and other LPs/LLCs taxed as
# partnerships) send investors a Schedule K-1 instead of a Form 1099.
PARTNERSHIP_CONCEPTS = [
    'PartnersCapital',
    'PartnersCapitalIncludingPortionAttributableToNoncontrollingInterest',
    'LimitedPartnersCapitalAccount',
    'LimitedPartnersCapitalAccountUnitsOutstanding',
    'PartnersCapitalAccountUnits',
    'MembersEquity',
]
# 'L.P.' / 'LP' or 'Units' in the name; 'Partners' alone is not enough
# (PJT Partners Inc. is a corporation).
PARTNERSHIP_NAME = re.compile(r'\bL\.?\s?P\.?(\s|,|$)|\bUnits\b')
# Legally partnerships but taxed as corporations: investors get a 1099.
# Source: Plains All American investor relations ("Investors in PAGP
# receive a 1099, versus a K-1").
TAXED_AS_CORPORATION = {'PAGP'}


def is_partnership(company, companyfacts, as_of):
    """Best-effort flag for K-1 issuers: partnership-style name, or
    partners'/members' capital reported in the last two years."""
    if company['ticker'] in TAXED_AS_CORPORATION:
        return False
    if PARTNERSHIP_NAME.search(company.get('name', '')):
        return True
    since = (as_of - dt.timedelta(days=730)).isoformat()
    gaap = (companyfacts or {}).get('facts', {}).get('us-gaap', {})
    for concept in PARTNERSHIP_CONCEPTS:
        for items in gaap.get(concept, {}).get('units', {}).values():
            if any(f['end'] >= since for f in items):
                return True
    return False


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

    # Nasdaq reports the whole company's market cap on every share-class
    # listing (BRK-A and BRK-B both show ~$1.28T), which handles classes with
    # different prices. SEC shares x price is the fallback.
    mcap = company['nasdaq_mcap'] * M
    if not mcap or mcap <= 0:
        shares = shares_outstanding(companyfacts)
        mcap = company['price'] * shares if shares else 0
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
