"""合同第 5 节末：WI 产出从内核导出增量并入 wi_outcomes。"""
from __future__ import annotations

from datetime import date, timedelta
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'ComputeCost'))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pulse_meter import outcomes, publish  # noqa: E402
from test_meter_publish import NOW, WI, wi_facts  # noqa: E402
from test_meter_views import Fixture, session as _session  # noqa: E402


class OutcomeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.f = Fixture(self.root)
        self.facts = self.root / 'wi-facts.json'
        self.facts.write_text(json.dumps(wi_facts()))
        self.conn = publish.connect(self.f.path)
        self.addCleanup(self.conn.close)

    def test_three_kinds_from_export(self):
        found = sorted((r[0], r[1], r[2], r[4]) for r in outcomes.rows(wi_facts()))
        self.assertEqual(found, [(WI, 'pull_request_merged', 'org/PULSE#9', 'pulse'),
                                 (WI, 'wi_completed', 'rev:7', 'pulse'),
                                 ('wi_20261121_002', 'work_accepted', 'rev:3', 'emi')])

    def test_exploratory_completion_is_a_completed_wi(self):
        # An exploratory WI completes on the human's acceptance of its records, as a lightweight one does.
        facts = wi_facts()
        facts['items'][0]['completions'][0]['profile'] = 'exploratory'
        found = [(r[0], r[1]) for r in outcomes.rows(facts) if r[0] == WI and r[1] != 'pull_request_merged']
        self.assertEqual(found, [(WI, 'wi_completed')])

    def test_unreadable_entries_are_skipped_not_guessed(self):
        facts = wi_facts()
        facts['items'][0]['completions'][0]['acceptance'] = 'short'
        facts['items'][0]['merged_pull_requests'][0]['merged_at'] = 'yesterday'
        self.assertEqual([r[1] for r in outcomes.rows(facts)], ['work_accepted'])
        with self.assertRaises(ValueError):
            outcomes.rows({'schema': 'other'})

    def test_sync_is_incremental_and_idempotent(self):
        first = outcomes.sync(self.conn, self.facts, now=NOW)
        self.assertEqual((first['status'], first['changed']), ('read', 3))
        self.assertEqual(outcomes.sync(self.conn, self.facts, now=NOW), {'status': 'unchanged', 'changed': 0})
        self.facts.write_text(json.dumps(wi_facts(generated_at=(NOW + timedelta(minutes=2)).isoformat())))
        self.assertEqual(outcomes.sync(self.conn, self.facts, now=NOW)['changed'], 0)  # 只有导出时间变了
        facts = wi_facts()
        facts['items'][1]['completions'][0]['actor'] = 'amanda'
        self.facts.write_text(json.dumps(facts))
        self.assertEqual(outcomes.sync(self.conn, self.facts, now=NOW)['changed'], 1)

    def test_session_writes_are_kept_for_the_holder_layer(self):
        facts = wi_facts()
        key = outcomes.session_key('pulse-production', 'pulse', 'sess-1', 'surface_v1_local_macos')
        facts['items'][0]['session_writes'] = [{'actor': 'pulse', 'at': '2026-11-20T03:00:00+00:00', 'session': key}]
        facts['collaborations'] = [{'offered_by': {'actor': 'pulse', 'surface': 'surface_v1_local_macos'}}]
        self.facts.write_text(json.dumps(facts))
        outcomes.sync(self.conn, self.facts, now=NOW)
        self.f.usage('e1', sid='sess-1', turn_id='t1')
        self.assertEqual(outcomes.holder_claims(self.conn),
                         [(_session('cc', 'sess-1'), WI, '2026-11-20T03:00:00.000Z', None, None)])
        # 新版导出给同一次写入带上 request_id、submitted_via：补进已有行
        facts['items'][0]['session_writes'][0].update(request_id='channel.abc', submitted_via='relay_host')
        facts['generated_at'] = (NOW + timedelta(minutes=1)).isoformat()
        self.facts.write_text(json.dumps(facts))
        outcomes.sync(self.conn, self.facts, now=NOW)
        self.assertEqual(outcomes.holder_claims(self.conn),
                         [(_session('cc', 'sess-1'), WI, '2026-11-20T03:00:00.000Z', 'channel.abc', 'relay_host')])

    def test_an_old_session_writes_table_gains_request_id_on_open(self):
        """旧汇总库的 wi_session_writes 没有 request_id、submitted_via：打开时补列，旧行记 NULL。"""
        import sqlite3
        path = self.root / 'old.sqlite'
        db = sqlite3.connect(path)
        db.executescript(outcomes.DDL.replace('  request_id TEXT, submitted_via TEXT,\n', ''))
        db.execute("INSERT INTO wi_session_writes VALUES('k', '2026-11-20T03:00:00.000Z', ?, 'pulse')", (WI,))
        db.commit()
        db.close()
        conn = publish.connect(path)
        try:
            self.assertEqual(conn.execute('SELECT request_id, submitted_via FROM wi_session_writes').fetchall(),
                             [(None, None)])
        finally:
            conn.close()

    def test_two_connections_migrating_an_old_table_at_once(self):
        """回归（P1，#1978 第 1 轮）：两个连接同时首次打开旧库、都先看到缺列时，迁移在写事务里重读表结构，
        后到的不再重复加列（不报 duplicate column name）。"""
        import sqlite3
        path = self.root / 'race.sqlite'
        db = sqlite3.connect(path)
        db.executescript(outcomes.DDL.replace('  request_id TEXT, submitted_via TEXT,\n', ''))
        db.commit()
        db.close()
        first = sqlite3.connect(path, isolation_level=None)
        second = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(first.close)
        self.addCleanup(second.close)

        class Late:
            """second 读到缺列之后、迁移之前，first 抢先迁移完。"""
            raced = False

            def execute(self, sql, *args):
                result = second.execute(sql, *args).fetchall()
                if sql.startswith('PRAGMA table_info') and not Late.raced:
                    Late.raced = True
                    outcomes.ensure(first)
                return result

            def executescript(self, sql):
                return second.executescript(sql)

        outcomes.ensure(Late())
        self.assertTrue(Late.raced)
        columns = [r[1] for r in second.execute('PRAGMA table_info(wi_session_writes)')]
        self.assertEqual([c for c in columns if c in outcomes.ADDED_COLUMNS], list(outcomes.ADDED_COLUMNS))

    def test_owners_are_kept(self):
        outcomes.sync(self.conn, self.facts, now=NOW)
        self.assertEqual(sorted(self.conn.execute('SELECT * FROM wi_owners')),
                         [(WI, 'pulse'), ('wi_20261121_002', 'emi')])

    def items(self):
        return {r[0] for r in self.conn.execute('SELECT work_item_id FROM wi_items')}

    def sync(self, facts, name):
        path = self.root / name
        path.write_text(json.dumps(facts))
        return outcomes.sync(self.conn, path, now=NOW)

    def test_kernel_wi_inventory_follows_the_latest_complete_export(self):
        """清单是最近一份有效完整导出的成员全集：同库从非空到空、从列出到未列出都收回发布资格，
        产出等历史事实不删；不完整的导出不改清单。"""
        self.assertEqual(outcomes.inventory_state(self.conn), 'unavailable')
        self.sync(wi_facts(), 'full.json')
        self.assertEqual(self.items(), {WI, 'wi_20261121_002'})
        self.assertEqual(outcomes.inventory_state(self.conn), 'listed')
        outcomes_before = sorted(self.conn.execute('SELECT * FROM wi_outcomes'))
        # 完整导出移除了 WI、仍有别的条目：WI 不再可发布
        removed = wi_facts()
        removed['items'] = removed['items'][1:]
        self.sync(removed, 'removed.json')
        self.assertEqual(self.items(), {'wi_20261121_002'})
        self.assertEqual(outcomes.inventory_state(self.conn), 'listed')
        # 不完整导出（coverage≠complete）列出了 WI 也不改清单：它证明不了哪些 WI 不在
        self.sync(wi_facts(coverage='partial'), 'partial.json')
        self.assertEqual(self.items(), {'wi_20261121_002'})
        # 同一来源完整导出 items=[]：清单为空
        self.sync({**wi_facts(), 'items': []}, 'empty.json')
        self.assertEqual(self.items(), set())
        self.assertEqual(outcomes.inventory_state(self.conn), 'empty')
        self.assertEqual(sorted(self.conn.execute('SELECT * FROM wi_outcomes')), outcomes_before)
        # 再读回完整导出：恢复
        self.sync(wi_facts(), 'full2.json')
        self.assertEqual(self.items(), {WI, 'wi_20261121_002'})

    def test_published_wi_follows_the_inventory_in_the_same_db(self):
        """端到端：带 WI 声明的用量，清单列出时以该 WI 发布；同库换成移除它或为空的完整导出后记未关联。"""
        self.f.claim('c1', WI, listed=False)
        self.f.usage('e1')
        def published():
            return [(e['wi'], e['unlinked_reason']) for e in publish.events(self.conn, date(2026, 11, 1), date(2026, 12, 1))]
        self.assertEqual(published(), [('unassigned', 'wi_inventory_unavailable')])
        self.sync(wi_facts(), 'full.json')
        self.assertEqual(published(), [(WI, None)])
        removed = wi_facts()
        removed['items'] = removed['items'][1:]
        self.sync(removed, 'removed.json')
        self.assertEqual(published(), [('unassigned', 'declared_wi_unknown')])
        self.sync(wi_facts(), 'full2.json')
        self.sync({**wi_facts(), 'items': []}, 'empty.json')
        self.assertEqual(published(), [('unassigned', 'wi_inventory_empty')])

    def test_unreadable_or_contradicting_export_keeps_the_verified_inventory(self):
        """完整导出里读取失败的 WI（unavailable_items）不算移除，发布照旧；覆盖证据与成员结构矛盾或读不懂时
        整份清单保持上一份；读取失败但从没列入过的 WI 不因此进清单。"""
        self.f.claim('c1', WI, listed=False)
        self.f.usage('e1')
        def published():
            return [(e['wi'], e['unlinked_reason']) for e in publish.events(self.conn, date(2026, 11, 1), date(2026, 12, 1))]
        self.sync(wi_facts(), 'full.json')
        self.assertEqual(published(), [(WI, None)])
        failed = wi_facts()
        failed['items'] = failed['items'][1:]
        failed['unavailable_items'] = [{'wi': WI, 'code': 'journal_invalid'},
                                       {'wi': 'wi_20261121_099', 'code': 'journal_invalid'}]
        self.sync(failed, 'failed.json')
        self.assertEqual(self.items(), {WI, 'wi_20261121_002'})
        self.assertEqual(published(), [(WI, None)])
        broken = {
            'both': {**wi_facts(), 'items': wi_facts()['items'][1:] + [{'id': 'wi_20261121_003'}],
                     'unavailable_items': [{'wi': 'wi_20261121_003', 'code': 'x'}]},
            'item_without_id': {**wi_facts(), 'items': [{'title': 'x'}]},
            'failure_without_wi': {**wi_facts(), 'items': [], 'unavailable_items': [{'code': 'x'}]},
            'no_coverage_evidence': {k: v for k, v in wi_facts().items() if k != 'unavailable_items'} | {'items': []},
        }
        for name, document in broken.items():
            with self.subTest(name):
                self.assertEqual(self.sync(document, name + '.json')['status'], 'read')
                self.assertEqual(self.items(), {WI, 'wi_20261121_002'})
                self.assertEqual(published(), [(WI, None)])

    def test_same_export_is_reparsed_once_for_the_inventory_rule(self):
        """升级前已同步过同一份导出（游标相同）、还没按清单规则解析过：照样解析一次，之后才不重读。"""
        self.sync(wi_facts(), 'full.json')
        self.conn.execute('DELETE FROM wi_items')
        self.conn.execute('DELETE FROM wi_items_basis')
        self.assertEqual(self.sync(wi_facts(), 'full.json')['status'], 'read')
        self.assertEqual(self.items(), {WI, 'wi_20261121_002'})
        self.assertEqual(self.sync(wi_facts(), 'full.json')['status'], 'unchanged')

    def test_coverage(self):
        self.assertEqual(outcomes.coverage(self.conn, now=NOW), 'unavailable')
        outcomes.sync(self.conn, self.facts, now=NOW)
        self.assertEqual(outcomes.coverage(self.conn, now=NOW), 'complete')
        self.assertEqual(outcomes.coverage(self.conn, now=NOW + timedelta(hours=3)), 'observed')

    def test_window_and_item_refs(self):
        outcomes.sync(self.conn, self.facts, now=NOW)
        rows = outcomes.in_window(self.conn, '2026-11-20', '2026-11-21')
        self.assertEqual([(r['kind'], r['ref']) for r in rows],
                         [('pull_request_merged', 'org/PULSE#9'), ('wi_completed', 'rev:7')])
        item = outcomes.item(rows[1])
        self.assertEqual((item['wi'], item['status'], item['counted'], item['verification_level']),
                         (WI, 'accepted', True, 'human'))
        self.assertTrue(item['outcome_ref'].startswith('ccf1_'))


if __name__ == '__main__':
    unittest.main()
