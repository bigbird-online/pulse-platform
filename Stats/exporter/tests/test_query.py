from datetime import datetime, timedelta
from decimal import Decimal
import contextlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'exporter'))
from pulse_stats import query, query_cli  # noqa: E402

SCRIPT = ROOT / 'exporter/pulse-stats-query.py'
APP_FIXTURE = ROOT / 'PulseStats/Resources/Fixtures/cost-dashboard-v1.json'
PUBLICATION = ROOT / 'exporter/tests/fixtures/published-tenant-seven-v1.json'


def metric(mid, value, unit='count', **extra):
    return {'id': mid, 'value': value, 'unit': unit, 'status': 'available', 'quality': 'validated',
            'reason': None, 'observed_at': '2026-10-06T10:20:00+00:00', 'scope': 'fixture', **extra}


def app_snapshot(generated):
    expires = generated + timedelta(minutes=45)
    return {
        'schema_version': 'pulse.monitoring.snapshot.v2', 'generated_at': generated.isoformat(),
        'expires_at': expires.isoformat(), 'baseline_version': '0.2.1',
        'overall': {'coverage': 'partial', 'headline': '0 open incidents', 'open_incident_count': 0,
                    'runtime_health': 'ok'},
        'alert_tiers': {'act': 1, 'watch': 0, 'done': 0},
        'alerts': [{'tier': 'act', 'title': 'fixture act', 'work_item_id': 'wi_20261001_001'}],
        'capabilities': [{'id': 'oikos.platform_health', 'health': 'ok', 'implementation_status': 'active_validated',
                          'freshness': {'state': 'fresh'}, 'reason': 'fixture'}],
        'incidents': [], 'provenance': {'producer': {'name': 'fixture', 'version': '1'}, 'sources': []},
        'metrics': [
            metric('harness.wi.day_created', 2), metric('harness.wi.day_closed', 1),
            metric('harness.wi.iso_week_created', 5), metric('harness.wi.iso_week_closed', 3),
            metric('harness.wi.month_created', 9), metric('harness.wi.month_closed', 7),
            metric('relay.cc.used_percent', 55, 'percent'), metric('relay.cc.resets_at', 1791541200, 'unix_seconds'),
            metric('relay.cc.5h_used_percent', 33, 'percent'), metric('relay.codex.used_percent', 19, 'percent'),
            metric('relay.codex.resets_at', 1791545597, 'unix_seconds'),
            metric('work.board', [{'id': 'board', 'kind': 'board', 'wi_total': 2},
                                  {'id': 'wi_20261001_001', 'kind': 'wi', 'agent': 'pulse', 'work_item_id': 'wi_20261001_001'},
                                  {'id': 'wi_20261001_002', 'kind': 'wi', 'agent': 'duke', 'work_item_id': 'wi_20261001_002'}],
                   'list'),
            metric('automation.tasks', [{'id': 'morning-news', 'status': '已送达'},
                                        {'id': 's1-daily', 'status': '暂停待恢复', 'category': 'inactive', 'category_title': '未激活',
                                         'category_origin_title': '报告与复盘', 'history': 'tcloud · s2-weekly · 上期欠交 1 轮'}], 'tasks'),
            metric('oikos.platform.nodes', [{'id': 'C1-ownermac', 'status': 'ok'}], 'nodes'),
        ],
    }


class QueryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.publication = self.dir / 'cost.json'
        shutil.copyfile(PUBLICATION, self.publication)
        self.publication.chmod(0o600)
        self.cost = json.loads(self.publication.read_bytes())
        self.now = datetime.fromisoformat(self.cost['generated_at']) + timedelta(minutes=1)
        self.app = self.dir / 'snapshot-v2.json'
        self.app.write_text(json.dumps(app_snapshot(self.now - timedelta(minutes=5))))
        self.app.chmod(0o600)

    def run_query(self, *argv, now=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(query_cli.main([*argv, '--snapshot', str(self.app), '--cost-dashboard', str(self.publication)],
                                        now=now or self.now, home=self.dir), 0)
        return json.loads(out.getvalue())

    def test_every_answer_carries_schema_and_source_freshness(self):
        for name in query.QUERIES:
            if name == 'agent_day':
                continue  # Reads Git checkouts, not the App or cost publication: test_agent_day.
            argv = [name] + (['--work-item-id', 'wi_20261001_001'] if name == 'wi' else [])
            document = self.run_query(*argv)
            self.assertEqual(document['schema'], 'pulse_stats_query/v1')
            self.assertTrue(document['sources'], name)
            for entry in document['sources'].values():
                self.assertIn('generated_at', entry)
                self.assertIn('stale', entry)

    def test_cost_rows_and_group_totals_match_published_summary(self):
        document = self.run_query('cost', '--period', 'month', '--group', 'agent')
        view = next(v for v in self.cost['views'] if v['period'] == 'month')
        groups = document['result']['groups']
        self.assertEqual(sum(g['event_count'] for g in groups), view['summary']['usage']['event_count'])
        rows = self.run_query('cost', '--period', 'month')['result']['rows']
        self.assertEqual(len(rows), len(view['groups']))
        self.assertEqual(sum(Decimal(g['amount_usd']) for g in groups),
                         sum(Decimal(r['amount_usd'] or 0) for r in rows))
        self.assertEqual(document['result']['summary']['amount_usd'], query.amount(view['summary']['cost'])[0])

    def test_cost_filters_by_agent(self):
        agent = self.cost['views'][2]['groups'][0]['key']['agent']
        rows = self.run_query('cost', '--period', 'month', '--agent', agent)['result']['rows']
        self.assertTrue(rows)
        self.assertTrue(all(r['key']['agent'] == agent for r in rows))

    def test_displayed_amount_follows_app_rule(self):
        self.assertEqual(query.amount({'machine_cash_usd': '2', 'partial_machine_cash_usd': '1'}), ('2', True))
        self.assertEqual(query.amount({'machine_cash_usd': None, 'partial_machine_cash_usd': '1',
                                       'priced_machine_cash_usd': '1.5', 'priced_event_count': 3}), ('1.5', False))
        self.assertEqual(query.amount({'machine_cash_usd': None, 'partial_machine_cash_usd': '1'}), ('1', False))

    def test_overview_uses_period_metrics_and_cost(self):
        result = self.run_query('overview', '--period', 'week')['result']
        self.assertEqual(result['wi_created']['value'], 5)
        self.assertEqual(result['wi_closed']['value'], 3)
        self.assertEqual(result['platform_runtime'], 'ok')
        self.assertEqual(result['quota_used_percent'], {'cc': 55, 'codex': 19, 'grok': None})
        # This publication has no priced total: the App shows a dash, not zero.
        self.assertIsNone(result['total_cost_usd'])
        self.assertFalse(result['total_cost_complete'])
        self.assertTrue(result['active_agents'])

    def test_quotas_board_automation_health_and_wi(self):
        quotas = self.run_query('quotas')['result']
        self.assertEqual(quotas['cc']['5h_used_percent']['value'], 33)
        self.assertEqual((quotas['grok']['used_percent']['value'], quotas['grok']['used_percent']['reason']),
                         (None, 'quota_source_unavailable'))
        board = self.run_query('board', '--agent', 'duke')['result']
        self.assertEqual([r['id'] for r in board['board']['value']], ['board', 'wi_20261001_002'])
        self.assertEqual(len(board['act']), 1)
        tasks = self.run_query('automation')['result']['value']
        self.assertEqual(tasks[0]['id'], 'morning-news')
        # Rows pass through whole: the card's layout fields reach the query unchanged.
        self.assertEqual({k: tasks[1][k] for k in ('category', 'category_origin_title', 'history')},
                         {'category': 'inactive', 'category_origin_title': '报告与复盘', 'history': 'tcloud · s2-weekly · 上期欠交 1 轮'})
        self.assertEqual(self.run_query('health')['result']['oikos_nodes']['value'][0]['status'], 'ok')
        wi = self.run_query('wi', '--work-item-id', 'wi_20261001_001')['result']
        self.assertEqual(len(wi['board']), 1)
        self.assertEqual(len(wi['alerts']), 1)
        self.assertIsNone(wi['project_page'])
        self.assertEqual(set(wi['cost_by_period']), {'today', 'week', 'month'})

    def test_codex_and_cc_windows_past_their_reset_are_unknown_at_query_time(self):
        snapshot = app_snapshot(self.now - timedelta(minutes=5))
        past, later = int((self.now - timedelta(minutes=1)).timestamp()), int((self.now + timedelta(days=3)).timestamp())
        snapshot['metrics'] = [m for m in snapshot['metrics'] if not m['id'].startswith(('relay.codex.', 'relay.cc.'))] + [
            metric('relay.codex.used_percent', 19, 'percent'), metric('relay.codex.resets_at', later, 'unix_seconds'),
            # The 5-hour window reset after the snapshot was taken.
            metric('relay.codex.5h_used_percent', 80, 'percent'), metric('relay.codex.5h_resets_at', past, 'unix_seconds'),
            # Weekly current, 5-hour missing: stays unknown with its own reason.
            metric('relay.cc.used_percent', 55, 'percent'), metric('relay.cc.resets_at', later, 'unix_seconds'),
            {**metric('relay.cc.5h_used_percent', None, 'percent'), 'status': 'unknown',
             'reason': 'five_hour_window_unavailable', 'observed_at': None}]
        self.app.write_text(json.dumps(snapshot))
        quotas = self.run_query('quotas')['result']
        self.assertEqual(quotas['codex']['used_percent']['value'], 19)
        for key in ('5h_used_percent', '5h_resets_at'):
            self.assertEqual((quotas['codex'][key]['status'], quotas['codex'][key]['value'],
                              quotas['codex'][key]['reason']), ('unknown', None, 'quota_window_elapsed'), key)
        self.assertEqual(quotas['cc']['used_percent']['value'], 55)
        self.assertEqual((quotas['cc']['5h_used_percent']['value'], quotas['cc']['5h_used_percent']['reason']),
                         (None, 'five_hour_window_unavailable'))
        # A weekly window past its reset leaves the overview figure unknown too.
        snapshot['metrics'] = [dict(m, value=past) if m['id'] == 'relay.codex.resets_at' else m for m in snapshot['metrics']]
        self.app.write_text(json.dumps(snapshot))
        self.assertIsNone(self.run_query('overview', '--period', 'today')['result']['quota_used_percent']['codex'])
        self.assertEqual(self.run_query('quotas')['result']['codex']['used_percent']['reason'], 'quota_window_elapsed')

    def test_query_judges_old_and_mistimed_readings_like_the_app(self):
        """Old snapshots and clock anomalies: the query and the App read the same verdict."""
        later = int((self.now + timedelta(days=3)).timestamp())

        def reading(observed, **extra):
            return {**metric('x', 40, 'percent'), 'observed_at': observed.isoformat(), **extra}

        def quotas(codex):
            snapshot = app_snapshot(self.now - timedelta(minutes=5))
            snapshot['metrics'] = [m for m in snapshot['metrics'] if not m['id'].startswith('relay.codex.')] + [
                dict(m, id='relay.codex.' + key) for key, m in codex.items()]
            self.app.write_text(json.dumps(snapshot))
            return self.run_query('quotas')['result']['codex'], self.run_query('overview', '--period', 'today')['result']

        cases = (
            # An old snapshot without a 5-hour reset time: older than 5 hours is not current.
            ('5h without reset, 6 hours old', {'used_percent': reading(self.now - timedelta(hours=1)),
                                               'resets_at': metric('r', later, 'unix_seconds'),
                                               '5h_used_percent': reading(self.now - timedelta(hours=6))},
             '5h_used_percent', 'quota_window_elapsed'),
            ('weekly without reset, 8 days old', {'used_percent': reading(self.now - timedelta(days=8))},
             'used_percent', 'quota_window_elapsed'),
            ('weekly read in the future', {'used_percent': reading(self.now + timedelta(minutes=5)),
                                           'resets_at': metric('r', later, 'unix_seconds')},
             'used_percent', 'quota_from_future'),
            ('weekly read before its window', {'used_percent': reading(self.now - timedelta(days=5)),
                                               'resets_at': metric('r', later, 'unix_seconds')},
             'used_percent', 'quota_outside_current_window'),
            # A malformed read time blanks only this window, as in the App.
            ('weekly read time malformed', {'used_percent': {**reading(self.now), 'observed_at': 'invalid'},
                                            'resets_at': metric('r', later, 'unix_seconds')},
             'used_percent', 'invalid_quota_time'),
        )
        for name, codex, key, reason in cases:
            with self.subTest(name):
                section, overview = quotas(codex)
                self.assertEqual((section[key]['state'], section[key]['value'], section[key]['reason']),
                                 ('unknown', None, reason))
                if key == 'used_percent':
                    self.assertIsNone(overview['quota_used_percent']['codex'])
        section, overview = quotas({'used_percent': reading(self.now - timedelta(hours=1)),
                                    'resets_at': metric('r', later, 'unix_seconds')})
        self.assertEqual((section['used_percent']['state'], section['used_percent']['value']), ('current', 40))
        self.assertEqual(overview['quota_used_percent']['codex'], 40)

    def test_health_names_the_resource_verdict_like_the_app(self):
        snapshot = app_snapshot(self.now - timedelta(minutes=5))
        self.app.write_text(json.dumps(snapshot))
        self.assertEqual(self.run_query('health')['result']['oikos_evidence'], 'incomplete')
        # Expired before publication: no rows, the source verdict says stale.
        snapshot['capabilities'][0]['freshness'] = {'state': 'stale'}
        snapshot['metrics'] = [m for m in snapshot['metrics'] if m['id'] != 'oikos.platform.nodes'] + [
            {**metric('oikos.platform.nodes', None, 'nodes'), 'status': 'unknown'}]
        self.app.write_text(json.dumps(snapshot))
        self.assertEqual(self.run_query('health')['result']['oikos_evidence'], 'expired')
        snapshot['capabilities'][0]['freshness'] = {'state': 'error'}
        self.app.write_text(json.dumps(snapshot))
        self.assertEqual(self.run_query('health')['result']['oikos_evidence'], 'missing')
        # The publisher's own source names why the rows were withheld.
        for code, evidence in (('time_anomaly', 'time_anomaly'), ('incomplete', 'incomplete'),
                               ('unavailable', 'missing')):
            snapshot['provenance']['sources'] = [{'id': 'oikos-platform-health', 'freshness': 'unknown',
                                                  'error_code': code}]
            self.app.write_text(json.dumps(snapshot))
            self.assertEqual(self.run_query('health')['result']['oikos_evidence'], evidence, code)

    def with_agy(self, observed, rows):
        """A still-valid snapshot (generated 5 minutes ago) carrying an agy reading."""
        snapshot = app_snapshot(self.now - timedelta(minutes=5))
        snapshot['metrics'].append(metric('relay.agy.quota', rows, 'buckets', observed_at=observed.isoformat()))
        self.app.write_text(json.dumps(snapshot))

    def agy_rows(self, *resets):
        return [{'group': group, 'window': window, 'remaining_fraction': 0.5, 'resets_at': int(at.timestamp())}
                for group, window, at in resets]

    def test_agy_quota_drops_buckets_reset_since_the_snapshot(self):
        reset = self.now - timedelta(minutes=1)
        later = self.now + timedelta(days=6)
        self.with_agy(self.now - timedelta(minutes=10), self.agy_rows(
            ('Gemini Models', 'weekly', later), ('Gemini Models', '5h', reset),
            ('Claude and GPT models', 'weekly', later)))
        document = self.run_query('quotas')
        self.assertFalse(document['sources']['app_snapshot']['stale'])
        quota = document['result']['agy']['quota']
        self.assertEqual(quota['status'], 'available')
        self.assertEqual([(r['group'], r['window']) for r in quota['value']],
                         [('Gemini Models', 'weekly'), ('Claude and GPT models', 'weekly')])
        # Every bucket reset: unknown, not an empty available list.
        self.with_agy(self.now - timedelta(minutes=10), self.agy_rows(('Gemini Models', '5h', reset)))
        quota = self.run_query('quotas')['result']['agy']['quota']
        self.assertEqual((quota['status'], quota['value'], quota['reason']),
                         ('unknown', None, 'quota_window_elapsed'))

    def test_unused_agy_buckets_without_a_reset_time_stay_current(self):
        """A never-used bucket is full with no reset time (agy 1.5.22); the query keeps it as a reading."""
        reset = self.now - timedelta(minutes=1)
        unused = [{'group': 'Claude and GPT models', 'window': window, 'remaining_fraction': 1.0}
                  for window in ('weekly', '5h')]
        self.with_agy(self.now - timedelta(minutes=10), self.agy_rows(('Gemini Models', 'weekly', reset)) + unused)
        quota = self.run_query('quotas')['result']['agy']['quota']
        self.assertEqual((quota['status'], quota['state']), ('available', 'current'))
        self.assertEqual(quota['value'], unused + [
            {'group': 'Gemini Models', 'window': 'weekly', 'withheld': 'quota_window_elapsed'}])
        # A reset-less row that is not full is malformed and dropped.
        self.with_agy(self.now - timedelta(minutes=10), [{**unused[0], 'remaining_fraction': 0.5}])
        quota = self.run_query('quotas')['result']['agy']['quota']
        self.assertEqual((quota['status'], quota['value'], quota['reason']), ('unknown', None, 'invalid_quota_window'))

    def test_a_malformed_agy_row_is_dropped_and_other_readings_survive(self):
        later = self.now + timedelta(days=6)
        rows = self.agy_rows(('Gemini Models', 'weekly', later))
        self.with_agy(self.now - timedelta(minutes=10), rows + [
            {'group': [], 'window': 'weekly', 'remaining_fraction': 0.5, 'resets_at': int(later.timestamp())},
            {'group': 'Claude and GPT models', 'window': '5h', 'disabled': 1}])
        quotas = self.run_query('quotas')['result']
        # The malformed Claude/GPT row still names its group: it stays as a withheld weekly row.
        self.assertEqual(quotas['agy']['quota']['value'], rows + [
            {'group': 'Claude and GPT models', 'window': 'weekly', 'withheld': 'invalid_quota_window'}])
        self.assertEqual(quotas['cc']['used_percent']['value'], 55)
        # Only malformed rows: an explicit unknown, and the other subscriptions still read.
        self.with_agy(self.now - timedelta(minutes=10), [{'group': [], 'window': 'weekly', 'remaining_fraction': 0.5,
                                                          'resets_at': int(later.timestamp())}])
        quotas = self.run_query('quotas')['result']
        self.assertEqual((quotas['agy']['quota']['status'], quotas['agy']['quota']['value'],
                          quotas['agy']['quota']['reason']), ('unknown', None, 'invalid_quota_window'))
        self.assertEqual(quotas['codex']['used_percent']['value'], 19)

    def test_agy_group_whose_weekly_window_reset_since_the_snapshot_stays_withheld(self):
        """Published withheld rows pass through; a weekly reset after publication becomes one."""
        later = self.now + timedelta(days=6)
        reset = self.now - timedelta(minutes=1)
        withheld = {'group': 'Gemini 4 Argon', 'window': 'weekly', 'withheld': 'quota_window_elapsed'}
        self.with_agy(self.now - timedelta(minutes=10), self.agy_rows(
            ('Claude and GPT models', 'weekly', later), ('Gemini Models', 'weekly', reset)) + [withheld])
        quota = self.run_query('quotas')['result']['agy']['quota']
        self.assertEqual(quota['state'], 'current')
        self.assertEqual(quota['value'], self.agy_rows(('Claude and GPT models', 'weekly', later)) + [
            {'group': 'Gemini Models', 'window': 'weekly', 'withheld': 'quota_window_elapsed'}, withheld])

    def test_agy_reading_time_decides_stale_or_unknown_like_the_app(self):
        rows = self.agy_rows(('Gemini Models', 'weekly', self.now + timedelta(days=6)))
        for name, observed, state, reason in (
            ('just under an hour', self.now - timedelta(seconds=3599), 'current', None),
            ('an hour old', self.now - timedelta(hours=1), 'stale', 'quota_reading_stale'),
            ('read in the future', self.now + timedelta(minutes=2), 'unknown', 'quota_from_future'),
        ):
            with self.subTest(name):
                self.with_agy(observed, rows)
                quota = self.run_query('quotas')['result']['agy']['quota']
                self.assertEqual((quota['state'], quota['reason']), (state, reason))
        snapshot = app_snapshot(self.now - timedelta(minutes=5))
        snapshot['metrics'].append({**metric('relay.agy.quota', rows, 'buckets'), 'observed_at': None})
        self.app.write_text(json.dumps(snapshot))
        quota = self.run_query('quotas')['result']['agy']['quota']
        self.assertEqual((quota['state'], quota['value'], quota['reason']), ('unknown', None, 'quota_time_missing'))

    def test_adversarial_quota_values_never_show_a_figure(self):
        """NaN, huge, negative, text and malformed shapes per subscription: unknown, never a crash or a figure."""
        reset = int((self.now + timedelta(days=2)).timestamp())
        observed = (self.now - timedelta(minutes=10)).isoformat()
        for value in (float('nan'), -1, 10 ** 309, '40', [], {}, True, 1e300):
            for sub in ('codex', 'cc', 'grok'):
                with self.subTest(sub=sub, value=value):
                    snapshot = app_snapshot(self.now - timedelta(minutes=5))
                    snapshot['metrics'] = [m for m in snapshot['metrics'] if not m['id'].startswith(f'relay.{sub}.')] + [
                        metric(f'relay.{sub}.used_percent', value, 'percent', observed_at=observed),
                        metric(f'relay.{sub}.resets_at', reset, 'unix_seconds', observed_at=observed)]
                    self.app.write_text(json.dumps(snapshot, allow_nan=True))
                    section = self.run_query('quotas')['result'][sub]['used_percent']
                    self.assertEqual((section['value'], section['reason']), (None, 'invalid_quota_value'))
                    self.assertIsNone(self.run_query('overview', '--period', 'today')['result']['quota_used_percent'][sub])
        # "Available" agy without bucket rows is a broken reading, not a value to pass on.
        self.with_agy(self.now - timedelta(minutes=10), 'x')
        quota = self.run_query('quotas')['result']['agy']['quota']
        self.assertEqual((quota['value'], quota['reason']), (None, 'invalid_quota_window'))

    def test_a_huge_or_nonfinite_agy_row_never_ends_the_quota_query(self):
        later = int((self.now + timedelta(days=6)).timestamp())
        good = self.agy_rows(('Gemini Models', 'weekly', self.now + timedelta(days=6)))
        bad = [{'group': 'Claude and GPT models', 'window': 'weekly', 'remaining_fraction': 10 ** 309, 'resets_at': later},
               {'group': 'Gemini 4 Argon', 'window': 'weekly', 'remaining_fraction': -10 ** 309, 'resets_at': later},
               {'group': 'Claude and GPT models', 'window': '5h', 'remaining_fraction': 0.5, 'resets_at': 10 ** 309}]
        self.with_agy(self.now - timedelta(minutes=10), bad + good)
        quotas = self.run_query('quotas')['result']
        # The unreadable groups stay as withheld weekly rows, never as readings.
        self.assertEqual(quotas['agy']['quota']['value'], good + [
            {'group': group, 'window': 'weekly', 'withheld': 'invalid_quota_window'}
            for group in ('Claude and GPT models', 'Gemini 4 Argon')])
        self.assertEqual(quotas['codex']['used_percent']['value'], 19)

    def test_one_subscription_failing_leaves_the_others(self):
        real = query._judge_section

        def broken(name, section, now):
            if name == 'codex':
                raise RuntimeError('malformed')
            return real(name, section, now)

        with mock.patch.object(query, '_judge_section', broken):
            quotas = self.run_query('quotas')['result']
            overview = self.run_query('overview', '--period', 'today')['result']
        self.assertEqual((quotas['codex']['used_percent']['value'], quotas['codex']['used_percent']['reason']),
                         (None, 'quota_query_failed'))
        self.assertEqual(quotas['cc']['used_percent']['value'], 55)
        self.assertEqual(overview['quota_used_percent'], {'cc': 55, 'codex': None, 'grok': None})
        with mock.patch.object(query, '_agy_quota_now', side_effect=OverflowError):
            quotas = self.run_query('quotas')['result']
        self.assertEqual(quotas['agy']['quota']['reason'], 'quota_query_failed')
        self.assertEqual(quotas['cc']['used_percent']['value'], 55)

    def test_agy_quota_keeps_a_disabled_bucket_while_its_weekly_window_is_current(self):
        later = self.now + timedelta(days=6)
        disabled = {'group': 'Claude and GPT models', 'window': '5h', 'disabled': True}
        self.with_agy(self.now - timedelta(minutes=10),
                      self.agy_rows(('Claude and GPT models', 'weekly', later)) + [disabled])
        quota = self.run_query('quotas')['result']['agy']['quota']
        self.assertEqual(quota['status'], 'available')
        self.assertIn(disabled, quota['value'])
        # A disabled bucket alone is no current reading, and no reset passed.
        self.with_agy(self.now - timedelta(minutes=10), [disabled])
        quota = self.run_query('quotas')['result']['agy']['quota']
        self.assertEqual((quota['status'], quota['reason']), ('unknown', 'invalid_quota_window'))

    def test_agy_quota_says_reset_only_when_a_reset_passed(self):
        for name, at, reason in (('beyond 8 days', self.now + timedelta(days=9), 'invalid_quota_window'),
                                 ('already passed', self.now - timedelta(minutes=1), 'quota_window_elapsed')):
            with self.subTest(name):
                self.with_agy(self.now - timedelta(minutes=10), self.agy_rows(('Gemini Models', 'weekly', at)))
                quota = self.run_query('quotas')['result']['agy']['quota']
                self.assertEqual((quota['status'], quota['state'], quota['reason']), ('unknown', 'unknown', reason))

    def test_agy_quota_reading_past_its_hour_is_unknown(self):
        self.with_agy(self.now - timedelta(minutes=61), self.agy_rows(
            ('Gemini Models', 'weekly', self.now + timedelta(days=6))))
        document = self.run_query('quotas')
        self.assertFalse(document['sources']['app_snapshot']['stale'])
        quota = document['result']['agy']['quota']
        self.assertEqual((quota['status'], quota['state'], quota['value'], quota['reason'], quota['observed_at']),
                         ('unknown', 'stale', None, 'quota_reading_stale', None))

    def test_agy_quota_expired_before_publication_stays_stale(self):
        """The publisher withholds an expired reading as quota_reading_stale: still 待更新, not 未知."""
        snapshot = app_snapshot(self.now - timedelta(minutes=5))
        snapshot['metrics'].append({**metric('relay.agy.quota', None, 'buckets'), 'status': 'unknown',
                                    'reason': 'quota_reading_stale', 'observed_at': None})
        self.app.write_text(json.dumps(snapshot))
        quota = self.run_query('quotas')['result']['agy']['quota']
        self.assertEqual((quota['status'], quota['state'], quota['value'], quota['reason']),
                         ('unknown', 'stale', None, 'quota_reading_stale'))
        # A failed read keeps its own reason and is unknown.
        snapshot['metrics'][-1]['reason'] = 'agy_command_failed'
        self.app.write_text(json.dumps(snapshot))
        quota = self.run_query('quotas')['result']['agy']['quota']
        self.assertEqual((quota['state'], quota['reason']), ('unknown', 'agy_command_failed'))

    def test_wi_with_cost_rows_reports_each_period(self):
        view = next(v for v in self.cost['views'] if v['period'] == 'month')
        target = next(g['key']['wi'] for g in view['groups'] if g['key']['wi'].startswith('wi_'))
        month = self.run_query('wi', '--work-item-id', target)['result']['cost_by_period']['month']
        self.assertTrue(month['rows'])
        self.assertEqual(month['total']['wi'], target)

    def test_metric_lookup_and_unknown_metric(self):
        self.assertEqual(self.run_query('metric', '--metric-id', 'relay.cc.used_percent')['result']['value'], 55)
        document = self.run_query('metric', '--metric-id', 'no.such.metric')
        self.assertEqual(document['status'], 'unavailable')
        self.assertIn('unknown_metric_id', document['errors'])

    def test_stale_and_missing_sources_are_reported_not_hidden(self):
        stale = self.run_query('board', now=self.now + timedelta(hours=1))
        self.assertTrue(stale['sources']['app_snapshot']['stale'])
        self.assertEqual(stale['status'], 'partial')
        self.assertIn('app_snapshot:stale', stale['errors'])
        stale_cost = self.run_query('cost', now=self.now + timedelta(hours=1))
        self.assertIn('cost_publication:snapshot_stale', stale_cost['errors'])
        self.assertEqual(stale_cost['sources']['cost_publication']['generated_at'], self.cost['generated_at'])
        self.assertTrue(stale_cost['sources']['cost_publication']['stale'])
        self.assertIsNone(stale_cost['result'])
        self.app.unlink()
        missing = self.run_query('quotas')
        self.assertIn('app_snapshot:snapshot_missing', missing['errors'])
        self.assertIsNone(missing['result']['cc'])
        self.assertIsNotNone(missing['result']['subscriptions'])

    def test_unsafe_or_unsupported_snapshots_are_rejected(self):
        self.app.chmod(0o644)
        self.assertEqual(query.read_snapshot(self.app), (None, 'snapshot_not_private'))
        self.app.chmod(0o600)
        self.app.write_text(json.dumps({'schema_version': 'pulse.monitoring.snapshot.v3'}))
        self.assertEqual(query.read_snapshot(self.app), (None, 'unsupported_snapshot_schema'))
        link = self.dir / 'link.json'
        link.symlink_to(self.app)
        self.assertEqual(query.read_snapshot(link), (None, 'symlink_snapshot'))

    def test_embedded_cost_from_app_fixture_is_reverified(self):
        target = self.dir / 'fixture.json'
        shutil.copyfile(APP_FIXTURE, target)
        target.chmod(0o600)
        out = io.StringIO()
        snapshot = json.loads(target.read_bytes())
        now = datetime.fromisoformat(snapshot['cost_dashboard']['generated_at']) + timedelta(minutes=1)
        with contextlib.redirect_stdout(out):
            query_cli.main(['cost', '--group', 'agent', '--snapshot', str(target)], now=now, home=self.dir)
        document = json.loads(out.getvalue())
        self.assertEqual(document['sources']['cost_publication']['kind'], 'snapshot_embedded')
        self.assertEqual(document['result']['dimension'], 'agent')
        self.assertTrue(document['result']['groups'])
        snapshot['cost_dashboard']['views'][0]['summary']['cost']['partial_machine_cash_usd'] = '999'
        self.assertEqual(query.embedded_cost(snapshot), (None, 'invalid_cost_snapshot'))

    def test_the_refresh_jobs_newer_snapshot_serves_queries_overnight(self):
        # The App is quiet overnight; the refresh job's copy keeps queries fresh.
        app = query_cli.default_app_snapshot(self.dir)
        agent = query_cli.default_agent_snapshot(self.dir)
        for path in (app, agent):
            path.parent.mkdir(parents=True, exist_ok=True)
        def write(path, age):
            path.write_text(json.dumps(app_snapshot(self.now - age)));path.chmod(0o600)
        write(app, timedelta(hours=3))
        self.assertEqual(query_cli.current_snapshot(self.dir), (app, 'app_cache'))
        write(agent, timedelta(minutes=10))
        self.assertEqual(query_cli.current_snapshot(self.dir), (agent, 'refresh_cache'))
        write(app, timedelta(minutes=1))
        self.assertEqual(query_cli.current_snapshot(self.dir), (app, 'app_cache'))
        agent.chmod(0o644)  # An unverifiable copy is never preferred.
        write(app, timedelta(hours=3));agent.chmod(0o644)
        self.assertEqual(query_cli.current_snapshot(self.dir), (app, 'app_cache'))

    def test_arguments_are_validated(self):
        for argv in (['wi', '--work-item-id', 'wi_bad'], ['cost', '--period', 'year'], ['cost', '--group', 'x'],
                     ['cost', '--agent', '../x'], ['nope'], ['cost', '--snapshot', 'relative.json']):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                query_cli.main(argv, now=self.now, home=self.dir)
        document = self.run_query('wi')
        self.assertEqual(document['errors'][0], 'work_item_id_required')

    def test_queries_do_not_write_sources(self):
        before = {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.dir.iterdir()}
        for name in ('overview', 'cost', 'quotas', 'health', 'board', 'automation', 'snapshot'):
            self.run_query(name)
        self.assertEqual(before, {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.dir.iterdir()})

    def test_script_runs_isolated(self):
        result = subprocess.run([sys.executable, '-I', '-B', str(SCRIPT), 'board', '--snapshot', str(self.app),
                                 '--format', 'table'], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('app_snapshot', result.stdout)


if __name__ == '__main__':
    unittest.main()


def _group(key, cost=None, tokens=None, refs=()):
    return {'key': key, 'cost': cost or {}, 'usage': {'event_count': 1 if cost else 0,
                                                       'known_total_tokens': tokens},
            'outcomes': {'status': 'known', 'known_count': len(refs), 'refs': list(refs)} if refs else {}}


GENERATED = '2026-10-07T02:00:00+00:00'  # 10:00 in Asia/Shanghai.


def month_view(groups, only=(), outcomes=None, summary=None):
    return {'period': 'month', 'dimension': 'activity', 'summary': summary or {},
            'query': {'from_date': '2026-10-01', 'to_date': '2026-10-08', 'timezone': 'Asia/Shanghai'},
            'groups': list(groups), 'outcome_only_groups': list(only), 'outcomes': outcomes}


def stub(*views):
    class Src:
        def cost(self):
            return {'generated_at': GENERATED, 'views': list(views), 'work_items': []}
    return Src


def cost_args(**filters):
    return type('A', (), {'period': 'month', 'group': None, 'agent': None, 'work_item_id': None,
                          'runtime': None, **filters})()


class CompletenessParityTests(unittest.TestCase):
    """The query and the App judge one publication's completeness alike (CostDashboardTests reads the same table)."""

    def test_totals_rows_groups_filters_and_families_match_the_app(self):
        table = json.loads((ROOT / 'exporter/tests/fixtures/cost-completeness-cases.json').read_text())
        for case in table['cases']:
            with self.subTest(case['name']):
                view = {**case['view'], 'query': {**case['view']['query'], 'from_date': '2026-10-01',
                                                  'to_date': '2026-10-08'}}
                publication = {'generated_at': GENERATED, 'views': [view], 'work_items': case['work_items']}
                if case['collection_backlog'] is not None:
                    publication['collection_backlog'] = case['collection_backlog']
                published = json.dumps(publication, sort_keys=True)

                class Src:
                    def cost(self):
                        return publication

                    def app(self):
                        return None

                    def facts(self):
                        return None

                    def compactions(self):
                        return None
                priced = view['summary']['cost']['priced_machine_cash_usd']
                result = query.q_cost(Src(), cost_args())
                self.assertEqual(result['summary']['amount_usd'], priced)
                self.assertIs(result['summary']['amount_complete'], case['summary_complete'])
                self.assertEqual([r['amount_complete'] for r in result['rows']], case['rows_complete'])
                # Amounts and every reason, the attribution one included, are kept beside the verdict.
                self.assertEqual([r['amount_usd'] for r in result['rows']],
                                 [query.amount(g['cost'])[0] for g in view['groups']])
                self.assertEqual([r['cost_reasons'] for r in result['rows']], [g['cost']['reasons'] for g in view['groups']])
                grouped = query.q_cost(Src(), cost_args(group='agent'))
                self.assertIs(grouped['groups'][0]['amount_complete'], case['agent_complete'])
                filtered = query.q_cost(Src(), cost_args(agent='amanda'))
                self.assertEqual(filtered['summary']['amount_usd'], priced)
                self.assertIs(filtered['summary']['amount_complete'], case['filtered_complete'])
                self.assertIs(filtered['platform']['summary']['amount_complete'], case['summary_complete'])
                family = case['family']
                if family is not None:
                    # The parent WI's total with its children and its PR cost follow the same verdict.
                    for answer in (result, filtered):
                        [total] = answer['work_item_families']
                        self.assertEqual((total['cost_usd'], total['cost_complete']), ('10', family['complete']))
                        [prs] = answer['pull_requests']['work_items']
                        self.assertEqual((prs['cost_usd'], prs['cost_complete']),
                                         ('10', family['pull_request_cost_complete']))
                    month = query.q_wi(Src(), type('A', (), {'work_item_id': family['wi']})())['cost_by_period']['month']
                    self.assertEqual(month['family_total']['cost_usd'], '10')
                    self.assertIs(month['family_total']['cost_complete'], family['complete'])
                    self.assertIs(month['total']['amount_complete'], case['rows_complete'][0])
                    [prs] = month['pull_requests']['work_items']
                    self.assertIs(prs['cost_complete'], family['pull_request_cost_complete'])
                # The publication itself is left as published.
                self.assertEqual(json.dumps(publication, sort_keys=True), published)


class AggregateTests(unittest.TestCase):
    """Unknown values stay null in group totals; outcome-only rows join their group."""

    def rows(self, *groups):
        return [query._row(g, {}) for g in groups]

    def test_unpriced_group_has_no_amount_or_tokens(self):
        rows = self.rows(_group({'agent': 'a'}, {'priced_event_count': 0, 'priced_machine_cash_usd': None}))
        [g] = query.aggregate(rows, 'agent')
        self.assertIsNone(g['amount_usd'])
        self.assertIsNone(g['known_total_tokens'])
        self.assertFalse(g['amount_complete'])

    def test_partial_group_sums_only_known_values(self):
        rows = self.rows(_group({'agent': 'a'}, {'machine_cash_usd': '1.5'}, tokens=10),
                         _group({'agent': 'a'}, {'priced_event_count': 0, 'priced_machine_cash_usd': None}))
        [g] = query.aggregate(rows, 'agent')
        self.assertEqual(g['amount_usd'], '1.5')
        self.assertEqual(g['known_total_tokens'], 10)
        self.assertFalse(g['amount_complete'])

    def test_known_zero_stays_zero(self):
        rows = self.rows(_group({'agent': 'a'}, {'machine_cash_usd': '0'}, tokens=0))
        [g] = query.aggregate(rows, 'agent')
        self.assertEqual(Decimal(g['amount_usd']), 0)
        self.assertEqual(g['known_total_tokens'], 0)
        self.assertTrue(g['amount_complete'])

    def test_grouped_cost_keeps_outcome_only_rows(self):
        view = month_view([_group({'agent': 'a', 'wi': 'wi_1'}, {'machine_cash_usd': '2'}, tokens=5)],
                          [_group({'agent': 'b', 'wi': 'wi_2'}, refs=['pr#1'])])
        Src = stub(view)

        args = type('A', (), {'period': 'month', 'group': 'wi', 'agent': None, 'work_item_id': None,
                              'runtime': None})()
        groups = {g['wi']: g for g in query.q_cost(Src(), args)['groups']}
        self.assertEqual(set(groups), {'wi_1', 'wi_2'})
        self.assertEqual(groups['wi_2']['outcome_refs'], ['pr#1'])
        self.assertEqual(groups['wi_2']['outcome_only_rows'], 1)
        self.assertIsNone(groups['wi_2']['amount_usd'])
        self.assertIsNone(groups['wi_2']['amount_complete'])
        self.assertEqual(groups['wi_1']['amount_usd'], '2')


class ScopeAndDayTests(unittest.TestCase):
    """Filtered answers carry filtered totals; a past cost day never answers for today."""

    def test_filters_scope_summary_and_outcomes_and_name_platform_totals(self):
        outcomes = {'status': 'available', 'metric_scope': 'wi_outcomes_in_period',
                    'items': [{'outcome_ref': 'o_a', 'wi': 'wi_1'}, {'outcome_ref': 'o_b', 'wi': 'wi_2'}]}
        view = month_view([_group({'agent': 'a', 'wi': 'wi_1'}, {'machine_cash_usd': '10'}, refs=['o_a']),
                           _group({'agent': 'b', 'wi': 'wi_2'}, {'machine_cash_usd': '20'}, refs=['o_b'])],
                          outcomes=outcomes, summary={'cost': {'machine_cash_usd': '30'}})
        for group in (None, 'agent'):
            result = query.q_cost(stub(view)(), cost_args(agent='a', group=group))
            self.assertEqual(result['scope'], 'filtered')
            self.assertEqual(result['summary']['amount_usd'], '10')
            self.assertEqual(result['summary']['event_count'], 1)
            self.assertEqual([o['outcome_ref'] for o in result['outcomes']['items']], ['o_a'])
            self.assertEqual(result['platform']['scope'], 'global')
            self.assertEqual(result['platform']['summary']['amount_usd'], '30')
            self.assertNotIn('stages', result)
        unfiltered = query.q_cost(stub(view)(), cost_args())
        self.assertEqual((unfiltered['scope'], unfiltered['summary']['amount_usd']), ('global', '30'))

    def test_a_view_not_covering_its_own_day_is_not_used(self):
        stale = month_view([])
        stale['query'] = {**stale['query'], 'from_date': '2026-09-01', 'to_date': '2026-10-07'}
        self.assertEqual(query.q_cost(stub(stale)(), cost_args()), {'period': 'month', 'status': 'view_unavailable'})
        self.assertEqual(query.period_bounds(query.cost_day(GENERATED), 'week'), ('2026-10-05', '2026-10-08'))

    def test_yesterdays_publication_is_unavailable_after_midnight(self):
        published = {'status': 'available', 'generated_at': '2026-10-06T15:59:00+00:00',
                     'expires_at': '2026-10-06T16:29:00+00:00', 'views': []}
        after_midnight = datetime.fromisoformat('2026-10-06T16:01:00+00:00')  # 00:01 in Shanghai.
        from unittest import mock
        with mock.patch.object(query, 'load_cost_dashboard', return_value=published):
            src = query.Sources(app_snapshot=Path('/nonexistent'), cost_publication=Path('/x'),
                                now=after_midnight)
            self.assertIsNone(src.cost())
            self.assertEqual(src.used['cost_publication']['reason'], 'cost_day_rolled_over')
            same_day = query.Sources(app_snapshot=Path('/nonexistent'), cost_publication=Path('/x'),
                                     now=datetime.fromisoformat('2026-10-06T15:59:30+00:00'))
            self.assertIs(same_day.cost(), published)


class CollectionBacklogTests(unittest.TestCase):
    """A publication whose pushed observations were not all judged says so to every reader."""
    MARKER = {'status': 'partial', 'reason': 'observation_backlog',
              'peers': [{'id': 'ownermac', 'deferred_bundles': 527}]}

    def test_the_marker_is_validated_and_reaches_the_query_source(self):
        from unittest import mock
        from pulse_compute_cost.stats_dashboard import DEFAULT_FACTS, build_dashboard
        from pulse_stats.cost_dashboard import _validate
        now = datetime.fromisoformat('2026-10-06T08:00:00+00:00')
        document = build_dashboard(None, subscriptions=json.loads(DEFAULT_FACTS.read_text()),
                                   source_revision='c' * 40, now=now, collection_backlog=self.MARKER)
        _validate(document)
        for bad in ({**self.MARKER, 'peers': []}, {**self.MARKER, 'reason': 'other'},
                    {**self.MARKER, 'peers': [{'id': 'ownermac', 'deferred_bundles': 0}]},
                    {**self.MARKER, 'peers': [{'id': '/x', 'deferred_bundles': 1}]}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                _validate(build_dashboard(None, subscriptions=json.loads(DEFAULT_FACTS.read_text()),
                                          source_revision='c' * 40, now=now, collection_backlog=bad))
        published = {'status': 'available', 'generated_at': now.isoformat(),
                     'expires_at': (now + timedelta(minutes=30)).isoformat(), 'views': [],
                     'collection_backlog': self.MARKER}
        with mock.patch.object(query, 'load_cost_dashboard', return_value=published):
            src = query.Sources(app_snapshot=Path('/nonexistent'), cost_publication=Path('/x'), now=now)
            self.assertIs(src.cost(), published)
            self.assertEqual(src.used['cost_publication']['collection_backlog'], self.MARKER)


class WorkItemPageValidationTests(unittest.TestCase):
    """Published WI display may name its own kernel page; nothing else passes."""

    def test_project_page_is_optional_and_bound_to_its_wi(self):
        from pulse_stats.cost_dashboard import _validate_work_items
        wi = 'wi_20261028_253'
        base = {'id': wi, 'title': 't', 'summary': None, 'status': 'active'}
        _validate_work_items([base])
        _validate_work_items([{**base, 'project_page': None}])
        _validate_work_items([{**base, 'project_page': '/v/' + wi + '.html'}])
        for bad in ('v/' + wi + '.html', '/v/../' + wi + '.html', '/v/wi_20990101_001.html', 3):
            with self.assertRaises(ValueError):
                _validate_work_items([{**base, 'project_page': bad}])
        with self.assertRaises(ValueError):
            _validate_work_items([{**base, 'url': '/v/x'}])


class PullRequestOutputQueryTests(unittest.TestCase):
    """The Stats “产出” is kernel-merged PRs; queries return them, unknown never as 0."""

    OUTPUTS = {'status': 'partial', 'count': None, 'known_count': 3,
               'work_items': [{'wi': 'wi_1', 'count': 2}, {'wi': 'wi_2', 'count': 1}],
               'unreadable_work_items': ['wi_9']}

    def test_wi_scope(self):
        self.assertEqual(query.scoped_pull_requests(self.OUTPUTS, {'wi_1'})['count'], 2)
        self.assertEqual(query.scoped_pull_requests(self.OUTPUTS, {'wi_3'})['count'], 0)
        self.assertIsNone(query.scoped_pull_requests(self.OUTPUTS, {'wi_1', 'wi_9'})['count'])
        self.assertIsNone(query.scoped_pull_requests(None, {'wi_1'}))

    def test_agent_filter_counts_only_the_wis_of_its_rows(self):
        # Review repro: agent a (USD10, one PR) vs agent b (USD20, two PRs).
        outputs = {'status': 'complete', 'count': 3, 'known_count': 3, 'unreadable_work_items': [],
                   'work_items': [{'wi': 'wi_a', 'count': 1}, {'wi': 'wi_b', 'count': 2}]}
        view = month_view([_group({'agent': 'a', 'wi': 'wi_a'}, {'machine_cash_usd': '10'}),
                           _group({'agent': 'b', 'wi': 'wi_b'}, {'machine_cash_usd': '20'})])
        view['pull_request_outputs'] = outputs
        result = query.q_cost(stub(view)(), cost_args(agent='a'))
        self.assertEqual(result['summary']['amount_usd'], '10')
        self.assertEqual(result['pull_requests']['count'], 1)
        self.assertEqual([w['wi'] for w in result['pull_requests']['work_items']], ['wi_a'])
        self.assertEqual(result['platform']['pull_requests']['count'], 3)
        self.assertEqual(query.q_cost(stub(view)(), cost_args())['pull_requests']['count'], 3)

    def test_wi_combined_with_unmatched_filter_counts_nothing(self):
        # Review repro: WI filter plus an agent or runtime with no matching rows.
        outputs = {'status': 'complete', 'count': 2, 'known_count': 2, 'unreadable_work_items': [],
                   'work_items': [{'wi': 'wi_253', 'count': 2}]}
        view = month_view([_group({'agent': 'pulse', 'runtime': 'cc', 'wi': 'wi_253'},
                                  {'machine_cash_usd': '7'})])
        view['pull_request_outputs'] = outputs
        for extra in ({'agent': 'aki'}, {'runtime': 'codex'}):
            result = query.q_cost(stub(view)(), cost_args(work_item_id='wi_253', **extra))
            self.assertEqual(result['pull_requests']['count'], 0)
            self.assertEqual(result['pull_requests']['work_items'], [])
        matched = query.q_cost(stub(view)(), cost_args(work_item_id='wi_253', agent='pulse'))
        self.assertEqual(matched['pull_requests']['count'], 2)
        alone = query.q_cost(stub(view)(), cost_args(work_item_id='wi_253'))
        self.assertEqual(alone['pull_requests']['count'], 2)

    def test_overview_count_is_exact_bounded_or_unknown(self):
        self.assertEqual(query._merged_pr_count({'pull_request_outputs': self.OUTPUTS}),
                         {'status': 'partial', 'count': None, 'known_count': 3})
        self.assertEqual(query._merged_pr_count({}), {'status': 'unavailable', 'count': None})


class PullRequestOnlyRowTests(unittest.TestCase):
    """Review repro: a WI with one merged PR and no usage or Outcome this period."""

    def view(self):
        outputs = {'status': 'complete', 'count': 1, 'known_count': 1, 'unreadable_work_items': [],
                   'work_items': [{'wi': 'wi_pr', 'count': 1}]}
        view = month_view([_group({'agent': 'b', 'wi': 'wi_b'}, {'machine_cash_usd': '5'})])
        view['pull_request_outputs'] = outputs
        view['pull_request_only_groups'] = [{'key': {'agent': 'aki', 'wi': 'wi_pr'}, 'cost': {},
                                             'usage': {'event_count': 0, 'known_total_tokens': None}}]
        return view

    def test_agent_filter_keeps_the_pr_only_wi(self):
        result = query.q_cost(stub(self.view())(), cost_args(agent='aki'))
        self.assertEqual(result['pull_requests']['count'], 1)
        self.assertEqual([r['key']['wi'] for r in result['pull_request_only_rows']], ['wi_pr'])
        self.assertIsNone(result['summary']['amount_usd'])
        grouped = query.q_cost(stub(self.view())(), cost_args(agent='aki', group='wi'))
        [g] = grouped['groups']
        self.assertEqual((g['wi'], g['pull_request_only_rows'], g['amount_usd']), ('wi_pr', 1, None))

    def test_wi_query_counts_its_prs(self):
        class Src(stub(self.view())):
            def app(self):
                return None

            def facts(self):
                return None

            def compactions(self):
                return None
        args = type('A', (), {'work_item_id': 'wi_pr'})()
        month = query.q_wi(Src(), args)['cost_by_period']['month']
        self.assertEqual(month['pull_requests']['count'], 1)
        self.assertEqual(month['total']['pull_request_only_rows'], 1)
