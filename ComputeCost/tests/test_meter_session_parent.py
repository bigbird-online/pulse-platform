"""子会话沿用父会话的归属（views.sql t_session_parent）：父子关系来自 notify 或原生工具结果。"""
from __future__ import annotations

from contextlib import ExitStack, closing, contextmanager
import json
import re
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pulse_meter import extract_cc, extract_codex, publish, ship, store, tail  # noqa: E402
from pulse_compute_cost.runtime_subcalls import native_launches  # noqa: E402
from pulse_compute_cost import runtime_subcalls  # noqa: E402
from test_meter_views import Fixture, session  # noqa: E402
from test_runtime_subcalls_cc import assistant, result, COMMAND  # noqa: E402

A, B, C = 'wi_20261121_001', 'wi_20261121_002', 'wi_20261121_003'
PARENT = '919d0f59-f182-4db1-9e24-8ffa205834ae'
CHILD = '01a23e29-6c2c-7860-ab98-73c8eb229617'
CHILD_CWD = '/Users/owner/Coevolution/PARA/Areas/domain-skills/writing/marsh-space/outputs/goods/furniture'


class SessionParentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.f = Fixture(Path(self.tmp.name))
        self.f.inventory(A, B, C)
        self.f.launch('x1', 'execution', sid=PARENT, agent='marsh', at='2026-11-20T00:00:00.000Z')

    def link(self, child=CHILD, parent=PARENT, parent_runtime='cc', node='ownermac'):
        self.f._insert('session_parents', {'node': node, 'runtime': 'codex', 'session_ref': session('codex', child),
                                           'parent_ref': session(parent_runtime, parent),
                                           'parent_runtime': parent_runtime})

    def child(self, event_id, at, *, sid=CHILD, cwd=CHILD_CWD, agent_id=''):
        self.f.usage(event_id, runtime='codex', sid=sid, at=at, cwd=cwd, turn_id='', agent_id=agent_id)

    def rows(self):
        return {e['event_id']: (e['agent'], e['wi'], e['wi_source']) for e in self.f.events()}

    def test_a_child_without_evidence_takes_the_parents_wi_at_its_start(self):
        """父会话 01:00 声明 A、03:00 声明 B；02:00 开始的子会话整段归 A（取开始时刻，不随父会话之后的切换），
        Agent 取父会话的；来源沿用父会话那条证据的类。没有父会话记录的同类会话照旧记未声明。"""
        f = self.f
        f.evidence('d1', A, sid=PARENT, at='2026-11-20T01:00:00.000Z')
        f.evidence('d2', B, sid=PARENT, at='2026-11-20T03:00:00.000Z')
        f.usage('p1', sid=PARENT, at='2026-11-20T01:30:00.000Z', cwd='/elsewhere')
        self.link()
        self.child('c1', '2026-11-20T02:00:00.000Z')
        self.child('c2', '2026-11-20T03:30:00.000Z')
        self.child('alone', '2026-11-20T02:00:00.000Z', sid='01a23e29-0000-7000-8000-000000000000')
        self.assertEqual(self.rows(), {'p1': ('marsh', A, 'declared'), 'c1': ('marsh', A, 'declared'),
                                       'c2': ('marsh', A, 'declared'),
                                       'alone': ('unassigned', 'undeclared', 'undeclared')})

    def test_a_child_that_starts_before_the_parents_first_evidence_takes_the_first_wi(self):
        f = self.f
        f.usage('p0', sid=PARENT, at='2026-11-20T00:30:00.000Z')
        f.evidence('d1', A, sid=PARENT, at='2026-11-20T01:00:00.000Z')
        self.link()
        self.child('c1', '2026-11-20T00:40:00.000Z')
        self.assertEqual(self.rows()['c1'], ('marsh', A, 'declared'))

    def test_the_childs_own_declaration_wins_and_none_does_not(self):
        """子会话自己声明了 WI 就照自己的；只声明过 none 的照沿用。"""
        f = self.f
        f.evidence('d1', A, sid=PARENT, at='2026-11-20T01:00:00.000Z')
        f.usage('p1', sid=PARENT, at='2026-11-20T01:30:00.000Z')
        own, quiet = '01a23e29-1111-7000-8000-000000000001', '01a23e29-2222-7000-8000-000000000002'
        self.link(child=own)
        self.link(child=quiet)
        f.evidence('o1', C, sid=own, runtime='codex', at='2026-11-20T02:00:00.000Z')
        f.evidence('q1', 'none', sid=quiet, runtime='codex', at='2026-11-20T02:00:00.000Z')
        self.child('own', '2026-11-20T02:00:01.000Z', sid=own)
        self.child('quiet', '2026-11-20T02:00:01.000Z', sid=quiet)
        rows = self.rows()
        self.assertEqual(rows['own'][1:], (C, 'declared'))
        self.assertEqual(rows['quiet'], ('marsh', A, 'declared'))

    def test_the_childs_own_unusable_evidence_is_kept_not_replaced(self):
        """子会话自己有切换证据、只是用不上（声明的 WI 不在清单、启动记录的 WI 不在清单）：
        照会话自己的顺序：不在受管工作区的记未关联，在受管工作区的取该工作区的 WI，自己是定时任务的照定时任务；
        不换成父会话的 WI。没有切换证据、在受管工作区的子会话沿用父会话的（沿用排在工作区之前）。Agent 仍取父会话的。"""
        f = self.f
        f.evidence('d1', A, sid=PARENT, at='2026-11-20T01:00:00.000Z')
        f.usage('p1', sid=PARENT, at='2026-11-20T01:30:00.000Z')
        unlisted, launched, cron = ('01a23e29-4444-7000-8000-000000000004', '01a23e29-6666-7000-8000-000000000006',
                                    '01a23e29-7777-7000-8000-000000000007')
        for sid in (unlisted, launched, cron):
            self.link(child=sid)
        f.evidence('u1', 'wi_20261121_999', sid=unlisted, runtime='codex', at='2026-11-20T02:00:00.000Z',
                   listed=False)
        f.launch('l1', 'execution', sid=launched, runtime='codex', wi='wi_20261121_998', listed=False,
                 at='2026-11-20T02:00:00.000Z')
        f.launch('j1', 'scheduled_session', sid=cron, runtime='codex', job_id='aki-19dad28dcce',
                 at='2026-11-20T02:00:00.000Z')
        for name, sid in (('unlisted', unlisted), ('launched', launched), ('cron', cron)):
            self.child(name, '2026-11-20T02:00:01.000Z', sid=sid)
        ws = '/u/.local/state/agent-harness/workspaces/org/PULSE/' + B + '/workspace.op_1.0'
        in_ws, quiet_ws = '01a23e29-9999-7000-8000-000000000009', '01a23e29-aaaa-7000-8000-00000000000a'
        self.link(child=in_ws)
        self.link(child=quiet_ws)
        f.evidence('u2', 'wi_20261121_999', sid=in_ws, runtime='codex', at='2026-11-20T02:00:00.000Z', listed=False)
        self.child('in_ws', '2026-11-20T02:00:01.000Z', sid=in_ws, cwd=ws)
        self.child('quiet_ws', '2026-11-20T02:00:01.000Z', sid=quiet_ws, cwd=ws)
        rows = self.rows()
        self.assertEqual(rows['unlisted'], ('marsh', 'unassigned', 'unattributed'))
        self.assertEqual(rows['launched'][1:], ('unassigned', 'unattributed'))
        self.assertEqual(rows['cron'][1:], ('cron:aki-19dad28dcce', 'scheduled_job'))
        self.assertEqual(rows['in_ws'][1:], (B, 'workspace'))
        self.assertEqual(rows['quiet_ws'][1:], (A, 'declared'))
        conn = publish.connect(f.path)
        try:
            self.assertEqual(publish.holder_write_diagnostics(conn)['session_parents']['inherited_wi'], 1)  # quiet_ws
        finally:
            conn.close()

    def test_diagnostics_count_only_inheritance_that_was_used(self):
        """诊断按实际用上的来源计：子会话用自己的 WI 与 Agent 时不计；沿用了才计。"""
        f = self.f
        f.workspace('/w/emi', 'emi')
        f.evidence('d1', A, sid=PARENT, at='2026-11-20T01:00:00.000Z')
        f.usage('p1', sid=PARENT, at='2026-11-20T01:30:00.000Z')
        own = '01a23e29-8888-7000-8000-000000000008'
        self.link(child=own)
        self.link()
        f.evidence('o1', C, sid=own, runtime='codex', at='2026-11-20T02:00:00.000Z')
        self.child('own', '2026-11-20T02:00:01.000Z', sid=own, cwd='/w/emi/x')
        self.child('c1', '2026-11-20T02:00:01.000Z')
        rows = self.rows()
        self.assertEqual(rows['own'], ('emi', C, 'declared'))
        self.assertEqual(rows['c1'], ('marsh', A, 'declared'))
        conn = publish.connect(f.path)
        try:
            self.assertEqual(publish.holder_write_diagnostics(conn)['session_parents'],
                             {'linked': 2, 'ambiguous': 0, 'inherited_wi': 1, 'inherited_agent': 1,
                              'linked_by_basis': {'notify': 2, 'tool_result': 0}})
        finally:
            conn.close()

    def test_diagnostics_count_effective_usage_only(self):
        """回归：子会话唯一的生效用量是分身线程的、用它自己的 WI；被原生记录压掉的 Host 重复记录（主线程）不算沿用。"""
        f = self.f
        f.evidence('d1', A, sid=PARENT, at='2026-11-20T01:00:00.000Z')
        f.usage('p1', sid=PARENT, at='2026-11-20T01:30:00.000Z')
        self.link()
        f.evidence('s1', C, sid=CHILD, runtime='codex', agent_id='a1', at='2026-11-20T02:00:00.000Z')
        self.child('c1', '2026-11-20T02:00:01.000Z', agent_id='a1')
        f.usage('h1', runtime='codex', sid=CHILD, source='host', at='2026-11-20T02:00:01.000Z', cwd=CHILD_CWD,
                turn_id='')
        rows = self.rows()
        self.assertEqual(set(rows), {'p1', 'c1'})
        self.assertEqual(rows['c1'], ('marsh', C, 'declared'))
        conn = publish.connect(f.path)
        try:
            self.assertEqual(publish.holder_write_diagnostics(conn)['session_parents'],
                             {'linked': 1, 'ambiguous': 0, 'inherited_wi': 0, 'inherited_agent': 1,
                              'linked_by_basis': {'notify': 1, 'tool_result': 0}})
        finally:
            conn.close()

    def test_two_parents_are_ambiguous_and_nothing_is_inherited(self):
        """记录里有两个父会话（CC 起的 Codex 又起 codex exec，或被另一会话续接）：判不出直接父会话，WI 与 Agent 都不沿用。"""
        f = self.f
        f.evidence('d1', A, sid=PARENT, at='2026-11-20T01:00:00.000Z')
        self.link()
        self.link(parent='01a23e00-aaaa-7000-8000-00000000000a', parent_runtime='codex')
        self.child('c1', '2026-11-20T02:00:00.000Z')
        self.assertEqual(self.rows()['c1'], ('unassigned', 'undeclared', 'undeclared'))
        conn = publish.connect(f.path)
        try:
            self.assertEqual(publish.holder_write_diagnostics(conn)['session_parents'],
                             {'linked': 0, 'ambiguous': 1, 'inherited_wi': 0, 'inherited_agent': 0,
                              'linked_by_basis': {'notify': 0, 'tool_result': 0}})
        finally:
            conn.close()

    def test_a_parent_without_a_wi_leaves_the_child_undeclared_but_names_its_agent(self):
        """父会话自己判不出 WI（未声明）：子会话不补 WI，仍记未声明；Agent 照父会话的。"""
        self.f.usage('p1', sid=PARENT, at='2026-11-20T01:00:00.000Z')
        self.link()
        self.child('c1', '2026-11-20T02:00:00.000Z')
        self.assertEqual(self.rows()['c1'], ('marsh', 'undeclared', 'undeclared'))

    def test_a_parent_with_unusable_evidence_passes_nothing_on(self):
        """父会话的声明不在清单（证据不可用）：子会话不沿用这个未知，照自己的（这里是未声明）。"""
        f = self.f
        f.evidence('d1', 'wi_20261121_999', sid=PARENT, at='2026-11-20T01:00:00.000Z', listed=False)
        f.usage('p1', sid=PARENT, at='2026-11-20T01:30:00.000Z')
        self.link()
        self.child('c1', '2026-11-20T02:00:00.000Z')
        rows = self.rows()
        self.assertEqual(rows['p1'], ('marsh', 'unassigned', 'unattributed'))
        self.assertEqual(rows['c1'], ('marsh', 'undeclared', 'undeclared'))

    def test_a_scheduled_parent_passes_its_job_on(self):
        """定时任务会话起的子会话归同一个定时任务。"""
        f = self.f
        cron = 'a0c3e0e4-5f6a-4b7c-8d9e-0f1a2b3c4d5e'
        f.launch('j1', 'scheduled_session', sid=cron, job_id='aki-19dad28dcce', agent='aki',
                 at='2026-11-20T01:00:00.000Z')
        f.usage('p1', sid=cron, at='2026-11-20T01:00:01.000Z')
        self.link(parent=cron)
        self.child('c1', '2026-11-20T01:05:00.000Z')
        self.assertEqual(self.rows()['c1'], ('aki', 'cron:aki-19dad28dcce', 'scheduled_job'))

    def test_a_codex_parent_and_the_childs_own_agent_and_subthreads(self):
        """父会话是 Codex（CODEX_THREAD_ID）同样沿用；子会话自己认得出 Agent（登记的工作区）时用自己的；
        子会话的分身线程没有自己的切换点时随子会话。"""
        f = self.f
        parent = '01a240b0-a598-7b72-9fc8-af995fdaed43'
        f.workspace('/w/emi', 'emi')
        f.evidence('d1', B, sid=parent, runtime='codex', at='2026-11-20T01:00:00.000Z')
        f.usage('p1', runtime='codex', sid=parent, at='2026-11-20T01:10:00.000Z', cwd='/tmp/p', turn_id='')
        self.link(parent=parent, parent_runtime='codex')
        self.child('c1', '2026-11-20T02:00:00.000Z', cwd='/w/emi/x')
        self.child('c2', '2026-11-20T02:01:00.000Z', cwd='/w/emi/x', agent_id='01a240b1-0000-7000-8000-000000000000')
        rows = self.rows()
        self.assertEqual(rows['c1'], ('emi', B, 'declared'))
        self.assertEqual(rows['c2'], ('emi', B, 'declared'))
        self.assertEqual(rows['p1'], ('unassigned', B, 'declared'))   # wi_owners 未登记：父会话自己也认不出

    def test_unique_notify_chain_is_inherited(self):
        """孙会话沿唯一父链取祖先的 WI。"""
        f = self.f
        f.evidence('d1', A, sid=PARENT, at='2026-11-20T01:00:00.000Z')
        self.link()
        self.child('c1', '2026-11-20T02:00:00.000Z')
        grandchild = '01a23e29-3333-7000-8000-000000000003'
        self.link(child=grandchild, parent=CHILD, parent_runtime='codex')
        self.child('g1', '2026-11-20T02:10:00.000Z', sid=grandchild)
        rows = self.rows()
        self.assertEqual(rows['c1'][1], A)
        self.assertEqual(rows['g1'][1:], (A, 'declared'))


    def test_a_cycle_has_no_inheritable_parent_chain(self):
        other = '01a23e29-3333-7000-8000-000000000003'
        self.link(child=CHILD, parent=other, parent_runtime='codex')
        self.link(child=other, parent=CHILD, parent_runtime='codex')
        self.f.evidence('cycle', A, sid=other, runtime='codex', at='2026-11-20T01:00:00.000Z')
        self.child('child', '2026-11-20T02:00:00.000Z')
        self.child('other', '2026-11-20T02:10:00.000Z', sid=other)
        self.assertEqual(self.rows()['child'], ('unassigned', 'undeclared', 'undeclared'))


class ToolParentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.f = Fixture(self.root)
        self.f.inventory(A, B, C)
        self.f.launch('parent', 'execution', sid=PARENT, agent='marsh', at='2026-11-20T00:00:00.000Z')
        self.f.evidence('d1', A, sid=PARENT, at='2026-11-20T01:00:00.000Z')
        self.f.evidence('d2', B, sid=PARENT, at='2026-11-20T03:00:00.000Z')
        self.f.usage('p1', sid=PARENT, at='2026-11-20T01:30:00.000Z')
        self.cc = self.root / 'projects'
        self.codex = self.root / 'sessions'
        self.node_db = self.root / 'node' / 'node.sqlite'
        self.acked = dict.fromkeys(store.FACT_TABLES, 0)

    def write(self, path, rows, mode='w'):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open(mode) as handle:
            handle.writelines(json.dumps(row) + '\n' for row in rows)

    def cc_pair(self, output, parent=PARENT, index=0, command=COMMAND):
        call, owner = f'toolu_{index}', f'launch-{index}'
        return [
            {**assistant(owner, call, command, '2026-11-20T02:00:00Z', msg=owner), 'sessionId': parent},
            {**result(f'result-{index}', call, owner, output, '2026-11-20T04:00:00Z'), 'sessionId': parent},
        ]

    def thread(self, child=CHILD):
        return json.dumps({'type': 'thread.started', 'thread_id': child})

    def collect(self, node='ownermac', *, send=True):
        registry = {'sources': [{'kind': kind, 'path': str(path), 'node': node}
                                for kind, path in [('cc', self.cc), ('codex', self.codex)]]}
        with patch.object(tail, 'cron_jobs_path', return_value=None):
            outcome = tail.run(self.node_db, registry, since=None)
        if send:
            with closing(store.connect(self.node_db)) as local, closing(store.connect(self.f.path)) as central:
                batch, top, _ = ship.build_batch(local, node, self.acked)
                ship.apply_batch(central, *ship._decode(batch), peer=node)
                self.acked.update(top)
        return outcome

    def usage(self, sid=CHILD, event='child', at='2026-11-20T03:30:00.000Z'):
        self.f.usage(event, sid=sid, runtime='codex', at=at)

    def diagnostics(self):
        with closing(publish.connect(self.f.path)) as conn:
            return publish.holder_write_diagnostics(conn)['session_parents']

    def test_cc_result_forms_include_subagent_and_use_launch_time(self):
        forms = [
            lambda sid: self.thread(sid),
            lambda sid: json.dumps({'type': 'thread.started', 'thread_id': sid}, indent=2),
            lambda sid: [{'type': 'text', 'text': f'session id: {sid}'}],
        ]
        for index, output in enumerate(forms):
            child = f'01a23e29-1111-7000-8000-{index:012d}'
            path = self.cc / 'project' / PARENT / 'subagents' / f'agent-{index}.jsonl'
            command = COMMAND if index < 2 else COMMAND.replace(' --json', '')
            self.write(path, self.cc_pair(output(child), index=index, command=command))
            self.usage(child, f'child-{index}')
        self.collect('oracle-node-1')
        rows = {r['event_id']: r for r in self.f.events()}
        for index in range(len(forms)):
            row = rows[f'child-{index}']
            self.assertEqual((row['agent'], row['wi'], row['wi_source']), ('marsh', A, 'declared'))
            self.assertEqual(publish.tenant_of(row['agent'], {'marsh': {'id': 'bigbird'}}), 'bigbird')
        self.assertEqual(self.diagnostics()['linked_by_basis'], {'notify': 0, 'tool_result': 3})
        self.assertEqual(self.collect('oracle-node-1')['rows_changed'], 0)

    def test_bash_output_cannot_supply_notify_or_nested_startup_identity(self):
        path = self.cc / 'project' / f'{PARENT}.jsonl'
        self.usage()
        wrapped = {'output': self.thread()}
        cases = [
            (COMMAND, json.dumps({'type': 'example', 'thread-id': CHILD})),
            (COMMAND, json.dumps({'type': 'agent-turn-complete', 'thread-id': CHILD})),
            (COMMAND, json.dumps({'type': 'item.completed', 'item': {'text': self.thread()}}) + '\n' + self.thread()),
            (COMMAND, json.dumps(wrapped)),
            (COMMAND, 'Chunk ID: fake\nWall time: 0.1 seconds\nOutput:\n' + self.thread()),
            (COMMAND.replace(' --json', ''), self.thread()),
            (COMMAND, self.thread() + ' trailing shell text'),
            ('printf ordinary-output', self.thread()),
            ('/tmp/codex exec --json task', self.thread()),
            ('codex exec --json task#word || printf ordinary-output', self.thread()),
        ]
        for command, output in cases:
            with self.subTest(command=command, output=output):
                self.write(path, self.cc_pair(output, command=command))
                self.collect()
                self.assertEqual(self.diagnostics()['linked_by_basis']['tool_result'], 0)
                child = self.f.one('child')
                self.assertEqual((child['wi'], child['agent']), ('undeclared', 'unassigned'))

    def test_resume_cannot_reparent_usage_from_before_the_call(self):
        path = self.cc / 'project' / f'{PARENT}.jsonl'
        self.usage(event='before', at='2026-11-20T00:30:00.000Z')
        self.usage(event='during')
        commands = [f'codex exec resume --json {CHILD} go',
                    f'codex e --json resume {CHILD} go',
                    'codex exec resume --last --json go']
        for command in commands:
            with self.subTest(command=command):
                self.write(path, self.cc_pair(self.thread(), command=command))
                self.collect()
                with closing(store.connect(self.node_db)) as local:
                    self.assertEqual(store.table_rows(local, 'session_tool_parents'), [])
                for event in ('before', 'during'):
                    row = self.f.one(event)
                    self.assertEqual((row['wi'], row['agent']), ('undeclared', 'unassigned'))
        # A row retained in the central DB from the original extractor also
        # cannot reparent a thread with usage earlier than the alleged start.
        self.f._insert('session_tool_parents', {
            'node': 'ownermac', 'runtime': 'codex', 'session_ref': session('codex', CHILD),
            'parent_ref': session('cc', PARENT), 'parent_runtime': 'cc', 'started_at': '2026-11-20T02:00:00.000Z',
        })
        self.assertEqual(self.diagnostics()['linked_by_basis']['tool_result'], 0)
        self.assertEqual(self.f.one('before')['wi'], 'undeclared')

    def test_release_order_rollback_collects_and_ships_with_pending_tool_parent_retraction(self):
        removed = '01a23e29-7777-7000-8000-000000000007'
        retained_path = self.cc / 'project' / f'{PARENT}.jsonl'
        removed_path = self.cc / 'project' / PARENT / 'subagents' / 'agent-removed.jsonl'
        self.write(retained_path, self.cc_pair(self.thread()))
        self.write(removed_path, self.cc_pair(self.thread(removed), index=1))
        for child in (CHILD, removed):
            self.usage(child, child)

        # The previous release only knows the shared source and shipping tables.
        new_tables = {'session_tool_parents', 'tool_parent_retractions'}
        old_keys = {table: keys for table, keys in store.KEYS.items() if table not in new_tables}
        old_facts = tuple(table for table in store.FACT_TABLES if table not in new_tables)
        old_retractable = tuple(table for table in store.RETRACTABLE if table not in new_tables)

        @contextmanager
        def old_release():
            with ExitStack() as stack:
                for target, name, value in [
                    (extract_cc.Extractor, 'PARSER_VERSION', 3),
                    (extract_cc.Subcalls, 'cc', lambda *args: []),
                    (store, 'FILE_ROW_TABLES', ('file_rows',)),
                    (store, 'KEYS', old_keys),
                    (store, 'FACT_TABLES', old_facts),
                    (store, 'RETRACTABLE', old_retractable),
                ]:
                    stack.enter_context(patch.object(target, name, value))
                yield

        with old_release():
            self.collect()
        self.collect()  # Both tool parent facts have reached the upgraded receiver.
        self.assertEqual(self.f.one(removed)['wi'], A)
        self.write(removed_path, self.cc_pair('no startup', index=1))
        self.collect(send=False)
        with closing(store.connect(self.node_db)) as local:
            pending = local.execute('SELECT change_seq FROM tool_parent_retractions').fetchone()[0]
            self.assertFalse(local.execute("SELECT 1 FROM file_rows WHERE table_name='session_tool_parents'").fetchone())
            self.assertFalse(local.execute("SELECT 1 FROM retractions WHERE table_name='session_tool_parents'").fetchone())

        # Replay the original PR's storage layout and reopen with the fixed release.
        with closing(store.connect(self.node_db)) as local, store.transaction(local):
            local.execute("INSERT INTO file_rows SELECT * FROM tool_parent_file_rows")
            local.execute("INSERT INTO retractions SELECT * FROM tool_parent_retractions")
            local.execute("DELETE FROM tool_parent_file_rows")
            local.execute("DELETE FROM tool_parent_retractions")
            local.execute("DELETE FROM meta WHERE key='tool_parent_storage'")
        with closing(store.connect(self.node_db)) as local:
            self.assertTrue(local.execute('SELECT 1 FROM tool_parent_file_rows').fetchone())
            self.assertEqual(local.execute('SELECT change_seq FROM tool_parent_retractions').fetchone()[0], pending)

        # Node rolls back first and sends ordinary changes to the still-new receiver.
        self.write(removed_path, [])
        with old_release():
            outcome = self.collect(send=False)
            self.assertEqual((outcome['files_read'], outcome['backlog_files']), (2, 0))
            with closing(store.connect(self.node_db)) as local:
                version = local.execute("SELECT parser_version FROM file_cursors WHERE path=?",
                                        (str(retained_path),)).fetchone()[0]
                self.assertEqual(version, 3)
                batch, top, _ = ship.build_batch(local, 'ownermac', self.acked)
        with closing(store.connect(self.f.path)) as central:
            ship.apply_batch(central, *ship._decode(batch), peer='ownermac')
        self.acked.update(top)
        self.assertGreater(self.acked['retractions'], pending)
        self.assertEqual(self.acked['tool_parent_retractions'], 0)

        # The receiver can then roll back and accept another ordinary batch.
        with old_release():
            self.write(retained_path, self.cc_pair(self.thread(), index=2))
            self.assertGreater(self.collect()['rows_changed'], 0)

        self.collect()
        self.assertEqual(self.acked['tool_parent_retractions'], pending)
        self.assertEqual(self.f.one(removed)['wi'], 'undeclared')
        self.assertEqual(self.f.one(CHILD)['wi'], A)

    def test_version_upgrade_rereads_history_and_replacement_retracts_tool_evidence(self):
        path = self.cc / 'project' / f'{PARENT}.jsonl'
        self.write(path, self.cc_pair(self.thread()))
        self.usage()
        with patch.object(extract_cc.Extractor, 'PARSER_VERSION', 3), \
                patch.object(extract_cc.Subcalls, 'cc', return_value=[]):
            self.collect()
        self.assertEqual(self.f.one('child')['wi'], 'undeclared')
        self.collect()
        self.assertEqual(self.f.one('child')['wi'], A)
        self.write(path, self.cc_pair('no session id'))
        self.collect()
        self.assertEqual(self.f.one('child')['wi'], 'undeclared')

    def persisted(self, preview, size='393.4KB', more=True):
        """CC's wrapper for a large tool result: a path plus a preview of the output head."""
        return ('<persisted-output>\nOutput too large (' + size + '). Full output saved to: '
                f'/Users/owner/.claude/projects/p/{PARENT}/tool-results/b1.txt\n\n'
                'Preview (first 2KB):\n' + preview + ('\n...\n' if more else '\n') + '</persisted-output>')

    def header(self, child=CHILD):
        return ('OpenAI Codex v0.159.2\n--------\nworkdir: /work/cover\nmodel: gpt-test\nprovider: openai\n'
                f'approval: never\nsandbox: workspace-write\nsession id: {child}\n--------\nuser\ntask')

    def assert_cc_link_cases(self, cases):
        path = self.cc / 'project' / PARENT / 'subagents' / 'agent-wrapped.jsonl'
        self.usage()
        for output, json_mode, linked in cases:
            with self.subTest(output=output):
                command = COMMAND if json_mode else COMMAND.replace(' --json', '')
                self.write(path, self.cc_pair(output, command=command))
                self.collect()
                self.assertEqual(self.diagnostics()['linked_by_basis']['tool_result'], int(linked))
                child = self.f.one('child')
                self.assertEqual((child['wi'], child['agent']),
                                 (A, 'marsh') if linked else ('undeclared', 'unassigned'))
                self.write(path, self.cc_pair(output, command=command)[:1])
                self.collect()
                self.assertEqual(self.f.one('child')['wi'], 'undeclared')

    def test_cc_persisted_output_and_stdin_notice_link_the_child(self):
        events = self.thread() + '\n{"type":"turn.started"}\n{"type":"item.completed","item":{"id":"item_0","te'
        self.assert_cc_link_cases([
            (self.persisted(events), True, True),
            (self.persisted(self.thread(), size='2.1MB', more=False), True, True),
            (self.persisted(self.header()), False, True),
            ('Reading prompt from stdin...\n' + self.thread(), True, True),
            ('Reading additional input from stdin...\n' + self.thread(), True, True),
            ('Reading prompt from stdin...\n' + self.header(), False, True),
            (self.persisted('Reading prompt from stdin...\n' + events), True, True),
            (self.persisted('Reading additional input from stdin...\n' + self.header()), False, True),
            ([{'type': 'text', 'text': self.persisted(events)}], True, True),
            # CRLF output (tty) inside the result or inside CC's preview.
            ('Reading prompt from stdin...\r\n' + self.thread() + '\r\n', True, True),
            ('Reading prompt from stdin...\r\n' + self.header().replace('\n', '\r\n'), False, True),
            (self.header().replace('\n', '\r\n'), False, True),
            (self.persisted(('Reading prompt from stdin...\n' + events).replace('\n', '\r\n')), True, True),
            (self.persisted(('Reading additional input from stdin...\n' + self.header()).replace('\n', '\r\n')),
             False, True),
        ])

    def test_cc_persisted_output_rejects_near_misses(self):
        events = self.thread() + '\n{"type":"turn.started"}'
        self.assert_cc_link_cases([
            (self.persisted(self.thread()[:60]), True, False),
            (self.persisted('garbage\n' + events), True, False),
            (self.persisted('{"type":"turn.started"}\n' + events), True, False),
            (self.persisted('{"type":"item.completed","item":{"text":' + json.dumps(self.thread()) + '}}'),
             True, False),
            (self.persisted(events)[:-len('</persisted-output>')], True, False),
            ('note\n' + self.persisted(events), True, False),
            (self.persisted(events).replace('Output too large', 'Output was large'), True, False),
            (self.persisted(events).replace('\n\nPreview', '\nPreview'), True, False),
            (self.persisted(events).replace('(first 2KB)', '(first part)'), True, False),
            (self.persisted(events).replace('<persisted-output>', '<persisted-output >'), True, False),
            (self.persisted(self.persisted(events)), True, False),
            ('Reading prompt from stdin...\nReading prompt from stdin...\n' + self.thread(), True, False),
            ('Reading prompt from stdin.\n' + self.thread(), True, False),
            ('Reading prompt from stdin... ' + self.thread(), True, False),
            ('Reading prompt from file...\n' + self.thread(), True, False),
            ('Reading prompt from stdin...\r\nReading prompt from stdin...\r\n' + self.thread(), True, False),
            ('Reading prompt from stdin...\r\r\n' + self.thread(), True, False),
            ('Reading prompt from stdin...\r' + self.thread(), True, False),
            # CC writes its own wrapper with LF; a CRLF wrapper is not that shape.
            (self.persisted(events).replace('\n', '\r\n'), True, False),
            (self.persisted(events).replace('\n\nPreview', '\r\n\r\nPreview'), True, False),
            (self.header().replace('--------\n', '--------\r\r\n', 1), False, False),
        ])

    def test_codex_exec_accepts_one_stdin_notice_before_startup(self):
        path = self.codex_tool_rollout()
        command = 'codex exec --json - < prompt.md'
        for stdout, linked in [('Reading prompt from stdin...\n' + self.thread() + '\n', True),
                               # A tty (exec_command tty=true) keeps CRLF line ends.
                               ('Reading prompt from stdin...\r\n' + self.thread() + '\r\n', True),
                               ('Reading additional input from stdin...\r\n' + self.thread() + '\r\n', True),
                               (self.thread() + '\r\n{"type":"turn.started"}\r\n', True),
                               ('Reading prompt from stdin...\r\nReading prompt from stdin...\r\n'
                                + self.thread() + '\r\n', False),
                               ('Reading prompt from stdin...\r\r\n' + self.thread() + '\r\n', False),
                               ('Reading prompt from stdin...\nnoise\n' + self.thread() + '\n', False),
                               (self.persisted(self.thread()), False)]:
            with self.subTest(stdout=stdout):
                self.write(path, self.codex_exec_pair(stdout, command, exit_code=0), mode='a')
                self.collect()
                self.assert_codex_child_attribution(linked)
                self.write(path, [{'type': 'session_meta', 'payload': {'id': PARENT}}])
                self.collect()

    def test_cc_upgrade_rereads_persisted_output_written_before_the_fix(self):
        path = self.cc / 'project' / f'{PARENT}.jsonl'
        self.write(path, self.cc_pair(self.persisted(self.thread())))
        self.usage()
        self.assertGreaterEqual(extract_cc.Extractor.PARSER_VERSION, 7)
        with patch.object(extract_cc.Extractor, 'PARSER_VERSION', 6), \
                patch.object(runtime_subcalls, '_CC_PERSISTED', re.compile(r'(?!)')):
            self.collect()
        self.assertEqual(self.f.one('child')['wi'], 'undeclared')
        self.collect()
        self.assertEqual((self.f.one('child')['wi'], self.f.one('child')['agent']), (A, 'marsh'))

    def test_codex_upgrade_rereads_stdin_notice_receipts_written_before_the_fix(self):
        """v7 cursors over receipts that start with the stdin notice (LF and tty CRLF) are re-read at v8."""
        path = self.codex_tool_rollout()
        stdout = 'Reading prompt from stdin...\r\n' + self.thread() + '\r\n'
        self.write(path, self.codex_exec_pair(stdout, 'codex exec --json - < prompt.md', exit_code=0), mode='a')
        self.assertGreaterEqual(extract_codex.Extractor.PARSER_VERSION, 8)
        with patch.object(extract_codex.Extractor, 'PARSER_VERSION', 7), \
                patch.object(runtime_subcalls, '_STDIN_NOTICE', re.compile(r'(?!)')):
            self.collect()
        self.assert_codex_child_attribution(False)
        self.collect()
        self.assert_codex_child_attribution(True)
        self.assertEqual(self.collect()['rows_changed'], 0)

    def test_incremental_pairs_require_matching_tool_and_child_id(self):
        first, last = self.cc_pair(self.thread())
        path = self.cc / 'project' / f'{PARENT}.jsonl'
        self.usage()
        self.write(path, [first, {**last, 'sourceToolAssistantUUID': 'foreign-launch'}])
        self.collect()
        self.assertEqual(self.f.one('child')['wi'], 'undeclared')
        self.write(path, [last], mode='a')
        self.collect()
        self.assertEqual(self.f.one('child')['wi'], A)

    def test_two_tool_parents_leave_the_child_unknown(self):
        other = '01a23e29-7777-7000-8000-000000000007'
        for parent in (PARENT, other):
            self.write(self.cc / 'project' / f'{parent}.jsonl', self.cc_pair(self.thread(), parent))
        self.usage()
        self.collect()
        child = self.f.one('child')
        self.assertEqual((child['agent'], child['wi']), ('unassigned', 'undeclared'))
        self.assertEqual(self.diagnostics()['ambiguous'], 1)

    def test_notify_and_tool_result_agree_or_leave_the_child_unknown(self):
        self.write(self.cc / 'project' / f'{PARENT}.jsonl', self.cc_pair(self.thread()))
        self.usage()
        self.collect()
        notify = {'node': 'ownermac', 'runtime': 'codex', 'session_ref': session('codex', CHILD),
                  'parent_ref': session('cc', PARENT), 'parent_runtime': 'cc'}
        self.f._insert('session_parents', notify)
        self.assertEqual(self.f.one('child')['wi'], A)
        self.assertEqual(self.diagnostics()['linked_by_basis'], {'notify': 1, 'tool_result': 1})
        self.f._insert('session_parents', {**notify,
            'parent_ref': session('cc', '01a23e29-7777-7000-8000-000000000007')})
        self.assertEqual(self.f.one('child')['wi'], 'undeclared')
        self.assertEqual(self.diagnostics()['ambiguous'], 1)

    def codex_tool_rollout(self):
        self.f.launch('codex-parent', 'execution', runtime='codex', sid=PARENT,
                      agent='marsh', at='2026-11-20T00:00:00.000Z')
        self.f.evidence('codex-wi', A, runtime='codex', sid=PARENT, at='2026-11-20T01:00:00.000Z')
        self.usage(PARENT, 'codex-parent', at='2026-11-20T01:30:00.000Z')
        self.usage()
        path = self.codex / f'rollout-{PARENT}.jsonl'
        self.write(path, [{'type': 'session_meta', 'payload': {'id': PARENT}}])
        return path

    def native_exec_pair(self, call, script, stdout, started, ended, **status):
        receipt = {'chunk_id': call, 'wall_time_seconds': 0.1, 'output': stdout,
                   'original_token_count': len(stdout), **status}
        return [
            {'type': 'response_item', 'timestamp': started,
             'payload': {'type': 'custom_tool_call', 'name': 'exec', 'call_id': call, 'input': script}},
            {'type': 'response_item', 'timestamp': ended,
             'payload': {'type': 'custom_tool_call_output', 'call_id': call, 'output': [
                 {'type': 'input_text', 'text': 'Script completed\nOutput:\n'},
                 {'type': 'input_text', 'text': json.dumps(receipt)},
             ]}},
        ]

    def codex_exec_pair(self, stdout, command='codex exec --json task', **status):
        script = 'text(await tools.exec_command({cmd:' + json.dumps(command) + '}))'
        return self.native_exec_pair('launch', script, stdout, '2026-11-20T02:00:00Z',
                                     '2026-11-20T02:01:00Z', **status)

    def assert_codex_child_attribution(self, linked):
        self.assertEqual(self.diagnostics()['linked_by_basis']['tool_result'], int(linked))
        child = self.f.one('child')
        self.assertEqual((child['wi'], child['agent']),
                         (A, 'marsh') if linked else ('undeclared', 'unassigned'))

    def test_codex_exec_exited_and_running_receipts_publish_the_same_parent(self):
        path = self.codex_tool_rollout()
        for status in ({'exit_code': 0}, {'session_id': 12345}):
            with self.subTest(status=status):
                self.write(path, self.codex_exec_pair(self.thread() + '\n', **status), mode='a')
                self.collect()
                self.assert_codex_child_attribution(True)
                # Retract the first case's fact before exercising the next receipt.
                self.write(path, [{'type': 'session_meta', 'payload': {'id': PARENT}}])
                self.collect()
                self.assert_codex_child_attribution(False)

    def test_codex_exec_startup_can_span_incremental_process_poll_results(self):
        path = self.codex_tool_rollout()
        startup = self.thread() + '\n'
        self.write(path, self.codex_exec_pair(startup[:16], session_id=12345), mode='a')
        self.collect()
        self.assert_codex_child_attribution(False)

        def poll(call, process, stdout, started, ended, **status):
            script = f'text(await tools.write_stdin({{session_id:{process},chars:"",yield_time_ms:1000}}))'
            return self.native_exec_pair(call, script, stdout, started, ended, **status)

        self.write(path, poll('unrelated', 43210, self.thread(), '2026-11-20T02:02:00Z',
                              '2026-11-20T02:03:00Z', exit_code=0), mode='a')
        self.write(path, poll('middle', 12345, startup[16:30], '2026-11-20T02:04:00Z',
                              '2026-11-20T02:05:00Z', session_id=12345), mode='a')
        self.collect()
        self.assert_codex_child_attribution(False)
        self.write(path, poll('final', 12345, startup[30:], '2026-11-20T02:06:00Z',
                              '2026-11-20T02:07:00Z', exit_code=0), mode='a')
        self.collect()
        self.assert_codex_child_attribution(True)
        [launch] = native_launches(path, {'node': 'ownermac'})
        self.assertEqual(launch['context']['child_scope_ref'], session('codex', CHILD))
        self.assertEqual(launch['started_at'], '2026-11-20T02:00:00Z')
        self.assertEqual(len(launch['evidence']), 6)

    def native_function_pair(self, call, name, args, stdout, started, ended, process=None):
        status = (f'Process running with session ID {process}' if process is not None
                  else 'Process exited with code 0')
        output = (f'Chunk ID: {call}\nWall time: 0.1 seconds\n{status}\n'
                  f'Original token count: {len(stdout)}\nOutput:\n{stdout}')
        return [
            {'type': 'response_item', 'timestamp': started,
             'payload': {'type': 'function_call', 'name': name, 'call_id': call,
                         'arguments': json.dumps(args)}},
            {'type': 'response_item', 'timestamp': ended,
             'payload': {'type': 'function_call_output', 'call_id': call, 'output': output}},
        ]

    def test_codex_native_exec_startup_split_across_native_poll(self):
        path = self.codex_tool_rollout()
        startup = self.thread() + '\n'

        def poll(call, process, stdout, started, ended, running=None):
            return self.native_function_pair(call, 'write_stdin', {'session_id': process, 'chars': '',
                                                                   'yield_time_ms': 1000},
                                             stdout, started, ended, running)

        self.write(path, self.native_function_pair('launch', 'exec_command', {'cmd': 'codex exec --json task'},
                                                   startup[:16], '2026-11-20T02:00:00Z',
                                                   '2026-11-20T02:01:00Z', 12345), mode='a')
        self.collect()
        self.assert_codex_child_attribution(False)
        # A poll on another process carries the rest of the line but must not join.
        self.write(path, poll('other', 43210, startup[16:], '2026-11-20T02:02:00Z', '2026-11-20T02:03:00Z'),
                   mode='a')
        self.collect()
        self.assert_codex_child_attribution(False)
        self.write(path, poll('middle', 12345, startup[16:30], '2026-11-20T02:04:00Z',
                              '2026-11-20T02:05:00Z', 12345), mode='a')
        self.write(path, poll('final', 12345, startup[30:], '2026-11-20T02:06:00Z', '2026-11-20T02:07:00Z'),
                   mode='a')
        self.collect()
        self.assert_codex_child_attribution(True)
        [launch] = native_launches(path, {'node': 'ownermac'})
        self.assertEqual(launch['context']['child_scope_ref'], session('codex', CHILD))
        self.assertEqual(launch['started_at'], '2026-11-20T02:00:00Z')
        self.assertEqual(len(launch['evidence']), 6)

    def test_codex_native_poll_on_another_process_does_not_contribute(self):
        path = self.codex_tool_rollout()
        startup = self.thread() + '\n'
        self.write(path, self.native_function_pair('launch', 'exec_command', {'cmd': 'codex exec --json task'},
                                                   startup[:16], '2026-11-20T02:00:00Z',
                                                   '2026-11-20T02:01:00Z', 12345), mode='a')
        self.write(path, self.native_function_pair('other', 'write_stdin', {'session_id': 43210, 'chars': ''},
                                                   startup[16:], '2026-11-20T02:02:00Z',
                                                   '2026-11-20T02:03:00Z'), mode='a')
        self.collect()
        self.assert_codex_child_attribution(False)
        self.assertEqual(native_launches(path, {'node': 'ownermac'}), [])

    def test_codex_literal_const_form_without_trailing_semicolon_spans_polls(self):
        path = self.codex_tool_rollout()
        for end in ('', ';'):
            with self.subTest(end=end):
                startup = self.thread() + '\n'
                launch = ('const r = await tools.exec_command({cmd:' + json.dumps('codex exec --json task')
                          + '}); text(r)' + end)
                poll = 'const r = await tools.write_stdin({session_id:12345,chars:""}); text(r)' + end
                self.write(path, self.native_exec_pair('launch', launch, startup[:16], '2026-11-20T02:00:00Z',
                                                       '2026-11-20T02:01:00Z', session_id=12345), mode='a')
                self.collect()
                self.assert_codex_child_attribution(False)
                self.write(path, self.native_exec_pair('final', poll, startup[16:], '2026-11-20T02:02:00Z',
                                                       '2026-11-20T02:03:00Z', exit_code=0), mode='a')
                self.collect()
                self.assert_codex_child_attribution(True)
                self.write(path, [{'type': 'session_meta', 'payload': {'id': PARENT}}])
                self.collect()
                self.assert_codex_child_attribution(False)

    def test_codex_upgrade_replays_previously_unrecognized_running_receipt(self):
        path = self.codex_tool_rollout()
        self.write(path, self.codex_exec_pair(self.thread(), session_id=12345), mode='a')
        with patch.object(extract_codex.Extractor, 'PARSER_VERSION', 6), \
                patch.object(extract_codex.Subcalls, 'codex', return_value=[]):
            self.collect()
        self.assert_codex_child_attribution(False)
        self.collect()
        self.assert_codex_child_attribution(True)

    def test_codex_exec_validates_and_strips_only_declared_git_pre_steps(self):
        path = self.codex_tool_rollout()
        short, full = 'abcdef0', 'abcdef0' + '1' * 33
        native_startup = self.thread() + '\n'
        cases = [
            ('git log -1 --format=%h && git log -1 --format=%h', f'{short}\n{full}\n', True),
            ('git log -1 --format=%h && git rev-parse HEAD', f'{short}\n{full}\n', True),
            ('git rev-parse --verify HEAD', f'{full}\n', True),
            ('git rev-parse --short HEAD', f'{short}\n', True),
            ('git status --porcelain && git rev-parse HEAD', f' M file.txt\n?? untracked\n{full}\n', True),
            ('git status --porcelain=v1', '', True),
            ('git rev-parse HEAD', f'{short}\n', False),
            ('git rev-parse HEAD', 'arbitrary output\n', False),
            ('git rev-parse HEAD', f'{full}\n{full}\n', False),
            ('git rev-parse HEAD', '', False),
            ('git rev-parse --sq HEAD', f'{full}\n', False),
            ('git log -1 --format=%B', '', False),
            ('git status --porcelain', 'arbitrary output\n', False),
            ('git status --porcelain --branch', '', False),
        ]
        for prefix, stdout, linked in cases:
            with self.subTest(prefix=prefix, stdout=stdout):
                command = f'cd /tmp && {prefix} && codex exec --json task'
                self.write(path, self.codex_exec_pair(stdout + native_startup, command, exit_code=0), mode='a')
                self.collect()
                self.assert_codex_child_attribution(linked)
                self.write(path, [{'type': 'session_meta', 'payload': {'id': PARENT}}])
                self.collect()

    def test_nested_result_uses_unique_chain_and_keeps_own_wi(self):
        grandchild = '01a23e29-3333-7000-8000-000000000003'
        self.write(self.cc / 'project' / f'{PARENT}.jsonl', self.cc_pair(self.thread()))
        path = self.codex / f'rollout-{CHILD}.jsonl'
        self.write(path, [
            {'type': 'session_meta', 'payload': {'id': CHILD}},
            {'type': 'response_item', 'timestamp': '2026-11-20T03:40:00Z',
             'payload': {'type': 'function_call', 'call_id': 'call1', 'name': 'exec_command',
                         'arguments': json.dumps({'cmd': 'codex exec --json task'})}},
            {'type': 'response_item', 'timestamp': '2026-11-20T03:50:00Z',
             'payload': {'type': 'function_call_output', 'call_id': 'call1',
                         'output': 'Chunk ID: fixture\nWall time: 0.1 seconds\n'
                                   'Process exited with code 0\nFinal output:\n' + self.thread(grandchild)}},
        ])
        self.usage()
        self.usage(grandchild, 'grandchild', at='2026-11-20T03:55:00.000Z')
        self.collect()
        self.assertEqual((self.f.one('grandchild')['wi'], self.f.one('grandchild')['agent']), (A, 'marsh'))
        self.f.evidence('own', C, sid=CHILD, runtime='codex', at='2026-11-20T02:30:00.000Z')
        self.assertEqual(self.f.one('child')['wi'], C)
        self.assertEqual(self.f.one('grandchild')['wi'], C)


if __name__ == '__main__':
    unittest.main()
