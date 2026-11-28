#!/usr/bin/env python3
"""Rebalancing calculator (US port of the original buysell.py).

Compares your current holdings with the latest ranking and prints:
  * SELL - holdings that are no longer in the "hold" zone (top half)
  * BUY  - top-ranked stocks you hold less of than an equal-weight target

It only prints a plan. It never places orders.

Portfolio CSV: needs a symbol column and a market value column. Most
broker exports work; pass the column names if they differ:

    python rebalance.py holdings.csv 100000
    python rebalance.py holdings.csv 100000 --symbol-col Symbol --value-col "Market Value"
    python rebalance.py holdings.csv 100000 --ranking magicrank.json
"""

import argparse
import csv
import json
import urllib.request


def load_ranking(source):
    if source.startswith('http'):
        with urllib.request.urlopen(source, timeout=60) as r:
            return json.load(r)
    with open(source) as fd:
        return json.load(fd)


def load_portfolio(path, symbol_col, value_col):
    portfolio = dict()
    with open(path, newline='') as fd:
        for row in csv.DictReader(fd):
            symbol = (row.get(symbol_col) or '').strip().upper()
            value = (row.get(value_col) or '').replace('$', '').replace(',', '')
            if symbol and value:
                portfolio[symbol.replace('.', '-')] = float(value)
    return portfolio


def plan(ranking, portfolio, amount, max_stocks=50):
    data = sorted(ranking['data'], key=lambda s: s['rank'])
    buy_count = min(max_stocks, len(data) // 2)
    buy_list = data[:buy_count]
    hold_set = {s['ticker'] for s in data[:len(data) // 2]}

    sells = sorted(set(portfolio) - hold_set)
    target = amount / buy_count
    buys = list()
    for s in buy_list:
        existing = portfolio.get(s['ticker'], 0.0)
        if existing < target:
            qty = int((target - existing) / s['price'])
            if qty > 0:
                buys.append((s, existing, qty))
    return sells, buys


def main():
    p = argparse.ArgumentParser(description='Print a rebalancing plan.')
    p.add_argument('portfolio', help='holdings CSV exported from your broker')
    p.add_argument('amount', type=float, help='total portfolio size in USD')
    p.add_argument('--ranking', default='magicrank.json',
                   help='path or URL of magicrank.json')
    p.add_argument('--symbol-col', default='Symbol')
    p.add_argument('--value-col', default='Market Value')
    p.add_argument('--max-stocks', type=int, default=50)
    a = p.parse_args()

    sells, buys = plan(load_ranking(a.ranking),
                       load_portfolio(a.portfolio, a.symbol_col, a.value_col),
                       a.amount, a.max_stocks)
    print('SELL: {}'.format(', '.join(sells) or '-'))
    print('{:>10} {:>6} {:>9} {:>10}  {:<6} {}'.format(
        'held $', 'qty', 'price', 'buy $', 'ticker', 'name'))
    for s, existing, qty in buys:
        print('{:>10,.0f} {:>6d} {:>9,.2f} {:>10,.0f}  {:<6} {}'.format(
            existing, qty, s['price'], qty * s['price'], s['ticker'], s['name']))


if __name__ == '__main__':
    main()
