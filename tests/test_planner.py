"""Tests for planner.py (offline)."""

import datetime as dt
import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import planner     # noqa: E402

TODAY = dt.date(2026, 12, 3)
CONFIG = dict(planner.DEFAULT_CONFIG, broker='Fidelity')


def ranking(order, date=None):
    """order: list of tickers, best first; price 100 each."""
    return dict(date=date or time.time(), data=[
        dict(ticker=t, name=t + ' Inc', rank=i + 1, price=100.0)
        for i, t in enumerate(order)])


def tickers(n, prefix='T'):
    return ['{}{:03d}'.format(prefix, i) for i in range(n)]


def tick_all(body):
    return body.replace('- [ ]', '- [x]')


class TestPlan(unittest.TestCase):

    def test_initial_build_five_a_day(self):
        state = planner.new_state(CONFIG)
        rk = ranking(tickers(500))
        trades, notes = planner.plan_trades(rk, state, CONFIG, TODAY)
        self.assertEqual([t['ticker'] for t in trades], tickers(5))
        self.assertTrue(all(t['action'] == 'BUY' and t['amount'] == 1000
                            for t in trades))
        self.assertIn('95 more top-100', ' '.join(notes))

    def test_full_build_over_20_days(self):
        state = planner.new_state(CONFIG)
        rk = ranking(tickers(500))
        for day in range(25):
            trades, _ = planner.plan_trades(rk, state, CONFIG, TODAY)
            body = planner.render_plan(trades, [], state, CONFIG, rk, TODAY)
            planner.record(state, day, tick_all(body))
        self.assertEqual(len(state['holdings']), 100)
        self.assertAlmostEqual(state['cash'], 0.0)
        self.assertEqual(set(state['holdings']), set(tickers(100)))

    def full_portfolio(self):
        state = planner.new_state(CONFIG)
        for t in tickers(100):
            state['holdings'][t] = dict(shares=10.0, cost=1000.0,
                                        last_price=100.0)
        state['cash'] = 0.0
        return state

    def test_hold_between_100_and_125(self):
        state = self.full_portfolio()
        order = tickers(500)
        order.remove('T110'); order.insert(0, 'T110')  # jumps to #1
        rk = ranking(order)               # T099 is now #101, T098 #100
        trades, _ = planner.plan_trades(rk, state, CONFIG, TODAY)
        self.assertEqual(trades, [])      # T099 at #101 is held, no cash

    def test_sell_below_125_and_replace(self):
        state = self.full_portfolio()
        order = tickers(500)
        order.remove('T003'); order.append('T003')    # falls to #500
        order.remove('T150'); order.insert(0, 'T150')  # jumps to #1
        trades, _ = planner.plan_trades(ranking(order), state, CONFIG, TODAY)
        self.assertEqual([(t['action'], t['ticker']) for t in trades],
                         [('SELL', 'T003'), ('BUY', 'T150')])
        self.assertAlmostEqual(trades[1]['amount'], 1000)

    def test_sells_first_and_capped(self):
        state = self.full_portfolio()
        order = tickers(500)
        losers = order[:8]
        order = order[8:] + losers        # 8 holdings fall to the bottom
        trades, notes = planner.plan_trades(ranking(order), state, CONFIG,
                                            TODAY)
        self.assertEqual([t['action'] for t in trades], ['SELL'] * 5)
        self.assertIn('3 more sell', ' '.join(notes))

    def test_missing_needs_two_days(self):
        state = self.full_portfolio()
        order = [t for t in tickers(500) if t != 'T010']
        trades, notes = planner.plan_trades(ranking(order), state, CONFIG,
                                            TODAY)
        self.assertNotIn('T010', [t['ticker'] for t in trades])
        self.assertIn('T010 is missing', ' '.join(notes))
        trades, _ = planner.plan_trades(ranking(order), state, CONFIG,
                                        TODAY + dt.timedelta(days=1))
        self.assertEqual(trades[0]['action'], 'SELL')
        self.assertEqual(trades[0]['ticker'], 'T010')

    def test_mass_missing_means_no_trades(self):
        state = self.full_portfolio()
        order = [t for t in tickers(500) if t not in ('T001', 'T002', 'T003',
                                                       'T004')]
        trades, notes = planner.plan_trades(ranking(order), state, CONFIG,
                                            TODAY + dt.timedelta(days=5))
        self.assertEqual(trades, [])
        self.assertIn('data problem', notes[0])

    def test_missing_reset_when_back(self):
        state = self.full_portfolio()
        order = [t for t in tickers(500) if t != 'T010']
        planner.plan_trades(ranking(order), state, CONFIG, TODAY)
        planner.plan_trades(ranking(tickers(500)), state, CONFIG,
                            TODAY + dt.timedelta(days=1))
        self.assertNotIn('T010', state['missing'])

    def test_stale_ranking_no_trades(self):
        state = planner.new_state(CONFIG)
        rk = ranking(tickers(500), date=time.time() - 200 * 3600)
        trades, notes = planner.plan_trades(rk, state, CONFIG, TODAY)
        self.assertEqual(trades, [])
        self.assertIn('hours old', notes[0])

    def test_budget_cap(self):
        cfg = dict(CONFIG, budget=2500.0)
        state = planner.new_state(cfg)
        trades, _ = planner.plan_trades(ranking(tickers(500)), state, cfg,
                                        TODAY)
        self.assertEqual([t['amount'] for t in trades], [25.0] * 5)  # 2500/100


    def test_exclude_partnerships(self):
        cfg = dict(CONFIG, exclude_partnerships=True, allow_tickers=['T002'],
                   exclude_tickers=['T004'])
        rk = ranking(tickers(500))
        for r in rk['data'][:3]:
            r['partnership'] = True              # T000, T001, T002
        state = planner.new_state(cfg)
        trades, notes = planner.plan_trades(rk, state, cfg, TODAY)
        self.assertEqual([t['ticker'] for t in trades],
                         ['T002', 'T003', 'T005', 'T006', 'T007'])
        self.assertIn('T000, T001, T004', ' '.join(notes))


class TestRecord(unittest.TestCase):

    def setUp(self):
        self.state = planner.new_state(CONFIG)
        self.rk = ranking(tickers(500))
        trades, _ = planner.plan_trades(self.rk, self.state, CONFIG, TODAY)
        self.body = planner.render_plan(trades, [], self.state, CONFIG,
                                        self.rk, TODAY)

    def test_tick_one_records_one(self):
        body = self.body.replace('- [ ]', '- [x]', 1)
        changes = planner.record(self.state, 7, body)
        self.assertEqual(changes, ['done 7:BUY:T000'])
        self.assertEqual(list(self.state['holdings']), ['T000'])
        self.assertAlmostEqual(self.state['cash'], 99000)

    def test_idempotent_and_untick(self):
        body = tick_all(self.body)
        planner.record(self.state, 7, body)
        self.assertEqual(planner.record(self.state, 7, body), [])
        self.assertEqual(len(self.state['holdings']), 5)
        planner.record(self.state, 7, self.body)         # untick all
        self.assertEqual(self.state['holdings'], {})
        self.assertAlmostEqual(self.state['cash'], 100000)

    def test_sell_and_undo_restores_position(self):
        planner.record(self.state, 7, tick_all(self.body))
        order = tickers(500)
        order.append(order.pop(0))                       # T000 to bottom
        trades, _ = planner.plan_trades(ranking(order), self.state, CONFIG,
                                        TODAY)
        body = planner.render_plan(trades, [], self.state, CONFIG,
                                   self.rk, TODAY)
        sell_only = '\n'.join(l.replace('- [ ]', '- [x]') if 'SELL' in l else l
                              for l in body.splitlines())
        planner.record(self.state, 8, sell_only)
        self.assertNotIn('T000', self.state['holdings'])
        self.assertAlmostEqual(self.state['cash'], 96000)
        planner.record(self.state, 8, body)              # untick the sell
        self.assertIn('T000', self.state['holdings'])
        self.assertAlmostEqual(self.state['cash'], 95000)

    def test_cli_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = {k: os.path.join(tmp, k) for k in
                     ('state.json', 'config.json', 'rank.json', 'plan.md')}
            json.dump(dict(broker='Fidelity'), open(paths['config.json'], 'w'))
            json.dump(self.rk, open(paths['rank.json'], 'w'))
            planner.main(['plan', '--state', paths['state.json'],
                          '--config', paths['config.json'],
                          '--ranking', paths['rank.json'],
                          '--out', paths['plan.md']])
            body = tick_all(open(paths['plan.md']).read())
            open(paths['plan.md'], 'w').write(body)
            planner.main(['record', '--state', paths['state.json'],
                          '--issue', '3', '--body', paths['plan.md']])
            state = json.load(open(paths['state.json']))
        self.assertEqual(len(state['holdings']), 5)


if __name__ == '__main__':
    unittest.main()
