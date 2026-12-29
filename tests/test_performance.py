from html import unescape
import json
import re
import sqlite3
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from bb_mini.performance import identity, load_policy, recommendation, recommendations, run_rows, ticket_metrics
from bb_mini.board.server import render_board
from bb_mini.store import WorkflowError, write_record
from bb_mini.workers.telemetry import SCHEMA


class PerformanceTests(unittest.TestCase):
    def fixture(self, outcomes, *, cost=0.1, reported=True, prefix='T', model='model-a'):
        tickets, attempts, runs = {}, {}, {}
        for i, outcome in enumerate(outcomes, 1):
            ident = f'{prefix}-{i}'
            tickets[ident] = {'type': 'bug', 'domain': 'frontend', 'difficulty': 'easy',
                              'merge': {'reference': 'fixture', 'recorded_at': '2024-01-02T00:00:00+00:00'} if outcome == 'completed' else None}
            result = {'completed': 'PASS', 'needs_work': 'FAIL', 'blocked': 'BLOCKED', 'pending': None, 'quota': 'BLOCKED'}[outcome]
            attempts[ident] = [({'attempt': 1, 'provider': 'codex', 'model': model, 'effort': 'low', 'result': result}, '')]
            runs[(ident, 1)] = {'cli': 'codex', 'model': model, 'effort': 'low', 'model_reported': reported,
                                'effort_reported': reported, 'started': 1704067200.0, 'finished': 1704067260.0,
                                'phase': 'rate_limited' if outcome == 'quota' else 'exited',
                                'usage': {} if cost is None else {'estimated_cost_usd': cost}, 'usage_partial': 0}
        return tickets, attempts, runs

    def catalog(self):
        return {'providers': {'codex': {'updated_at': datetime.now(timezone.utc).isoformat(),
            'models': [{'id': 'model-a', 'effort_levels': ['low']}, {'id': 'model-b', 'effort_levels': ['low']}]}}}

    def test_ticket_outcomes_cost_and_elapsed_are_not_attempt_counts(self):
        tickets, attempts, runs = self.fixture(['completed', 'needs_work', 'quota', 'blocked', 'pending'])
        attempts['T-1'].insert(0, ({'attempt': 2, 'provider': 'codex', 'model': 'model-a', 'effort': 'low', 'result': 'FAIL'}, ''))
        runs[('T-1', 2)] = dict(runs[('T-1', 1)])
        data = ticket_metrics(tickets, attempts, runs)
        group = data['groups'][0]
        self.assertEqual((group['completed'], group['needs_work'], group['infrastructure'], group['blocked'], group['pending']), (1,1,1,1,1))
        self.assertEqual(group['evaluated'], 2)
        self.assertEqual(group['first_pass'], 0)
        self.assertAlmostEqual(group['costs']['estimated_cost']['median'], 0.2)
        self.assertIsNone(group['costs']['reported_cost']['median'])
        self.assertEqual(group['duration_median'], 86400)

    def test_changes_requested_counts_as_needs_work_until_retried(self):
        tickets, attempts, runs = self.fixture(['completed', 'pending'])
        returned = attempts['T-2'][0][0]
        returned.update(result='PASS', review={'decision': 'changes_requested'})

        group = ticket_metrics(tickets, attempts, runs)['groups'][0]
        self.assertEqual((group['needs_work'], group['pending'], group['evaluated']), (1, 0, 2))
        self.assertEqual(group['completion_rate'], .5)
        self.assertEqual(group['first_pass_rate'], .5)

        retry = {key: value for key, value in returned.items() if key != 'review'}
        attempts['T-2'].append((dict(retry, attempt=2), ''))
        runs[('T-2', 2)] = dict(runs[('T-2', 1)])
        group = ticket_metrics(tickets, attempts, runs)['groups'][0]
        self.assertEqual((group['needs_work'], group['pending'], group['evaluated']), (0, 1, 1))

    def test_retry_failure_supersedes_previous_rate_limit(self):
        tickets, attempts, runs = self.fixture(['completed', 'quota'])
        attempts['T-2'].append((dict(attempts['T-2'][0][0], attempt=2, result='FAIL'), ''))
        runs[('T-2', 2)] = dict(runs[('T-2', 1)], phase='exited')

        group = ticket_metrics(tickets, attempts, runs)['groups'][0]
        self.assertEqual((group['needs_work'], group['infrastructure'], group['evaluated']), (1, 0, 2))
        self.assertEqual(group['completion_rate'], .5)

    def test_mixed_configs_are_excluded_and_costs_remain_visible(self):
        tickets, attempts, runs = self.fixture(['completed'])
        attempts['T-1'].append(({'attempt': 2, 'provider': 'codex', 'model': 'model-b', 'effort': 'low', 'result': 'PASS'}, ''))
        runs[('T-1', 2)] = dict(runs[('T-1', 1)], model='model-b')
        data = ticket_metrics(tickets, attempts, runs)
        self.assertEqual(data['groups'], [])
        self.assertEqual(data['excluded']['mixed'], 1)
        self.assertAlmostEqual(data['mixed_tickets'][0]['estimated_cost'], .2)
        self.assertEqual(len(data['mixed_tickets'][0]['attempts']), 2)

    def test_missing_telemetry_and_mismatched_report_are_not_attributed(self):
        tickets, attempts, runs = self.fixture(['completed', 'completed', 'completed'])
        del runs[('T-1', 1)]
        runs[('T-2', 1)]['model'] = 'different-reported-model'
        runs[('T-3', 1)]['usage_partial'] = 1
        data = ticket_metrics(tickets, attempts, runs)
        self.assertEqual(data['excluded']['unmonitored'], 1)
        self.assertEqual(data['excluded']['unknown_configuration'], 1)
        self.assertEqual(data['groups'][0]['costs']['estimated_cost']['covered'], 0)

    def test_recommendation_requires_thresholds_confirmed_identity_and_fresh_catalog(self):
        tickets, attempts, runs = self.fixture(['completed'] * 20)
        data = ticket_metrics(tickets, attempts, runs)
        self.assertEqual(recommendation(data, self.catalog(), 'bug', 'frontend', 'easy')['status'], 'selected')
        runs[('T-1', 1)]['effort_reported'] = 0
        data = ticket_metrics(tickets, attempts, runs)
        self.assertEqual(recommendation(data, self.catalog(), 'bug', 'frontend', 'easy')['status'], 'insufficient')
        stale = self.catalog()
        stale['providers']['codex']['updated_at'] = (datetime.now(timezone.utc) - timedelta(days=31)).isoformat()
        runs[('T-1', 1)]['effort_reported'] = 1
        data = ticket_metrics(tickets, attempts, runs)
        self.assertEqual(recommendation(data, stale, 'bug', 'frontend', 'easy')['status'], 'insufficient')

    def test_launch_flags_confirm_configuration_without_cli_reports(self):
        tickets, attempts, runs = self.fixture(['completed'] * 20, reported=False)
        for run in runs.values():
            run.update(model_pinned=1, effort_pinned=1)
        data = ticket_metrics(tickets, attempts, runs)
        self.assertEqual(recommendation(data, self.catalog(), 'bug', 'frontend', 'easy')['status'], 'selected')

    def test_provider_model_names_match_their_requests(self):
        for cli, provider, requested, observed, expected in (
            ('claude', 'claude-code', 'haiku', 'claude-haiku-5-5', 'claude-haiku-5-5'),
            ('claude', 'claude-code', 'opus[1m]', 'claude-opus-5-6', 'claude-opus-5-6'),
            ('claude', 'claude-code', 'opus', 'claude-haiku-5-5', None),
            ('claude', 'claude-code', 'claude-opus-5', 'claude-opus-5-5', None),
            ('agy', 'antigravity', 'gemini-4-neon-low', 'gemini-4-neon', 'gemini-4-neon'),
        ):
            with self.subTest(requested=requested, observed=observed):
                run = {'cli': cli, 'model': observed, 'effort': 'low', 'model_reported': 1, 'effort_reported': 0}
                result = identity({'provider': provider, 'model': requested, 'effort': 'low'}, run)
                self.assertEqual(result and result[1], expected)

    def test_provisional_outcomes_and_invalid_policy_fail_closed(self):
        for outcomes, status in ((['completed'] * 19 + ['needs_work'], 'selected'),
                                 (['completed'] * 15 + ['needs_work'] * 5, 'insufficient'),
                                 (['completed'] * 20 + ['pending'] * 2, 'selected'),
                                 (['completed'] * 20 + ['pending'] * 10, 'review')):
            with self.subTest(outcomes=outcomes):
                data = ticket_metrics(*self.fixture(outcomes))
                self.assertEqual(recommendation(data, self.catalog(), 'bug', 'frontend', 'easy')['status'], status)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'performance-policy.json').write_text('{"quality": 4}')
            write_record(root / 'tickets/T-1.md', {'id': 'T-1', 'title': 'Readable ticket'}, '# Readable ticket')
            board = render_board(root, live=True)
            self.assertIn("Readable ticket", board)
            self.assertIn("Performance unavailable", board)
            with self.assertRaises(WorkflowError):
                load_policy(root)
            (root / 'performance-policy.json').write_text('{"evaluated": 30}')
            self.assertEqual(load_policy(root)['evaluated'], 30)

    def test_zero_cost_coverage_still_requires_a_median_cost(self):
        missing = self.fixture(['completed'] * 20, cost=None)
        observed = self.fixture(['completed'] * 20, cost=0, prefix='B', model='model-b')
        policy = dict(ticket_metrics(*missing)['thresholds'], cost_coverage=0)
        data = ticket_metrics(*missing, policy=policy)
        self.assertEqual(recommendation(data, self.catalog(), 'bug', 'frontend', 'easy')['status'], 'insufficient')
        data = ticket_metrics(*[{**left, **right} for left, right in zip(missing, observed)], policy=policy)
        result = recommendation(data, self.catalog(), 'bug', 'frontend', 'easy')
        self.assertEqual(result['status'], 'selected')
        self.assertEqual(result['selection']['model'], 'model-b')

    def test_close_costs_require_user_decision(self):
        a = self.fixture(['completed'] * 20, cost=.1)
        b = self.fixture(['completed'] * 20, cost=.11, prefix='B', model='model-b')
        combined = [{**left, **right} for left, right in zip(a, b)]
        data = ticket_metrics(*combined)
        self.assertEqual(recommendation(data, self.catalog(), 'bug', 'frontend', 'easy')['status'], 'review')
        self.assertEqual(recommendation(data, self.catalog(), 'bug', None, 'easy')['status'], 'insufficient')

    def test_overlapping_cost_intervals_require_user_decision(self):
        a = self.fixture(['completed'] * 20, cost=.1)
        b = self.fixture(['completed'] * 20, cost=.16, prefix='B', model='model-b')
        for index in range(1, 21):
            a[2][(f'T-{index}', 1)]['usage']['estimated_cost_usd'] = .01 if index <= 10 else .19
        data = ticket_metrics(*[{**left, **right} for left, right in zip(a, b)])
        result = recommendation(data, self.catalog(), 'bug', 'frontend', 'easy')
        self.assertEqual(result['status'], 'review')
        self.assertIn('intervals overlap', result['reason'])

    def test_cli_reports_insufficient_without_data_and_supports_domain(self):
        with tempfile.TemporaryDirectory() as folder:
            cli = Path(__file__).resolve().parents[1] / 'bb'
            created = subprocess.run([cli, '--root', folder, 'new', 'T-1', '--title', 'A', '--description', 'B',
                '--acceptance', 'C', '--type', 'bug', '--domain', 'frontend', '--difficulty', 'easy'], capture_output=True, text=True)
            self.assertEqual(created.returncode, 0, created.stderr)
            result = subprocess.run([cli, '--root', folder, 'performance', '--type', 'bug', '--domain', 'frontend',
                                     '--difficulty', 'easy'], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)['recommendation']['status'], 'insufficient')

    def test_cli_defaults_to_recent_data_and_supports_all_time(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            tickets, attempts, runs = self.fixture(['completed'])
            tickets['T-1'].update(id='T-1', title='Historic', dependencies=[])
            attempts['T-1'][0][0].update(ticket_id='T-1', worker='fixture')
            write_record(root / 'tickets/T-1.md', tickets['T-1'], '# Historic')
            write_record(root / 'handoffs/T-1/H-1.md', attempts['T-1'][0][0], '# Handoff')
            (root / 'tickets/T-2.md').write_text('broken ticket')
            write_record(root / 'tickets/T-3.md', dict(tickets['T-1'], id='T-3'), '# Broken handoff')
            (root / 'handoffs/T-3').mkdir()
            (root / 'handoffs/T-3/H-1.md').write_text('broken handoff')
            (root / '.telemetry').mkdir()
            with sqlite3.connect(root / '.telemetry/workers.sqlite3') as connection:
                connection.executescript(SCHEMA)
                connection.execute("INSERT INTO runs(ticket_id,attempt,started,finished,phase,cli,model,effort,model_reported,effort_reported,usage) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                                   ('T-1', 1, 1704067200, 1704067260, 'exited', 'codex', 'model-a', 'low', 1, 1, '{"estimated_cost_usd":0.1}'))
            cli = Path(__file__).resolve().parents[1] / 'bb'
            command = [cli, '--root', str(root), 'performance', '--type', 'bug', '--domain', 'frontend', '--difficulty', 'easy']
            recent = json.loads(subprocess.run(command, check=True, capture_output=True, text=True).stdout)
            history = json.loads(subprocess.run(command + ['--all-time'], check=True, capture_output=True, text=True).stdout)
            self.assertEqual(recent['metrics']['groups'], [])
            self.assertEqual(history['metrics']['groups'][0]['evaluated'], 1)
            self.assertEqual(history['metrics']['skipped_tickets'], ['T-2', 'T-3'])
            self.assertIsNone(history['metrics']['period']['since'])
            board = render_board(root, live=True)
            self.assertIn("data-perf-period aria-label='Period'>", board)
            data = json.loads(unescape(re.search(r"data-performance='([^']*)'", board)[1]))
            self.assertEqual([(row['ticket'], row['model'], row['cost'], row['cost_estimated'], row['audit']) for row in data['runs']],
                             [('T-1', 'model-a', 0.1, True, None)])
            self.assertEqual(data['recommendations'], [])

    def test_board_recommendation_uses_the_available_cost_basis(self):
        data = ticket_metrics(*self.fixture(['completed'] * 20))
        choice, = recommendations(data, self.catalog())
        self.assertEqual((choice['scope'], choice['status'], choice['model']), (('bug', 'frontend', 'easy'), 'selected', 'model-a'))

    def test_run_rows_keep_mixed_tickets_and_prefer_reported_cost(self):
        tickets, attempts, runs = self.fixture(['completed'])
        attempts['T-1'].append(({'attempt': 2, 'provider': 'codex', 'model': 'model-b', 'effort': 'low', 'result': 'PASS'}, ''))
        runs[('T-1', 2)] = dict(runs[('T-1', 1)], model='model-b', started=1704067300.0, finished=1704067330.0,
                                usage={'reported_cost_usd': 0.2, 'estimated_cost_usd': 0.3}, audit={'context_tokens': 5})
        self.assertEqual(ticket_metrics(tickets, attempts, runs)['groups'], [])
        latest, first = run_rows(tickets, attempts, runs)
        self.assertEqual((latest['model'], latest['seconds'], latest['cost'], latest['cost_estimated'], latest['audit']),
                         ('model-b', 30, 0.2, False, {'context_tokens': 5}))
        self.assertIsNone(first['audit'])


if __name__ == '__main__':
    unittest.main()
