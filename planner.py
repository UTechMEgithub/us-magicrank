#!/usr/bin/env python3
"""Daily trade plan for a "buy top N, hold while in top M" MagicRank strategy.

Rules (all configurable in config.json):
  * Target: `positions` (100) equal positions of budget / positions
    ($100,000 / 100 = $1,000 each).
  * BUY   the best-ranked stocks within the top `buy_rank` (100) that are
          not held, while cash is available.
  * SELL  a holding whose rank is worse than `hold_rank` (125), or that has
          been missing from the ranking on `missing_days` (2) consecutive
          plans. A single missing day is tolerated so that one bad data
          run can't trigger a sell-off.
  * At most `max_trades_per_day` (5) trades per plan; sells come first.
  * If more than `max_missing` (3) holdings vanish from the ranking at once,
    the plan has no trades: that is a data problem, not real exits.
  * Optional: `exclude_partnerships` skips buying stocks the ranking flags as
    partnerships (they send a Schedule K-1 instead of a 1099);
    `exclude_tickers` / `allow_tickers` override individual stocks.

This script only prepares a plan for a person to review and place at their
broker. It never contacts a broker or places an order.

    python planner.py plan   --state holdings.json --config config.json \\
                             --ranking magicrank.json --out plan.md
    python planner.py record --state holdings.json --issue 12 --body body.md
"""

import argparse
import datetime as dt
import json
import re
import sys

DEFAULT_CONFIG = dict(budget=100000.0, positions=100, buy_rank=100,
                      hold_rank=125, max_trades_per_day=5, missing_days=2,
                      max_ranking_age_hours=100, broker='your broker',
                      github_user='', exclude_partnerships=False,
                      exclude_tickers=[], allow_tickers=[],
                      max_missing=3)

TRADE_RE = re.compile(
    r'^\s*[-*] \[(?P<done>[ xX])\].*<!-- trade:(?P<action>BUY|SELL):'
    r'(?P<ticker>[A-Z0-9.\-]+):(?P<amount>[0-9.]+):(?P<price>[0-9.]+):'
    r'(?P<shares>[0-9.]+) -->')


def new_state(config):
    return dict(cash=float(config['budget']), holdings={}, missing={},
                recorded={}, log=[])


def load_json(path, default):
    try:
        with open(path) as fd:
            return json.load(fd)
    except FileNotFoundError:
        return default


# --------------------------------------------------------------------------
# Planning
# --------------------------------------------------------------------------

def plan_trades(ranking, state, config, today):
    """Return (trades, notes). Updates state['missing'] (call-site saves)."""
    cfg = dict(DEFAULT_CONFIG, **config)
    rows = {r['ticker']: r for r in ranking['data']}
    notes = list()

    age_hours = (dt.datetime.now(dt.timezone.utc).timestamp()
                 - ranking['date']) / 3600
    if age_hours > cfg['max_ranking_age_hours']:
        return [], ['Ranking is {:.0f} hours old: no trades until the '
                    'nightly update recovers.'.format(age_hours)]

    # Track consecutive days a holding has been missing from the ranking
    missing = state.setdefault('missing', {})
    for ticker in list(missing):
        if ticker not in state['holdings'] or ticker in rows:
            missing.pop(ticker)
    for ticker in state['holdings']:
        if ticker not in rows and ticker not in missing:
            missing[ticker] = today.isoformat()

    gone_today = [t for t in state['holdings'] if t not in rows]
    if len(gone_today) > cfg['max_missing']:
        return [], ['{} of your holdings are missing from today\'s ranking '
                    '({}). That points to a data problem, not real exits, so '
                    'there are no trades today.'.format(
                        len(gone_today), ', '.join(sorted(gone_today)))]

    sells = list()
    for ticker, h in state['holdings'].items():
        row = rows.get(ticker)
        if row is not None:
            h['last_price'], h['name'] = row['price'], row['name']
            if row['rank'] > cfg['hold_rank']:
                sells.append((row['rank'], ticker, row['price'],
                              'rank {} > {}'.format(row['rank'],
                                                    cfg['hold_rank'])))
            continue
        since = dt.date.fromisoformat(missing[ticker])
        days = (today - since).days + 1
        if days >= cfg['missing_days']:
            sells.append((10 ** 6, ticker, h.get('last_price', 0.0),
                          'not in the ranking since {}'.format(since)))
        else:
            notes.append('{} is missing from today\'s ranking; it is sold '
                         'only if still missing on the next plan.'.format(
                             ticker))
    sells.sort(reverse=True)            # missing first, then worst rank

    trades = list()
    cash = state['cash']
    for _, ticker, price, reason in sells[:cfg['max_trades_per_day']]:
        h = state['holdings'][ticker]
        price = price or h.get('last_price') or h['cost'] / h['shares']
        value = h['shares'] * price
        trades.append(dict(action='SELL', ticker=ticker,
                           name=rows.get(ticker, {}).get('name', h.get('name', '')),
                           amount=round(value, 2), price=price,
                           shares=round(h['shares'], 4), reason=reason))
        cash += value

    target = cfg['budget'] / cfg['positions']
    held = set(state['holdings'])
    slots = cfg['positions'] - (len(held) - len(trades))
    def excluded(r):
        if r['ticker'] in cfg['allow_tickers']:
            return False
        return r['ticker'] in cfg['exclude_tickers'] or \
            (cfg['exclude_partnerships'] and r.get('partnership'))

    in_range = [r for r in sorted(ranking['data'], key=lambda r: r['rank'])
                if r['rank'] <= cfg['buy_rank'] and r['ticker'] not in held]
    skipped = [r['ticker'] for r in in_range if excluded(r)]
    candidates = [r for r in in_range if not excluded(r)]
    if skipped:
        notes.append('Not buying (excluded: partnerships issue a Schedule '
                     'K-1, or on your exclude list): {}.'.format(
                         ', '.join(skipped)))
    for r in candidates:
        if len(trades) >= cfg['max_trades_per_day'] or slots <= 0:
            break
        amount = min(target, cash)
        if amount < min(50.0, target):
            notes.append('Not enough cash for more buys (${:,.0f} left).'
                         .format(cash))
            break
        trades.append(dict(action='BUY', ticker=r['ticker'], name=r['name'],
                           amount=round(amount, 2), price=r['price'],
                           shares=round(amount / r['price'], 4),
                           reason='rank {}'.format(r['rank'])))
        cash -= amount
        slots -= 1

    pending_buys = max(0, len([r for r in candidates]) -
                       len([t for t in trades if t['action'] == 'BUY']))
    pending_sells = max(0, len(sells) - len([t for t in trades
                                             if t['action'] == 'SELL']))
    if pending_sells:
        notes.append('{} more sell(s) waiting for the next plans.'.format(
            pending_sells))
    if pending_buys and len(held) < cfg['positions']:
        notes.append('{} more top-{} stock(s) not yet held.'.format(
            pending_buys, cfg['buy_rank']))
    return trades, notes


def render_plan(trades, notes, state, config, ranking, today):
    cfg = dict(DEFAULT_CONFIG, **config)
    lines = list()
    if cfg.get('github_user'):
        lines.append('@{} today\'s trade plan is ready.'.format(
            cfg['github_user']))
        lines.append('')
    ranked = dt.datetime.fromtimestamp(ranking['date'], dt.timezone.utc)
    lines.append('**Ranking of {} UTC** · holdings {} / {} · cash ${:,.0f}'
                 .format(ranked.strftime('%Y-%m-%d %H:%M'),
                         len(state['holdings']), cfg['positions'],
                         state['cash']))
    lines.append('')
    if trades:
        lines.append('Place each order at **{}**, then tick its box. Ticking '
                     'records the trade in your holdings; unticking undoes it. '
                     'Unticked trades are dropped and re-planned tomorrow if '
                     'still valid.'.format(cfg['broker']))
        lines.append('')
        for t in trades:
            if t['action'] == 'BUY':
                text = '**BUY ${:,.0f}** of **{}** ({}, {}) - about {:g} shares at ${:,.2f}'.format(
                    t['amount'], t['ticker'], t['name'], t['reason'],
                    t['shares'], t['price'])
            else:
                text = '**SELL all {:g} shares** of **{}** ({}, {}) - about ${:,.0f} at ${:,.2f}'.format(
                    t['shares'], t['ticker'], t['name'], t['reason'],
                    t['amount'], t['price'])
            lines.append('- [ ] {} <!-- trade:{}:{}:{}:{}:{} -->'.format(
                text, t['action'], t['ticker'], t['amount'], t['price'],
                t['shares']))
    else:
        lines.append('No trades today.')
    if notes:
        lines.append('')
        lines.extend('> ' + n for n in notes)
    lines.append('')
    lines.append('<sub>Generated mechanically from your rules (buy top {}, '
                 'hold while in top {}, max {} trades a day). Prices are the '
                 'last close and will differ at execution. Not investment '
                 'advice.</sub>'.format(cfg['buy_rank'], cfg['hold_rank'],
                                         cfg['max_trades_per_day']))
    return '\n'.join(lines) + '\n'


# --------------------------------------------------------------------------
# Recording ticked trades
# --------------------------------------------------------------------------

def parse_trades(body):
    out = list()
    for line in body.splitlines():
        m = TRADE_RE.match(line)
        if m:
            out.append(dict(done=m['done'].lower() == 'x', action=m['action'],
                            ticker=m['ticker'], amount=float(m['amount']),
                            price=float(m['price']),
                            shares=float(m['shares'])))
    return out


def _apply(state, t, sign):
    """Apply (sign=1) or undo (sign=-1) one trade."""
    holdings = state['holdings']
    if t['action'] == 'BUY':
        if sign > 0:
            h = holdings.setdefault(t['ticker'], dict(shares=0.0, cost=0.0))
            h['shares'] += t['shares']
            h['cost'] += t['amount']
            h['last_price'] = t['price']
            h.setdefault('since', dt.date.today().isoformat())
        else:
            h = holdings.get(t['ticker'])
            if h:
                h['shares'] -= t['shares']
                h['cost'] -= t['amount']
                if h['shares'] <= 1e-6:
                    holdings.pop(t['ticker'])
        state['cash'] -= sign * t['amount']
    else:
        if sign > 0:
            h = holdings.pop(t['ticker'], None)
            t['position'] = h          # kept so an untick can restore it
        else:
            if t.get('position'):
                holdings[t['ticker']] = t['position']
        state['cash'] += sign * t['amount']
    state['cash'] = round(state['cash'], 2)


def record(state, issue, body):
    """Sync state with the ticked boxes of plan `issue`. Idempotent."""
    recorded = state.setdefault('recorded', {})
    done = {'{}:{}:{}'.format(issue, t['action'], t['ticker']): t
            for t in parse_trades(body) if t['done']}
    changes = list()
    for key in sorted(set(recorded) - set(done)):
        if key.split(':')[0] == str(issue):
            t = recorded.pop(key)
            _apply(state, t, -1)
            changes.append('undo ' + key)
    for key in sorted(set(done) - set(recorded)):
        t = done[key]
        _apply(state, t, +1)
        recorded[key] = t
        changes.append('done ' + key)
        state.setdefault('log', []).append(
            dict(date=dt.date.today().isoformat(), issue=issue,
                 action=t['action'], ticker=t['ticker'], amount=t['amount'],
                 price=t['price'], shares=t['shares']))
    return changes


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = p.add_subparsers(dest='cmd', required=True)
    a = sub.add_parser('plan')
    a.add_argument('--state', required=True)
    a.add_argument('--config', required=True)
    a.add_argument('--ranking', required=True)
    a.add_argument('--out', required=True)
    a.add_argument('--today', help='YYYY-MM-DD (tests)')
    b = sub.add_parser('record')
    b.add_argument('--state', required=True)
    b.add_argument('--issue', required=True, type=int)
    b.add_argument('--body', required=True)
    args = p.parse_args(argv)

    if args.cmd == 'plan':
        config = dict(DEFAULT_CONFIG, **load_json(args.config, {}))
        state = load_json(args.state, None) or new_state(config)
        ranking = load_json(args.ranking, None)
        today = dt.date.fromisoformat(args.today) if args.today \
            else dt.date.today()
        trades, notes = plan_trades(ranking, state, config, today)
        with open(args.out, 'w') as fd:
            fd.write(render_plan(trades, notes, state, config, ranking, today))
        with open(args.state, 'w') as fd:
            json.dump(state, fd, indent=1, sort_keys=True)
        print('{} trade(s) planned'.format(len(trades)))
    else:
        state = load_json(args.state, None)
        if state is None:
            sys.exit('no state file')
        with open(args.body) as fd:
            changes = record(state, args.issue, fd.read())
        with open(args.state, 'w') as fd:
            json.dump(state, fd, indent=1, sort_keys=True)
        print('\n'.join(changes) or 'no changes')


if __name__ == '__main__':
    main()
