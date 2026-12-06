"""「产线 · PR审核与合并」：内核登记的在途 PR、当前环节、停留与来源边界。"""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'Stats/exporter'))
from pulse_stats import pipeline as p, wi_facts

OBSERVED = datetime(2026, 11, 24, 6, 30, tzinfo=timezone.utc)  # 14:30 北京
NOW = OBSERVED + timedelta(minutes=10)
REPO = 'bigbird-online/PULSE'


def at(minutes):
    """Minutes before the original observation."""
    return (OBSERVED - timedelta(minutes=minutes)).isoformat()


def step(name, minutes, **extra):
    return {'at': at(minutes), 'step': name, **extra}


def pr(number, status, timeline, round_=1, repository=REPO, review=None, dispatch=None, merge=None,
       checks=None, review_block=None, review_requested=True, author='pulse'):
    return {'repository': repository, 'number': number, 'status': status, 'round': round_,
            'reviewed_rounds': round_ - 1 + (review is not None), 'head_sha': f'{number:040x}',
            'author': author, 'review_block': review_block, 'review_requested': review_requested,
            'review': review, 'dispatch': dispatch, 'confirmation': None, 'merge': merge, 'checks': checks,
            'timeline': timeline, 'timeline_omitted': 0}


def item(wi, prs, status='active', merged=(), owner='pulse'):
    return {'id': wi, 'title': wi + ' 标题\n第二行', 'owner': owner, 'holder': None, 'status': status,
            'created_at': at(9000), 'updated_at': at(5), 'closed_at': None, 'main_only': False,
            'merged_pull_requests': list(merged), 'pull_request_pipeline': list(prs)}


def facts(items, generated=OBSERVED, unavailable=()):
    return {'schema': wi_facts.SCHEMA, 'read_only': True, 'source': 'journal',
            'generated_at': generated.isoformat(), 'items': items, 'unavailable_items': list(unavailable),
            'coverage': 'partial' if unavailable else 'complete', 'collaborations': []}


PASSED = {'score': 91, 'passed': True, 'round': 1, 'at': at(40), 'reused': False}
RECEIVED = {'status': 'attempt_started', 'attempts': 1, 'received': True, 'blocked': False}


def lines(document, now=NOW, reason=None):
    result = p.rows(document, reason, now)
    return result[0], [r for r in result if r['kind'] == 'pr'], [r for r in result if r['kind'] == 'merged']


class StageTests(unittest.TestCase):
    def phase(self, row):
        return p.stage(row)

    def test_review_needs_a_receipt_of_the_current_dispatch(self):
        queued = pr(1, 'awaiting_review', [step('registered', 30)])
        self.assertEqual(self.phase(queued), 'awaiting_dispatch')
        sent = pr(1, 'awaiting_review', [], dispatch={**RECEIVED, 'received': False})
        self.assertEqual(self.phase(sent), 'awaiting_dispatch')
        self.assertEqual(self.phase(pr(1, 'awaiting_review', [], dispatch=RECEIVED)), 'reviewing')
        blocked = {'status': 'observed_absence', 'attempts': 8, 'received': False, 'blocked': True}
        self.assertEqual(self.phase(pr(1, 'awaiting_review', [], dispatch=blocked)), 'dispatch_blocked')

    def test_each_merge_effect_state_is_its_own_phase(self):
        def merge(status, reason=None, blocked=None):
            return pr(1, 'merge_pending', [], review=PASSED,
                      merge={'status': status, 'reason': reason, 'attempts': 1, 'blocked': blocked})
        self.assertEqual(self.phase(merge('requested')), 'merge_queued')
        self.assertEqual(self.phase(merge('attempt_started')), 'merge_readback')
        self.assertEqual(self.phase(merge('unknown')), 'merge_readback')
        self.assertEqual(self.phase(merge('observed_absence', 'checks_pending')), 'awaiting_checks')
        self.assertEqual(self.phase(merge('observed_absence', 'merge_refused')), 'merge_retrying')
        self.assertEqual(self.phase(merge('observed_absence', 'checks_pending', 'merge_retry_exhausted')),
                         'merge_blocked')
        for status, phase in (('checks_failed', 'checks_failed'), ('merge_failed', 'merge_failed'),
                              ('cancelled', 'merge_cancelled'), ('changes_requested', 'changes_requested'),
                              ('human_confirmation_required', 'human_confirmation'), ('later', 'unrecognized')):
            self.assertEqual(self.phase(pr(1, status, [])), phase)


class PipelineRowsTests(unittest.TestCase):
    def test_review_pass_and_failed_checks_stay_separate_facts(self):
        failed = pr(2, 'checks_failed', [step('registered', 90), step('reviewed', 70, passed=True, score=91),
                                         step('merge_requested', 70), step('merge_started', 69),
                                         step('merge_observed', 60, outcome='failure', reason='checks_failed')],
                    review=PASSED, merge={'status': 'observed_failure', 'reason': 'checks_failed', 'attempts': 1,
                                          'blocked': 'checks_failed'},
                    checks={'state': 'failed', 'total': 5, 'passed': 4, 'failed': 1, 'pending': 0,
                            'failed_names': ['Harness CI / contracts: failure'], 'pending_names': [],
                            'overridden': False})
        summary, [row], _ = lines(facts([item('wi_20261101_001', [failed])]))
        self.assertEqual((row['phase'], row['bucket'], row['blocker']), ('检查失败', 'blocked', '1项检查失败'))
        self.assertEqual(row['review'], '第1轮审核 · 通过 · 91分')
        self.assertEqual(row['checks'], '失败 1 · 通过 4')
        self.assertIn('Harness CI / contracts', row['checks_note'])
        self.assertEqual(row['dwell_seconds'], 3600)  # From the failing observation, not registration.
        self.assertEqual((summary['status'], summary['active_count'], summary['count_exact']), ('complete', 1, True))

    def test_waiting_checks_counts_from_the_first_pending_observation(self):
        waiting = pr(3, 'merge_pending', [
            step('registered', 50), step('merge_requested', 30), step('merge_started', 29),
            step('merge_observed', 25, outcome='absence', reason='checks_pending'),
            step('merge_started', 15), step('merge_observed', 14, outcome='absence', reason='checks_pending')],
            review=PASSED, merge={'status': 'observed_absence', 'reason': 'checks_pending', 'attempts': 2,
                                  'blocked': None},
            checks={'state': 'pending', 'total': 3, 'passed': 1, 'failed': 0, 'pending': 2,
                    'failed_names': [], 'pending_names': ['a', 'b'], 'overridden': False})
        _, [row], _ = lines(facts([item('wi_20261101_001', [waiting])]))
        self.assertEqual((row['phase'], row['bucket'], row['blocker']), ('等待检查', 'working', '2项检查未完成'))
        self.assertEqual(row['review'], '第1轮审核 · 通过 · 91分')  # Review and checks are both shown.
        self.assertEqual(row['dwell_seconds'], 25 * 60)

    def test_missing_entry_time_is_unknown_not_registration_or_wi_age(self):
        # The receipt event is missing from the exported timeline: no entry, no guess.
        reviewing = pr(4, 'awaiting_review', [step('registered', 120)], dispatch=RECEIVED)
        _, [row], _ = lines(facts([item('wi_20261101_001', [reviewing])]))
        self.assertEqual(row['phase'], '审核中')
        self.assertIsNone(row['entered_at'])
        self.assertIsNone(row['dwell_seconds'])
        self.assertIn('停留未知', row['basis'])

    def test_dwell_is_measured_to_the_original_observation_not_the_export_time(self):
        queued = pr(5, 'awaiting_review', [step('registered', 20)])
        later = OBSERVED + timedelta(hours=3)
        _, [row], _ = lines(facts([item('wi_20261101_001', [queued])]), now=later)
        self.assertEqual(row['dwell_seconds'], 20 * 60)

    def test_one_repository_and_number_counts_once_at_its_current_registration(self):
        old = pr(6, 'changes_requested', [step('registered', 300), step('reviewed', 200, passed=False, score=60)],
                 review={**PASSED, 'passed': False, 'score': 60})
        new = pr(6, 'awaiting_review', [step('registered', 10)], round_=2, repository=REPO.lower())
        summary, rows, _ = lines(facts([item('wi_20261101_001', [old]), item('wi_20261101_002', [new])]))
        self.assertEqual([(r['id'], r['work_item_id'], r['round']) for r in rows],
                         [('bigbird-online/pulse#6', 'wi_20261101_002', 2)])
        self.assertEqual(rows[0]['superseded_rounds'], 1)
        self.assertEqual(summary['active_count'], 1)
        self.assertEqual(summary['history_count'], 2)  # The earlier round and the duplicate registration.

    def test_merged_withdrawn_and_closed_work_leave_the_line(self):
        gone = [pr(7, 'merged', []), pr(8, 'withdrawn', [])]
        done = pr(9, 'changes_requested', [step('registered', 30)])
        reading = pr(10, 'merge_pending', [step('merge_started', 5)], review=PASSED,
                     merge={'status': 'attempt_started', 'reason': None, 'attempts': 1, 'blocked': None})
        summary, rows, _ = lines(facts([item('wi_20261101_001', gone),
                                        item('wi_20261101_002', [done, reading], status='completed'),
                                        item('wi_20261101_003', [pr(11, 'awaiting_review', [])],
                                             status='terminated')]))
        # A completed WI's merge still reads back; its unmerged review round does not move.
        self.assertEqual([r['number'] for r in rows], [10])
        self.assertEqual(rows[0]['phase'], '合并待读回')
        self.assertEqual(summary['active_count'], 1)

    def test_merge_not_read_back_is_never_shown_as_merged(self):
        sent = pr(12, 'merge_pending', [step('merge_requested', 8), step('merge_started', 7)], review=PASSED,
                  merge={'status': 'unknown', 'reason': None, 'attempts': 1, 'blocked': None})
        merged = {'repository': REPO, 'number': 13, 'head_sha': 'c' * 40, 'merge_commit': 'f' * 40,
                  'merged_at': at(60), 'observed_at': at(59), 'score': 92, 'reviewed_rounds': 1,
                  'decision': 'review'}
        old_merge = {**merged, 'number': 14, 'observed_at': at(60 * 30)}
        summary, rows, recent = lines(facts([item('wi_20261101_001', [sent], merged=[merged, old_merge])]))
        self.assertEqual((rows[0]['phase'], rows[0]['blocker']), ('合并待读回', '合并尝试已开始，发送状态待核对'))
        self.assertEqual([r['number'] for r in recent], [13])  # Only read-back merges within 24 hours.
        self.assertEqual(summary['merged_count'], 1)
        self.assertEqual(summary['active_count'], 1)  # Recent merges are not in flight.

    def test_rows_name_the_parent_of_a_child_work_item(self):
        open_ = pr(17, 'awaiting_review', [step('registered', 30)])
        merged = {'repository': REPO, 'number': 18, 'head_sha': 'c' * 40, 'merge_commit': 'f' * 40,
                  'merged_at': at(60), 'observed_at': at(59), 'score': 92, 'reviewed_rounds': 1,
                  'decision': 'review'}
        child = {**item('wi_20261101_002', [open_], merged=[merged]), 'parent': 'wi_20261101_001'}
        _, rows, recent = lines(facts([item('wi_20261101_001', []), child]))
        self.assertEqual([r['work_item_parent'] for r in rows + recent], ['wi_20261101_001'] * 2)
        _, rows, _ = lines(facts([item('wi_20261101_003', [pr(19, 'awaiting_review', [])])]))
        self.assertIsNone(rows[0]['work_item_parent'])

    def test_a_started_merge_attempt_is_never_called_sent(self):
        # Kernel replay interrupted at before_merge: attempt_started, no merge PUT sent yet.
        started = pr(15, 'merge_pending', [step('registered', 20), step('merge_requested', 8),
                                           step('merge_started', 7)], review=PASSED,
                     merge={'status': 'attempt_started', 'reason': None, 'attempts': 1, 'blocked': None})
        _, [row], _ = lines(facts([item('wi_20261101_001', [started])]))
        self.assertEqual(row['blocker'], '合并尝试已开始，发送状态待核对')
        self.assertNotIn('已发送', row['blocker'] + row['timeline'] + row['basis'])
        self.assertIn('合并尝试开始', row['timeline'])

    def test_a_merged_pull_request_leaves_flight_on_every_work_item(self):
        stuck = pr(16, 'awaiting_review', [step('registered', 300)])
        landed = {'repository': REPO.lower(), 'number': 16, 'head_sha': 'c' * 40, 'merge_commit': 'f' * 40,
                  'merged_at': at(60), 'observed_at': at(59), 'score': 92, 'reviewed_rounds': 1,
                  'decision': 'review'}
        summary, rows, recent = lines(facts([item('wi_20261101_001', [stuck]),
                                             item('wi_20261101_002', [], merged=[landed])]))
        self.assertEqual(rows, [])
        self.assertEqual([r['number'] for r in recent], [16])
        self.assertEqual((summary['active_count'], summary['history_count']), (0, 1))
        # A merge read back outside the 24-hour list still takes the PR out of flight.
        long_ago = {**landed, 'observed_at': at(60 * 30), 'merged_at': at(60 * 30)}
        summary, rows, recent = lines(facts([item('wi_20261101_001', [stuck]),
                                             item('wi_20261101_002', [], merged=[long_ago])]))
        self.assertEqual((rows, recent, summary['active_count']), ([], [], 0))

    def test_a_retry_after_exhausted_checks_reenters_waiting_at_the_retry(self):
        # checks_missing exhausts retries, retry_effect restores the budget: 合并受阻 → 等待检查 at once.
        timeline = [step('registered', 200), step('merge_requested', 150), step('merge_started', 149),
                    step('merge_observed', 148, outcome='absence', reason='checks_missing'),
                    step('merge_started', 120), step('merge_observed', 119, outcome='absence',
                                                     reason='checks_missing'),
                    step('merge_retry_requested', 40, budget_exhausted=True)]
        merge = {'status': 'observed_absence', 'reason': 'checks_missing', 'attempts': 2, 'blocked': None}
        _, [row], _ = lines(facts([item('wi_20261101_001', [pr(17, 'merge_pending', timeline, review=PASSED,
                                                                merge=merge)])]))
        self.assertEqual((row['phase'], row['dwell_seconds']), ('等待检查', 40 * 60))
        # Polling in the same phase keeps the known start.
        polled = timeline + [step('merge_started', 20),
                             step('merge_observed', 19, outcome='absence', reason='checks_missing')]
        _, [row], _ = lines(facts([item('wi_20261101_001', [pr(17, 'merge_pending', polled, review=PASSED,
                                                                merge={**merge, 'attempts': 3})])]))
        self.assertEqual((row['phase'], row['dwell_seconds']), ('等待检查', 40 * 60))
        # A retry whose next observation is another kind of absence enters that phase at the observation.
        refused = timeline + [step('merge_started', 10),
                              step('merge_observed', 9, outcome='absence', reason='merge_refused')]
        _, [row], _ = lines(facts([item('wi_20261101_001', [pr(17, 'merge_pending', refused, review=PASSED,
                                                                merge={**merge, 'reason': 'merge_refused'})])]))
        self.assertEqual((row['phase'], row['dwell_seconds']), ('合并重试中', 9 * 60))

    def test_an_early_retry_keeps_the_start_of_the_phase(self):
        # retry_effect only needs an observed absence: with budget left it lifts no block and moves no start.
        timeline = [step('registered', 200), step('merge_requested', 30), step('merge_started', 29),
                    step('merge_observed', 24, outcome='absence', reason='checks_pending'),
                    step('merge_retry_requested', 18, budget_exhausted=False)]
        merge = {'status': 'observed_absence', 'reason': 'checks_pending', 'attempts': 1, 'blocked': None}
        _, [row], _ = lines(facts([item('wi_20261101_001', [pr(18, 'merge_pending', timeline, review=PASSED,
                                                                merge=merge)])]))
        self.assertEqual((row['phase'], row['dwell_seconds']), ('等待检查', 24 * 60))
        refused = [*timeline[:3], step('merge_observed', 24, outcome='absence', reason='merge_refused'),
                   timeline[4]]
        _, [row], _ = lines(facts([item('wi_20261101_001', [pr(18, 'merge_pending', refused, review=PASSED,
                                                                merge={**merge, 'reason': 'merge_refused'})])]))
        self.assertEqual((row['phase'], row['dwell_seconds']), ('合并重试中', 24 * 60))

    def test_rejected_registrations_never_appear(self):
        # The core keeps no journal fact for a refused registration; GitHub-only PRs are not read.
        summary, rows, recent = lines(facts([item('wi_20261101_001', [])]))
        self.assertEqual((summary['status'], summary['active_count'], rows, recent), ('complete', 0, [], []))

    def test_blocked_first_then_working_then_queued(self):
        queued = pr(20, 'awaiting_review', [step('registered', 100)])
        working = pr(21, 'awaiting_review', [step('registered', 50), step('review_received', 40)],
                     dispatch=RECEIVED)
        human = pr(22, 'human_confirmation_required', [step('registered', 30),
                                                        step('reviewed', 20, passed=False, score=80)],
                   round_=3, review={**PASSED, 'passed': False, 'score': 80, 'round': 3})
        summary, rows, _ = lines(facts([item('wi_20261101_001', [queued, working, human])]))
        self.assertEqual([r['phase'] for r in rows], ['需人类确认', '审核中', '待派审'])
        self.assertEqual(rows[0]['blocker'], '已满三轮审核')
        self.assertEqual((summary['blocked_count'], summary['working_count'], summary['queued_count']), (1, 1, 1))

    def test_a_stopped_work_item_holds_its_review_queue(self):
        queued = pr(23, 'awaiting_review', [step('registered', 10)])
        _, [row], _ = lines(facts([item('wi_20261101_001', [queued], status='stopped')]))
        self.assertEqual((row['phase'], row['bucket']), ('待派审', 'blocked'))
        self.assertIn('WI 已停', row['blocker'])


class SourceBoundaryTests(unittest.TestCase):
    def test_missing_invalid_old_partial_stale_and_empty_are_distinct(self):
        summary, rows, _ = lines(None, reason='invalid_wi_facts')
        self.assertEqual((summary['status'], summary['reason'], summary['active_count'], rows),
                         ('unavailable', 'invalid_wi_facts', None, []))
        legacy = facts([item('wi_20261101_001', [])])
        del legacy['items'][0]['pull_request_pipeline']
        legacy['items'][0]['merged_pull_requests'] = [{
            'repository': REPO, 'number': 29, 'head_sha': 'c' * 40, 'merge_commit': 'f' * 40,
            'merged_at': at(30), 'observed_at': at(29), 'score': 90, 'reviewed_rounds': 1, 'decision': 'review'}]
        summary, rows, recent = lines(legacy)
        self.assertEqual((summary['status'], summary['reason'], summary['active_count'], rows),
                         ('unavailable', 'core_export_without_pull_request_pipeline', None, []))
        self.assertEqual(([r['number'] for r in recent], summary['merged_count']), ([29], 1))
        queued = pr(30, 'awaiting_review', [step('registered', 10)])
        summary, rows, _ = lines(facts([item('wi_20261101_001', [queued])], unavailable=[{'wi': 'wi_x', 'code': 'x'}]))
        self.assertEqual((summary['status'], summary['count_exact'], summary['unreadable_work_items']),
                         ('partial', False, 1))
        self.assertEqual(len(rows), 1)
        old = OBSERVED - timedelta(minutes=100)
        summary, rows, _ = lines(facts([item('wi_20261101_001', [queued])], generated=old), now=OBSERVED)
        self.assertEqual((summary['status'], summary['stale_minutes'], summary['count_exact']), ('stale', 100, False))
        # Registered after that old observation: no negative or guessed dwell.
        self.assertIsNone(rows[0]['dwell_seconds'])
        summary, rows, _ = lines(facts([item('wi_20261101_001', [])]))
        self.assertEqual((summary['status'], summary['active_count'], summary['count_exact']), ('complete', 0, True))

    def test_stale_records_keep_their_original_observation(self):
        queued = pr(31, 'awaiting_review', [{'at': (OBSERVED - timedelta(minutes=130)).isoformat(),
                                             'step': 'registered'}])
        old = OBSERVED - timedelta(minutes=100)
        summary, [row], _ = lines(facts([item('wi_20261101_001', [queued])], generated=old), now=OBSERVED)
        self.assertEqual(summary['observed_at'], old.isoformat())
        self.assertEqual(row['dwell_seconds'], 30 * 60)  # Frozen at the old observation, not now.

    def test_malformed_pipeline_degrades_only_the_card(self):
        broken = facts([item('wi_20261101_001', [{'repository': REPO}])])
        [summary] = p.collect(None, broken, None, NOW)
        self.assertEqual((summary['status'], summary['reason']), ('unavailable', 'invalid_pull_request_pipeline'))

    def test_stale_facts_are_reread_as_old_records(self):
        old = OBSERVED - timedelta(minutes=100)
        document = facts([item('wi_20261101_001', [pr(32, 'awaiting_review', [step('registered', 120)])])],
                         generated=old)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'wi-facts-v1.json'
            path.write_text(json.dumps(document))
            os.chmod(path, 0o600)
            loaded, reason = wi_facts.load(path, OBSERVED)
            self.assertEqual((loaded, reason), (None, 'wi_facts_stale'))
            summary, row = p.collect(path, loaded, reason, OBSERVED)
        self.assertEqual((summary['status'], row['number']), ('stale', 32))

    def test_in_flight_rows_do_not_depend_on_the_cost_period(self):
        # The card takes no period: today, a new week or a new month give the same in-flight rows.
        document = facts([item('wi_20261101_001', [pr(33, 'awaiting_review', [step('registered', 5)])])])
        first = p.rows(document, None, OBSERVED + timedelta(minutes=1))
        for later in (timedelta(days=1), timedelta(days=7), timedelta(days=31)):
            self.assertEqual(p.rows(document, None, OBSERVED + later)[1:], first[1:])
        self.assertNotIn('period', json.dumps(first))


if __name__ == '__main__':
    unittest.main()
