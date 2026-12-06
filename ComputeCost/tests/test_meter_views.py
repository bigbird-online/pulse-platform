"""合同第 4 节：归属与计价视图 v_usage / v_event。夹具按第 1 节 DDL 直接灌数。"""
from __future__ import annotations

from datetime import date
from itertools import combinations
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'ComputeCost'))

from pulse_meter import outcomes, publish, schema_sql, store  # noqa: E402
from pulse_compute_cost.receipts import reference  # noqa: E402

DAY = '2026-11-20'
AT = DAY + 'T04:00:00.000Z'
OPUS = 'claude-opus-5-5'
OPUS_KEY = 'anthropic/claude-opus-5.5'
# 1e-12 美元/Token：输入 4e-6，缓存读 2e-7，缓存写 5e-6，输出 2e-5。
OPUS_RATES = (4_000_000, 200_000, 5_000_000, 20_000_000)
WI_X = 'wi_20261121_007'


def session(runtime: str, sid: str) -> str:
    return reference('native_session', [runtime, sid])


class Fixture:
    """一个按 schema.sql 建好的汇总库，行直接 INSERT（不依赖线①的写入代码）。"""

    def __init__(self, root: Path):
        self.path = root / 'central.sqlite'
        db = sqlite3.connect(self.path)
        db.executescript(schema_sql())
        db.executemany('INSERT INTO meta(key, value) VALUES(?, ?)',
                       [('schema_version', '1'), ('db_epoch', 'e'), ('next_seq', '1')])
        db.commit()
        db.close()
        self.seq = 0
        self.prices(OPUS_KEY, '2026-11-01', OPUS_RATES)

    def inventory(self, *wis: str, read: bool = True):
        """内核 WI 清单：wis 加入清单；read=True 记清单取自一份完整导出（read=False 且无 wis 即从未读到）。
        claim/launch 默认把所用编号列入。"""
        db = sqlite3.connect(self.path)
        db.executescript(outcomes.DDL)
        if read:
            db.execute("INSERT OR IGNORE INTO wi_items_basis VALUES('harness_core', 'sha', 'sha', ?)", (AT,))
        db.executemany('INSERT OR IGNORE INTO wi_items VALUES(?)', [(w,) for w in wis])
        db.commit()
        db.close()

    def _listed(self, wi, listed: bool):
        if listed and isinstance(wi, str) and wi.startswith('wi_'):
            self.inventory(wi)

    def _insert(self, table: str, row: dict) -> None:
        self.seq += 1
        row = {**row, 'change_seq': self.seq}
        db = sqlite3.connect(self.path)
        db.execute(f"INSERT INTO {table}({', '.join(row)}) VALUES({', '.join('?' * len(row))})", list(row.values()))
        db.execute("UPDATE meta SET value=? WHERE key='next_seq'", (str(self.seq + 1),))
        db.commit()
        db.close()

    def usage(self, event_id: str, *, runtime='cc', sid='s1', node='ownermac', source='native',
              granularity='request', agent_id='', turn_id='t1', at=AT, model=OPUS, cwd='/x',
              tokens=(100, 1000, 10, 50), request_id='', final=1) -> dict:
        row = {'node': node, 'runtime': runtime, 'event_id': event_id, 'request_id': request_id, 'source': source,
               'granularity': granularity, 'session_id': sid if source == 'native' else '',
               'session_ref': session(runtime, sid), 'agent_id': agent_id, 'turn_id': turn_id,
               'occurred_at': at, 'model': model, 'cwd': cwd, 'input_uncached': tokens[0], 'cache_read': tokens[1],
               'cache_write': tokens[2], 'output': tokens[3], 'final': final}
        self._insert('usage_events', row)
        return row

    def claim(self, claim_id: str, wi: str, *, scope='turn', sid='s1', runtime='cc', turn_id='t1', agent_id='',
              status='accepted', at=AT, listed=True):
        self._listed(wi, listed)
        self._insert('wi_claims', {'node': 'ownermac', 'runtime': runtime, 'claim_id': claim_id, 'scope': scope,
                                   'session_ref': session(runtime, sid), 'turn_id': turn_id, 'agent_id': agent_id,
                                   'wi': wi, 'status': status, 'occurred_at': at})

    def evidence(self, record_id: str, wi: str | None, *, tool='declare', sid='s1', runtime='cc', agent_id='',
                 at=AT, until=None, ok=True, node='ownermac', listed=True, action='', request_id=''):
        """一条 pulse_wi_evidence/v1 记录（声明服务或 CC hook 写下）：调用区间 [at, until]。
        action 为空即旧 hook 或声明服务的记录；新版 hook 记 action 与 execute 发出的 request_id。"""
        self._listed(wi, listed)
        self._insert('wi_evidence', {'node': node, 'runtime': runtime, 'record_id': record_id,
                                     'session_ref': session(runtime, sid), 'agent_id': agent_id, 'call_id': record_id,
                                     'tool': tool, 'wi': wi or '', 'started_at': at, 'ended_at': until or at,
                                     'ok': 1 if ok else 0, 'action': action, 'request_id': request_id})

    def hook_deployed(self, at: str, node='ownermac'):
        """节点记下、随批头上送的新版 hook 部署边界（汇总库 meta hook_deployed_at:<节点>）。"""
        db = sqlite3.connect(self.path)
        db.execute('INSERT INTO meta(key, value) VALUES(?, ?)', (f'{store.HOOK_DEPLOYED}:{node}', at))
        db.commit()
        db.close()

    def launch(self, receipt_id: str, kind: str, *, at=AT, sid=None, runtime='cc', listed=True, **fields):
        self._listed(fields.get('wi'), listed)
        row = {'node': 'ownermac', 'receipt_id': receipt_id, 'kind': kind, 'occurred_at': at,
               'session_ref': session(runtime, sid) if sid else None, **fields}
        self._insert('launch_receipts', row)

    def workspace(self, root: str, agent: str, node='ownermac'):
        self._insert('workspaces', {'node': node, 'workspace_root': root, 'agent': agent})

    def parent(self, child: str, parent: str):
        """内核导出的父 WI（items[].parent）。"""
        db = sqlite3.connect(self.path)
        db.executescript(outcomes.DDL)
        db.execute('INSERT OR REPLACE INTO wi_parents VALUES(?, ?)', (child, parent))
        db.commit()
        db.close()

    def session_write(self, sid: str, wi: str, at: str, *, actor='pulse', surface='surface_v1_local_macos',
                      request_id=None, submitted_via=None):
        """内核导出的一次会话写入；request_id、submitted_via 为 None 即旧导出没有这两项（或不是 Relay Host 提交的）。"""
        self._listed(wi, True)
        db = sqlite3.connect(self.path)
        db.executescript(outcomes.DDL)
        db.execute('INSERT INTO wi_session_writes(session_key, at, work_item_id, actor, request_id, submitted_via)'
                   ' VALUES(?,?,?,?,?,?)',
                   (outcomes.session_key('ns', actor, sid, surface), at, wi, actor, request_id, submitted_via))
        known = db.execute("SELECT value FROM wi_export_identity WHERE key='actors'").fetchone()
        actors = sorted(set(json.loads(known[0]) if known else []) | {actor})
        for key, value in (('namespace', 'ns'), ('surfaces', json.dumps([surface])), ('actors', json.dumps(actors))):
            db.execute('INSERT OR REPLACE INTO wi_export_identity VALUES(?, ?)', (key, value))
        db.commit()
        db.close()

    def prices(self, key: str, effective: str, rates: tuple[int, int, int, int]):
        db = sqlite3.connect(self.path)
        db.execute('INSERT INTO prices VALUES(?,?,?,?,?,?,?)', (key, effective, *rates, 'c' * 64))
        db.commit()
        db.close()

    def events(self, start=date(2026, 11, 1), end=date(2026, 12, 1)) -> list[dict]:
        conn = publish.connect(self.path)
        try:
            return publish.events(conn, start, end)
        finally:
            conn.close()

    def one(self, event_id: str) -> dict:
        found = [e for e in self.events() if e['event_id'] == event_id]
        assert len(found) == 1, found
        return found[0]


class ViewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.f = Fixture(Path(self.tmp.name))

    # Agent 四级
    def test_agent_levels(self):
        f = self.f
        f.workspace('/w/hestia', 'hestia')
        f.workspace('/w/hestia/deep_1', 'vigil')  # 最长前缀胜
        f.workspace('/w/a_b', 'aki')               # 下划线不是通配
        f.usage('e1', cwd='/w/hestia/src')
        f.usage('e2', cwd='/w/hestia/deep_1/x')
        f.usage('e3', cwd='/w/aXb')
        f.usage('e4', cwd='/u/.local/state/agent-harness/workspaces/org/PULSE/wi_20261121_413/pulse/sub')
        f.usage('e5', cwd='/u/.local/state/agent-harness/workspaces/org/PULSE/wi_20261121_413/workspace.op_1.0',
                sid='s5')
        f.launch('x5', 'execution', at='2026-11-20T03:00:00.000Z', agent='marsh', attempt_ref='a5')
        f.launch('b5', 'session_binding', sid='s5', attempt_ref='a5')
        f.usage('e6', cwd=None, sid='s6')
        f.usage('e7', cwd='/w/hestia', node='oracle-node-1', sid='s7')  # 本节点没登记：取别的节点一致的登记
        agents = {e['event_id']: e['agent'] for e in f.events()}
        self.assertEqual(agents, {'e1': 'hestia', 'e2': 'vigil', 'e3': 'unassigned', 'e4': 'pulse',
                                  'e5': 'marsh', 'e6': 'unassigned', 'e7': 'hestia'})

    def owner(self, wi: str, agent: str):
        db = sqlite3.connect(self.f.path)
        db.executescript(outcomes.DDL)
        db.execute('INSERT OR REPLACE INTO wi_owners VALUES(?, ?)', (wi, agent))
        db.commit()
        db.close()

    def test_agent_from_wi_owner_when_nothing_else_names_it(self):
        f = self.f
        self.owner('wi_20261023_675', 'amanda')
        self.owner('wi_20261121_001', 'emi')
        managed = '/u/.local/state/agent-harness/workspaces/org/CollaborateWithAI/wi_20261023_675/workspace.op_9.0'
        f.usage('ws', cwd=managed + '/sub', sid='m1', turn_id='')          # 受管工作区：该 WI 的 owner
        f.claim('c', 'wi_20261121_001', sid='t1', runtime='codex', turn_id='x')
        f.usage('tmp', cwd='/tmp/backfill/K1/out', sid='t1', runtime='codex', turn_id='x')  # 已归 WI：取其 owner
        f.usage('none', cwd='/tmp/x', sid='n1', turn_id='')                 # 都没有：未识别
        f.launch('x9', 'execution', sid='m2', agent='pulse', at='2026-11-20T01:00:00.000Z')
        f.usage('exec', cwd=managed, sid='m2', turn_id='')                  # 启动记录的执行者优先于 owner
        agents = {e['event_id']: e['agent'] for e in f.events()}
        self.assertEqual(agents, {'ws': 'amanda', 'tmp': 'emi', 'none': 'unassigned', 'exec': 'pulse'})

    def test_agent_from_workspace_registered_on_another_node(self):
        f = self.f
        f.workspace('/Users/owner/Coevolution/PARA/aki-space', 'aki', node='ownermac')
        f.workspace('/w/shared', 'emi', node='ownermac')
        f.workspace('/w/shared', 'ken', node='oracle-node-1')                 # 两节点登记不一致：不取
        f.usage('t1', node='tcloud', sid='t1', cwd='/Users/owner/Coevolution/PARA/aki-space/x', turn_id='')
        f.usage('t2', node='tcloud', sid='t2', cwd='/w/shared', turn_id='')
        # 执行回执归 Pulse、外节点同前缀登记归 Aki：仍是 Pulse（启动记录优先于跨节点登记）
        f.launch('x3', 'execution', sid='t3', agent='pulse', at='2026-11-20T01:00:00.000Z')
        f.usage('t3', node='tcloud', sid='t3', cwd='/Users/owner/Coevolution/PARA/aki-space', turn_id='')
        # 本节点有自己的登记时，不借别的节点的登记
        f.workspace('/srv/other', 'vigil', node='oracle-node-1')
        f.usage('t4', node='oracle-node-1', sid='t4', cwd='/Users/owner/Coevolution/PARA/aki-space', turn_id='')
        agents = {e['event_id']: e['agent'] for e in f.events()}
        self.assertEqual(agents, {'t1': 'aki', 't2': 'unassigned', 't3': 'pulse', 't4': 'unassigned'})

    def test_cross_node_registrations_must_agree_per_node(self):
        """A 的 /shared/project→pulse、B 的 /shared→hestia、C 无登记：C 上 /shared/project/dir 不取（两节点各自最长匹配不一致）。"""
        f = self.f
        f.workspace('/shared/project', 'pulse', node='node-a')
        f.workspace('/shared', 'hestia', node='node-b')
        f.workspace('/solo', 'emi', node='node-a')
        f.usage('c1', node='node-c', sid='c1', cwd='/shared/project/dir', turn_id='')
        f.usage('c2', node='node-c', sid='c2', cwd='/solo/x', turn_id='')          # 只有 A 登记：取 A 的
        f.usage('c3', node='node-c', sid='c3', cwd='/shared/other', turn_id='')    # 只有 B 匹配：取 B 的
        agents = {e['event_id']: e['agent'] for e in f.events()}
        self.assertEqual(agents, {'c1': 'unassigned', 'c2': 'emi', 'c3': 'hestia'})

    def test_agent_from_scheduled_job_launch(self):
        f = self.f
        f.launch('j1', 'scheduled_session', sid='cron1', job_id='aki-19dad28dcce', agent='aki',
                 at='2026-11-20T01:00:00.000Z')
        f.usage('c1', sid='cron1', runtime='cc', cwd='/home/pulse/Coevolution/PARA', turn_id='')
        e = f.one('c1')
        self.assertEqual((e['agent'], e['wi']), ('aki', 'cron:aki-19dad28dcce'))

    def test_agent_from_execution_not_later_than_event(self):
        f = self.f
        f.launch('x1', 'execution', at='2026-11-20T05:00:00.000Z', agent='late', attempt_ref='a1')
        f.launch('b1', 'session_binding', sid='s1', attempt_ref='a1')
        f.launch('x0', 'execution', at='2026-11-20T01:00:00.000Z', agent='early', sid='s1')
        f.usage('e1')
        self.assertEqual(f.one('e1')['agent'], 'early')

    # WI：按会话归属（大鸟 11-29 定）
    def test_usage_follows_the_wi_switch_points(self):
        """会话里的用量归当时在办的 WI，直到另一个 WI 的证据出现才从该时刻起切换；第一条证据之前的用量归第一个 WI；
        声明 none 不切换，也不单成一类；只声明过 none 的会话记未声明 WI。"""
        f = self.f
        f.claim('c0', 'none', turn_id='h1', at='2026-11-20T01:00:00.000Z')
        f.claim('c1', 'wi_20261121_001', turn_id='h2', at='2026-11-20T02:00:00.000Z')
        f.claim('c2', 'none', turn_id='h3', at='2026-11-20T03:00:00.000Z')
        f.claim('c3', 'wi_20261121_002', turn_id='h4', at='2026-11-20T05:00:00.000Z')
        f.usage('before', turn_id='h1', at='2026-11-20T00:59:00.000Z')
        f.usage('h2', turn_id='h2', at='2026-11-20T02:10:00.000Z')
        f.usage('h3', turn_id='h3', at='2026-11-20T03:10:00.000Z')
        f.usage('h4', turn_id='h3', at='2026-11-20T05:00:00.000Z')      # 切换时刻起归新 WI，不看回合
        f.claim('n', 'none', sid='s2', turn_id='x')
        f.usage('none', sid='s2', turn_id='y')
        f.usage('bare', sid='s3', turn_id='y')
        rows = {e['event_id']: (e['wi'], e['wi_source'], e['state'], e['unlinked_reason']) for e in f.events()}
        one, two = ('wi_20261121_001', 'declared', 'known', None), ('wi_20261121_002', 'declared', 'known', None)
        undeclared = ('undeclared', 'undeclared', 'undeclared', 'session_undeclared')
        self.assertEqual(rows, {'before': one, 'h2': one, 'h3': one, 'h4': two, 'none': undeclared, 'bare': undeclared})

    def test_subagent_marker_names_its_own_wi(self):
        """子代理首行 [WI: x]（或 Codex 子线程自己的声明）只管该子代理：是该子代理线程的切换点，取用量时刻及之前
        最近的一个，早于第一个的取第一个；没有标记的子代理随会话；标记的 WI 不在清单里记未关联；
        子代理声明 none 不算标记。"""
        f = self.f
        f.claim('m1', 'wi_20261121_413', scope='subagent', agent_id='ag1', turn_id='', at='2026-11-20T01:00:00.000Z')
        f.claim('m2', 'wi_20261121_414', scope='subagent', agent_id='ag1', turn_id='', at='2026-11-20T05:00:00.000Z')
        f.claim('mx', 'WI675', scope='subagent', agent_id='ag3', turn_id='', listed=False)
        f.claim('mn', 'none', scope='subagent', agent_id='ag4', turn_id='')
        f.claim('t', 'wi_20261121_001')
        f.usage('ag1_early', agent_id='ag1', at='2026-11-20T00:30:00.000Z')
        f.usage('ag1_late', agent_id='ag1', at='2026-11-20T05:30:00.000Z')
        f.usage('ag1', agent_id='ag1')
        f.usage('ag2', agent_id='ag2')
        f.usage('ag3', agent_id='ag3')
        f.usage('ag4', agent_id='ag4')
        f.usage('main')
        rows = {e['event_id']: (e['wi'], e['wi_source'], e['unlinked_reason']) for e in f.events()}
        self.assertEqual(rows, {'ag1': ('wi_20261121_413', 'declared', None),
                                'ag1_early': ('wi_20261121_413', 'declared', None),
                                'ag1_late': ('wi_20261121_414', 'declared', None),
                                'ag2': ('wi_20261121_001', 'declared', None),
                                'ag3': ('unassigned', 'unattributed', 'declared_wi_unknown'),
                                'ag4': ('wi_20261121_001', 'declared', None),
                                'main': ('wi_20261121_001', 'declared', None)})

    def test_every_kind_of_session_evidence(self):
        """会话的 WI 证据：声明、启动记录（Host 派发或定时任务配置的 WI）、会话写入补充、受管 WI 工作区路径
        （agent-harness 与内核 scl-core 两种布局，Oracle、ownermac 同一布局）。路径里的 WI 不在清单、
        只到分组目录或缺 workspace. 段的都不算。"""
        f = self.f
        wi = 'wi_20261127_089'
        f.inventory(wi)
        f.launch('x', 'execution', sid='l1', wi=wi, at='2026-11-20T09:00:00.000Z')      # 晚于用量也算：会话级
        f.usage('launch', sid='l1')
        f.launch('j', 'scheduled_session', sid='l2', job_id='nightly', wi=wi)
        f.usage('job_wi', sid='l2')
        f.session_write('h1', wi, '2026-11-20T09:00:00.000Z')
        f.usage('holder', sid='h1')
        kernel = '/.local/share/pulse/tools/scl-core/workspaces/pulse-service-endpoints/'
        f.claim('rn', 'none', sid='w1', runtime='codex')                               # 核验分身声明 none
        f.usage('oracle', sid='w1', runtime='codex', cwd='/home/pulse' + kernel + wi + '/workspace.op_10c4.0/ComputeCost')
        f.usage('mac', sid='w2', cwd='/Users/owner' + kernel + wi + '/workspace.op_77.1')
        f.usage('harness', sid='w3', cwd='/u/.local/state/agent-harness/workspaces/org/PULSE/' + wi + '/workspace.op_1.0')
        f.usage('group', sid='w4', cwd='/home/pulse' + kernel + wi)
        f.usage('bare', sid='w5', cwd='/home/pulse' + kernel + wi + '/notes')
        f.usage('unlisted', sid='w6', cwd='/home/pulse' + kernel + 'wi_20261130_999/workspace.op_1.0')
        rows = {e['event_id']: (e['wi'], e['wi_source']) for e in f.events()}
        self.assertEqual(rows, {'launch': (wi, 'launch'), 'job_wi': (wi, 'launch'),
                                'holder': (wi, 'holder_supplement'), 'oracle': (wi, 'workspace'),
                                'mac': (wi, 'workspace'), 'harness': (wi, 'workspace'),
                                'group': ('undeclared', 'undeclared'), 'bare': ('undeclared', 'undeclared'),
                                'unlisted': ('undeclared', 'undeclared')})
        self.assertIsNone(publish.cwd_wi('/home/pulse/scl-core/workspaces/g/' + wi + '/workspace.op_1.0'))

    def test_every_kind_of_evidence_is_a_switch_point(self):
        """声明、启动记录、本会话对内核的写入都是切换点，父子 WI 之间也照切换点分段；工作目录不是切换点
        （主线程、子代理进出受管工作区都不切换）；同一时刻依声明、启动记录、写入再依编号。"""
        f = self.f
        parent, child, other = 'wi_20261121_001', 'wi_20261121_002', 'wi_20261121_003'
        f.inventory(parent, child, other)
        ws = '/u/.local/state/agent-harness/workspaces/org/PULSE/'
        f.claim('a', parent, at='2026-11-20T01:00:00.000Z')
        f.session_write('s1', child, '2026-11-20T02:00:00.000Z')
        f.launch('x', 'execution', sid='s1', wi=other, at='2026-11-20T03:00:00.000Z')
        f.usage('a1', at='2026-11-20T01:30:00.000Z')
        f.usage('h1', at='2026-11-20T02:30:00.000Z')
        f.usage('l1', at='2026-11-20T03:30:00.000Z')
        f.usage('sub', agent_id='ag', at='2026-11-20T03:40:00.000Z', cwd=ws + parent + '/workspace.op_1.0')
        f.usage('w1', at='2026-11-20T04:00:00.000Z', cwd=ws + child + '/workspace.op_2.0')
        f.usage('w2', at='2026-11-20T04:10:00.000Z', cwd='/tmp')
        f.claim('t1', other, sid='tie', at='2026-11-20T01:00:00.000Z')
        f.session_write('tie', parent, '2026-11-20T01:00:00.000Z')
        f.usage('tie', sid='tie', at='2026-11-20T03:00:00.000Z')
        rows = {e['event_id']: (e['wi'], e['wi_source']) for e in f.events()}
        self.assertEqual(rows, {'a1': (parent, 'declared'), 'h1': (child, 'holder_supplement'),
                                'l1': (other, 'launch'), 'sub': (other, 'launch'),
                                'w1': (other, 'launch'), 'w2': (other, 'launch'), 'tie': (other, 'declared')})

    def test_a_subagents_own_declaration_does_not_switch_the_session(self):
        """CC 子代理自己调用声明工具（记 scope=turn、agent_id 非空）不改变主会话归属：主线程声明 A，子代理在 h1
        声明 B，主线程在 h2 的用量仍归 A；没有标记的子代理随会话。"""
        f = self.f
        a, b = 'wi_20261121_001', 'wi_20261121_002'
        f.claim('main', a, turn_id='h1', at='2026-11-20T01:00:00.000Z')
        f.claim('sub', b, turn_id='h1', agent_id='ag', at='2026-11-20T02:00:00.000Z')
        f.usage('h2', turn_id='h2', at='2026-11-20T03:00:00.000Z')
        f.usage('ag', turn_id='h1', agent_id='ag', at='2026-11-20T03:00:00.000Z')
        f.claim('only', b, sid='s2', agent_id='ag', at='2026-11-20T02:00:00.000Z')
        f.usage('s2', sid='s2', at='2026-11-20T03:00:00.000Z')
        rows = {e['event_id']: e['wi'] for e in f.events()}
        self.assertEqual(rows, {'h2': a, 'ag': a, 's2': 'undeclared'})

    def test_workspace_is_only_a_whole_session_fallback(self):
        """回归（cwd 先后）：工作目录不再是切换点，只在会话没有任何其他证据、且全部非空工作目录都在同一个
        受管 WI 工作区时整会话兜底。缺工作目录（NULL 或空串）的行、被去重的 Host 行不影响；有声明的会话不看工作目录。"""
        f = self.f
        a, b = 'wi_20261121_001', 'wi_20261121_002'
        f.inventory(a, b)
        ws = '/u/.local/state/agent-harness/workspaces/org/PULSE/'
        f.usage('a1', sid='s1', at='2026-11-20T01:00:00.000Z', cwd=ws + a + '/workspace.op_1.0')
        f.claim('c', b, sid='s1', at='2026-11-20T02:00:00.000Z')
        f.usage('gap', sid='s1', at='2026-11-20T03:00:00.000Z', cwd=None)
        f.usage('a2', sid='s1', at='2026-11-20T04:00:00.000Z', cwd=ws + a + '/workspace.op_1.0')
        f.usage('only', sid='s2', at='2026-11-20T01:00:00.000Z', cwd=ws + a + '/workspace.op_1.0/ComputeCost')
        f.usage('null', sid='s2', at='2026-11-20T02:00:00.000Z', cwd=None)
        f.usage('empty', sid='s2', at='2026-11-20T02:10:00.000Z', cwd='')
        f.usage('host', sid='s2', source='host', granularity='turn', at='2026-11-20T02:30:00.000Z', cwd=None,
                model='claude-haiku-4-5')
        f.usage('mixed_a', sid='s3', cwd=ws + a + '/workspace.op_1.0')
        f.usage('mixed_b', sid='s3', at='2026-11-20T05:00:00.000Z', cwd=ws + b + '/workspace.op_2.0')
        f.usage('outside_a', sid='s4', cwd=ws + a + '/workspace.op_1.0')
        f.usage('outside', sid='s4', at='2026-11-20T05:00:00.000Z', cwd='/tmp')
        rows = {e['event_id']: (e['wi'], e['wi_source']) for e in f.events()}
        self.assertEqual(rows, {'a1': (b, 'declared'), 'gap': (b, 'declared'), 'a2': (b, 'declared'),
                                'only': (a, 'workspace'), 'null': (a, 'workspace'), 'empty': (a, 'workspace'),
                                'host': (a, 'workspace'),
                                'mixed_a': ('undeclared', 'undeclared'), 'mixed_b': ('undeclared', 'undeclared'),
                                'outside_a': ('undeclared', 'undeclared'), 'outside': ('undeclared', 'undeclared')})

    def test_unusable_evidence_is_unassigned(self):
        """未关联只留给证据本身不可用：声明的 WI 写法不合或不在清单、启动记录的 WI 不在清单、声明待确认。
        同一会话另有可用的 WI 时取可用的；服务拒绝的声明不算证据。"""
        f = self.f
        f.claim('c1', 'WI675', sid='s1')
        f.usage('short', sid='s1')
        f.claim('c2', 'invalid', sid='s2', at='2026-11-20T01:00:00.000Z')
        f.claim('c3', 'wi_20261015_769', sid='s2', at='2026-11-20T02:00:00.000Z')
        f.usage('retry', sid='s2')
        f.launch('x', 'execution', sid='s3', wi='wi_20261130_999', listed=False)
        f.usage('launch', sid='s3')
        f.claim('p', 'wi_20261121_001', sid='s4', status='pending')
        f.usage('pending', sid='s4')
        f.claim('r', 'wi_20261121_001', sid='s5', status='rejected')
        f.usage('rejected', sid='s5')
        f.claim('c6', 'WI675', sid='s6')
        f.claim('c7', 'none', sid='s6')
        f.usage('short_none', sid='s6')
        rows = {e['event_id']: (e['wi'], e['unlinked_reason']) for e in f.events()}
        self.assertEqual(rows, {'short': ('unassigned', 'declared_wi_unknown'), 'retry': ('wi_20261015_769', None),
                                'launch': ('unassigned', 'launch_wi_unknown'),
                                'pending': ('unassigned', 'declaration_pending'),
                                'rejected': ('undeclared', 'session_undeclared'),
                                'short_none': ('unassigned', 'declared_wi_unknown')})

    def test_kernel_writes_outside_the_inventory_are_unassigned_not_undeclared(self):
        """回归：会话只有内核写入、写入的 WI 不在可用清单（未列出、清单读到为空）时记未关联并写明原因，
        不落成未声明；按 request_id 接到子代理调用的写入不算主线程的。"""
        cases = {'unlisted': ('holder_wi_unknown', ('wi_20261121_001',)), 'empty': ('wi_inventory_empty', ())}
        for name, (reason, listed) in cases.items():
            with self.subTest(name):
                (Path(self.tmp.name) / name).mkdir()
                f = Fixture(Path(self.tmp.name) / name)
                f.inventory(*listed)
                db = sqlite3.connect(f.path)
                db.executescript(outcomes.DDL)
                key = outcomes.session_key('ns', 'pulse', 'h1', 'surface_v1_local_macos')
                db.execute('INSERT INTO wi_session_writes(session_key, at, work_item_id, actor) VALUES(?,?,?,?)',
                           (key, AT, 'wi_20261130_999', 'pulse'))
                key2 = outcomes.session_key('ns', 'pulse', 'h2', 'surface_v1_local_macos')
                db.execute('INSERT INTO wi_session_writes(session_key, at, work_item_id, actor, request_id)'
                           ' VALUES(?,?,?,?,?)', (key2, AT, 'wi_20261130_999', 'pulse', 'tool.sub'))
                for k, v in (('namespace', 'ns'), ('surfaces', '["surface_v1_local_macos"]'), ('actors', '["pulse"]')):
                    db.execute('INSERT OR REPLACE INTO wi_export_identity VALUES(?, ?)', (k, v))
                db.commit()
                db.close()
                f.evidence('sub', 'wi_20261130_999', tool='work_item', sid='h2', agent_id='ag', listed=False,
                           at='2026-11-20T03:59:00.000Z', until='2026-11-20T04:01:00.000Z',
                           action='execute', request_id='tool.sub')
                f.usage('e1', sid='h1')
                f.usage('e2', sid='h2')
                rows = {e['event_id']: (e['wi'], e['unlinked_reason']) for e in f.events()}
                self.assertEqual(rows, {'e1': ('unassigned', reason), 'e2': ('undeclared', 'session_undeclared')})

    def test_wi_keys_need_kernel_membership_in_every_inventory_state(self):
        """清单从未读到、读到但为空、读到而未列出：三种状态都不发布该编号，原因分别写明。"""
        cases = {'unavailable': ('wi_inventory_unavailable', False, ()),
                 'empty': ('wi_inventory_empty', True, ()),
                 'unlisted': ('declared_wi_unknown', True, ('wi_20261121_001',))}
        for name, (reason, read, listed) in cases.items():
            with self.subTest(name):
                (Path(self.tmp.name) / name).mkdir()
                f = Fixture(Path(self.tmp.name) / name)
                f.inventory(*listed, read=read)
                f.claim('c1', 'wi_20261130_999', listed=False)
                f.claim('c2', 'none', sid='s2')
                f.usage('e1')
                f.usage('e2', sid='s2')
                rows = {e['event_id']: (e['wi'], e['unlinked_reason']) for e in f.events()}
                self.assertEqual(rows, {'e1': ('unassigned', reason), 'e2': ('undeclared', 'session_undeclared')})

    def test_sessions_without_wi_evidence(self):
        """没有任何 WI 证据：定时任务会话记定时任务（键 cron:<任务 ID>，声明过 none 也是），多个任务为冲突。"""
        f = self.f
        f.launch('j1', 'scheduled_session', sid='s1', job_id='nightly', job_name='夜跑', entrypoint='automation')
        f.claim('n', 'none', sid='s1')
        f.usage('job', sid='s1')
        f.launch('j2', 'scheduled_session', sid='s2', job_id='a')
        f.launch('j3', 'scheduled_session', sid='s2', job_id='b')
        f.usage('jobs', sid='s2')
        rows = {e['event_id']: e for e in f.events()}
        self.assertEqual((rows['job']['wi'], rows['job']['wi_source'], rows['job']['entrypoint']),
                         ('cron:nightly', 'scheduled_job', 'automation'))
        self.assertEqual((rows['jobs']['wi'], rows['jobs']['unlinked_reason'], rows['jobs']['launch_evidence']),
                         ('unassigned', 'scheduled_job_conflict', 'without_wi'))

    def test_entrypoint_priority(self):
        f = self.f
        for sid in ('a', 'b', 'c', 'd'):
            f._insert('session_entrypoints', {'node': 'ownermac', 'runtime': 'cc', 'session_ref': session('cc', sid),
                                              'entrypoint': 'sdk', 'source': 'cc_entrypoint'})
        f.launch('xa', 'execution', sid='a', entrypoint='telegram', at='2026-11-20T01:00:00.000Z')   # 渠道优先
        f.launch('ja', 'scheduled_session', sid='a', job_id='j', entrypoint='automation', at='2026-11-20T00:00:00.000Z')
        f.launch('jb', 'scheduled_session', sid='b', job_id='j', entrypoint='automation')             # 定时任务次之
        f.usage('ea', sid='a'); f.usage('eb', sid='b'); f.usage('ec', sid='c')                         # c：原生入口
        f.usage('ee', sid='e')                                                                          # 都没有
        rows = {e['event_id']: e['entrypoint'] for e in f.events()}
        self.assertEqual(rows, {'ea': 'telegram', 'eb': 'automation', 'ec': 'sdk', 'ee': 'unknown'})

    def test_entrypoint(self):
        f = self.f
        f.launch('x1', 'execution', at='2026-11-20T01:00:00.000Z', entrypoint='feishu', attempt_ref='a1')
        f.launch('b1', 'session_binding', sid='s1', attempt_ref='a1')
        f.usage('e1')
        f.usage('e2', sid='s2')
        rows = {e['event_id']: e['entrypoint'] for e in f.events()}
        self.assertEqual(rows, {'e1': 'feishu', 'e2': 'unknown'})

    # 原生压过 host；无原生时 CC 取 host turn、其他 Runtime 取 host request；host request 只取 final=1
    def test_native_beats_host(self):
        f = self.f
        f.usage('n1', sid='s1')
        f.usage('h1', sid='s1', source='host')
        self.assertEqual([e['event_id'] for e in f.events()], ['n1'])

    def test_cc_host_turn_beats_request(self):
        f = self.f
        f.usage('t1', sid='s2', source='host', granularity='turn')
        f.usage('r1', sid='s2', source='host', granularity='request')
        f.usage('r2', sid='s3', source='host', granularity='request')            # 无 turn：request 计入
        f.usage('r3', sid='s3', source='host', granularity='request', final=0)   # 消息开始时的行不计
        self.assertEqual(sorted(e['event_id'] for e in f.events()), ['r2', 't1'])

    def test_other_runtime_host_request_beats_turn(self):
        f = self.f
        f.usage('r1', runtime='codex', sid='s2', source='host', granularity='request')
        f.usage('t1', runtime='codex', sid='s2', source='host', granularity='turn')
        f.usage('r2', runtime='pi', sid='s3', source='host', granularity='request', final=0)
        f.usage('t2', runtime='pi', sid='s3', source='host', granularity='turn')  # 只有 final=0 的 request：取 turn
        self.assertEqual(sorted(e['event_id'] for e in f.events()), ['r1', 't2'])

    def test_host_turn_model_missing_from_native_is_added(self):
        f = self.f
        f.prices('anthropic/claude-haiku-5.1', '2026-11-01', (1, 1, 1, 1))
        f.claim('c', WI_X, turn_id='t7')
        f.workspace('/w/hestia', 'hestia')
        f.usage('n1', at='2026-11-20T03:00:00.000Z', turn_id='t7', cwd='/w/hestia/a')
        f.usage('n2', at='2026-11-20T05:00:00.000Z', turn_id='t8', cwd='/w/hestia/a')
        f.usage('haiku', source='host', granularity='turn', model='claude-haiku-5-1',
                at='2026-11-20T04:00:00.000Z', turn_id='', cwd=None, tokens=(1, 2, 3, 4))
        f.usage('opus', source='host', granularity='turn', at='2026-11-20T04:00:00.000Z', turn_id='')
        f.usage('early', source='host', granularity='turn', model='claude-haiku-5-1',
                at='2026-11-20T01:00:00.000Z', turn_id='', cwd=None, request_id='e')
        rows = {e['event_id']: e for e in f.events()}
        self.assertEqual(sorted(rows), ['early', 'haiku', 'n1', 'n2'])      # 同模型 opus 以原生为准
        haiku = rows['haiku']
        self.assertEqual((haiku['wi'], haiku['agent'], haiku['session_id'], haiku['usd_e12']),
                         (WI_X, 'hestia', 's1', 10))
        self.assertEqual(rows['early']['wi'], WI_X)                          # 早于所有原生记录：沿用最早一条

    # 价表按生效日取价；未计价原因
    def test_price_by_effective_day(self):
        f = self.f
        f.prices(OPUS_KEY, '2026-11-15', (8_000_000, 400_000, 10_000_000, 40_000_000))
        f.usage('old', at='2026-11-10T04:00:00.000Z', tokens=(1, 0, 0, 0))
        f.usage('new', at='2026-11-15T00:00:00.000Z', tokens=(1, 0, 0, 0))   # 北京 11-15 08:00
        f.usage('edge', at='2026-11-14T15:59:59.000Z', tokens=(1, 0, 0, 0))  # 北京 11-14 23:59
        rows = {e['event_id']: e['usd_e12'] for e in f.events()}
        self.assertEqual(rows, {'old': 4_000_000, 'new': 8_000_000, 'edge': 4_000_000})

    def test_amount_and_unpriced_reasons(self):
        f = self.f
        f.prices('openai/gpt-x', '2026-11-01', (1, -1, -1, 2))
        f.usage('e1', tokens=(100, 1000, 10, 50))
        f.usage('e2', model=None)
        f.usage('e3', tokens=(1, None, 0, 1))
        f.usage('e4', model='unknown-model')
        f.usage('e5', model='gpt-x', tokens=(1, 0, 0, 1))
        f.usage('e6', model='gpt-x', tokens=(1, 5, 0, 1))
        f.usage('e7', at='2026-10-31T04:00:00.000Z')  # 早于首个生效日
        rows = {e['event_id']: e for e in f.events(start=date(2026, 10, 1))}
        self.assertEqual(rows['e1']['usd_e12'], 100 * 4_000_000 + 1000 * 200_000 + 10 * 5_000_000 + 50 * 20_000_000)
        self.assertEqual(rows['e5']['usd_e12'], 3)
        self.assertEqual({k: v['unpriced_reason'] for k, v in rows.items()},
                         {'e1': None, 'e2': 'model_unknown', 'e3': 'quantity_unknown', 'e4': 'price_unavailable',
                          'e5': None, 'e6': 'cache_price_unavailable', 'e7': 'price_unavailable'})
        for row in rows.values():
            self.assertEqual(row['state'] == 'unpriced', row['usd_e12'] is None)

    # 三种状态互斥且覆盖；六维各自与联合守恒
    def _mixed(self):
        f = self.f
        f.workspace('/w/hestia', 'hestia')
        f.claim('t', 'wi_20261121_001')
        f.launch('j', 'scheduled_session', sid='s3', job_id='nightly', entrypoint='automation')
        f.claim('bad', 'WI675', sid='s2', listed=False)                      # 证据不可用：未关联
        for i in range(30):
            f.usage(f'e{i}', sid=f's{i % 4}', runtime=('cc', 'codex', 'pi')[i % 3],
                    node=('ownermac', 'oracle-node-1')[i % 2], cwd=('/w/hestia/a', '/q')[i % 2],
                    model=(OPUS, 'nope', None)[i % 5 % 3], turn_id=('t1', 't2')[i % 2],
                    tokens=(i, 2 * i, None if i % 7 == 0 else 3, 4))
        return f.events()

    def test_states_partition_all_events(self):
        rows = self._mixed()
        conn = publish.connect(self.f.path)
        try:
            usage_count = conn.execute('SELECT count(*) FROM v_usage').fetchone()[0]
            event_count = conn.execute('SELECT count(*) FROM v_event').fetchone()[0]
            states = dict(conn.execute('SELECT state, count(*) FROM v_event GROUP BY state').fetchall())
        finally:
            conn.close()
        self.assertEqual(usage_count, event_count)
        self.assertEqual(len(rows), event_count)
        self.assertEqual(set(states), {'known', 'unlinked', 'undeclared', 'unpriced'})  # 夹具四种都有
        self.assertEqual(sum(states.values()), event_count)

    def test_staged_events_equal_the_view(self):
        """events() 逐层落表只为不重算，结果必须与直接查 v_event 一模一样。"""
        f = self.f
        self._mixed()
        f.usage('u', sid='bare', turn_id='h1', at='2026-11-20T00:10:00.000Z', request_id='u')
        staged = f.events()
        conn = publish.connect(f.path)
        try:
            direct = [dict(zip(publish.EVENT_COLUMNS, row)) for row in conn.execute(
                'SELECT ' + ', '.join(publish.EVENT_COLUMNS) + ' FROM v_event')]
            self.assertEqual(conn.execute("SELECT count(*) FROM sqlite_temp_master WHERE name LIKE 't_event_%'")
                             .fetchone()[0], 0)   # 临时表用完即删
        finally:
            conn.close()
        for row in direct:
            row['model'] = row['model'] or 'unknown'
        key = lambda r: (r['node'], r['runtime'], r['event_id'], r['request_id'], r['source'])
        self.assertEqual(sorted(staged, key=key), sorted(direct, key=key))
        self.assertIn('undeclared', {r['wi'] for r in staged})

    def test_events_read_one_snapshot_while_another_connection_commits(self):
        """分层物化的两步之间，别的连接提交了 WI 声明：本次结果仍是开始时的快照。"""
        from unittest.mock import patch
        f = self.f
        f.usage('e1', turn_id='h1', at='2026-11-20T01:10:00.000Z')
        conn = publish.connect(f.path)            # 汇总库转 WAL；读事务给一致快照
        try:
            before = publish.events(conn, date(2026, 11, 1), date(2026, 12, 1))
            original = publish._view_body
            fired = []

            def body(name):
                if name == 'v_event_base' and not fired:
                    fired.append(1)          # 第一阶段（t_event_raw）已物化，第二阶段之前插入并提交
                    f.claim('c1', 'wi_20261121_009', turn_id='h1', at='2026-11-20T01:00:01.000Z')
                return original(name)

            with patch.object(publish, '_view_body', body):
                during = publish.events(conn, date(2026, 11, 1), date(2026, 12, 1))
            after = publish.events(conn, date(2026, 11, 1), date(2026, 12, 1))
        finally:
            conn.close()
        self.assertEqual(fired, [1])
        self.assertEqual(during, before)                                 # 没有混用两个快照
        self.assertEqual([(r['wi'], r['wi_source']) for r in before], [('undeclared', 'undeclared')])
        self.assertEqual([(r['wi'], r['wi_source']) for r in after], [('wi_20261121_009', 'declared')])

    def test_conservation_by_every_dimension(self):
        rows = self._mixed()
        measures = ('input_uncached', 'cache_read', 'cache_write', 'output', 'usd_e12')

        def totals(subset):
            return (len(subset),) + tuple(sum(r[m] for r in subset if r[m] is not None) for m in measures)

        whole = totals(rows)
        dims = list(publish.DIMENSIONS)
        for size in (1, len(dims)):
            for combo in combinations(dims, size):
                groups = {}
                for r in rows:
                    groups.setdefault(tuple(r[d] for d in combo), []).append(r)
                summed = tuple(map(sum, zip(*(totals(g) for g in groups.values()))))
                self.assertEqual(summed, whole, combo)


# 节点首条 wi_evidence 的时刻（分界）。EvidenceTests 的会话除注明外都在它之后开始。
CUTOVER = '2026-11-20T00:00:00.000Z'


class EvidenceTests(unittest.TestCase):
    maxDiff = None
    """切换点取服务端或 Host 写下的记录（wi_evidence）；分界之后的 CC、Codex 会话不再用转写声明。"""

    A, B, C = 'wi_20261121_001', 'wi_20261121_002', 'wi_20261121_003'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.f = Fixture(Path(self.tmp.name))
        self.f.inventory(self.A, self.B, self.C)
        self.f.evidence('first', None, tool='work_item', sid='boot', at=CUTOVER)

    def rows(self, column='wi'):
        return {e['event_id']: e[column] for e in self.f.events()}

    def test_server_declarations_switch_the_main_thread(self):
        """主线程被接受的声明从回调时刻起切换；被拒、none、子代理的声明不切主会话；子代理自己的声明
        是该子代理线程的切换点，只管它自己的用量。"""
        f, A, B, C = self.f, self.A, self.B, self.C
        f.usage('before', at='2026-11-20T01:00:00.000Z')
        f.evidence('d1', A, at='2026-11-20T01:30:00.000Z', until='2026-11-20T01:30:00.200Z')
        f.usage('a', at='2026-11-20T02:00:00.000Z')
        f.evidence('d2', B, at='2026-11-20T02:30:00.000Z', ok=False)
        f.evidence('d3', 'none', at='2026-11-20T02:40:00.000Z')
        f.evidence('d4', C, agent_id='ag', at='2026-11-20T02:50:00.000Z')
        f.evidence('d5', B, agent_id='ag', at='2026-11-20T02:55:00.000Z')
        f.usage('main', at='2026-11-20T03:00:00.000Z')
        f.usage('sub', agent_id='ag', at='2026-11-20T03:00:00.000Z')
        f.usage('other_sub', agent_id='ag2', at='2026-11-20T03:00:00.000Z')
        f.usage('sub_between', agent_id='ag', at='2026-11-20T02:52:00.000Z')
        self.assertEqual(self.rows(), {'before': A, 'a': A, 'main': A, 'sub': B, 'sub_between': C, 'other_sub': A})
        self.assertEqual(self.rows('wi_source')['a'], 'declared')

    def test_codex_transcript_declarations_without_a_server_record_are_not_evidence(self):
        """回归（声明写法）：分界之后，Codex 转写里各种写法的声明（被接受、待确认、子线程的）都不产生证据，
        只有声明服务写下的记录算数；不再有“声明待确认”。"""
        f, A, B = self.f, self.A, self.B
        f.claim('wrapped', A, runtime='codex', sid='x1', at='2026-11-20T01:00:00.000Z')
        f.claim('truncated', B, runtime='codex', sid='x1', status='pending', at='2026-11-20T01:10:00.000Z')
        f.claim('child', B, runtime='codex', sid='x1', scope='subagent', agent_id='th',
                at='2026-11-20T01:20:00.000Z')
        f.usage('x1', runtime='codex', sid='x1', at='2026-11-20T02:00:00.000Z')
        f.usage('x1_child', runtime='codex', sid='x1', agent_id='th', at='2026-11-20T02:00:00.000Z')
        f.claim('pending', A, runtime='codex', sid='x2', status='pending', at='2026-11-20T01:00:00.000Z')
        f.usage('x2', runtime='codex', sid='x2', at='2026-11-20T02:00:00.000Z')
        f.evidence('served', B, runtime='codex', sid='x3', at='2026-11-20T01:00:00.000Z')
        f.evidence('served_child', A, runtime='codex', sid='x3', agent_id='th', at='2026-11-20T01:05:00.000Z')
        f.usage('x3', runtime='codex', sid='x3', at='2026-11-20T02:00:00.000Z')
        f.usage('x3_child', runtime='codex', sid='x3', agent_id='th', at='2026-11-20T02:00:00.000Z')
        rows = {e['event_id']: (e['wi'], e['unlinked_reason']) for e in f.events()}
        self.assertEqual(rows, {'x1': ('undeclared', 'session_undeclared'),
                                'x1_child': ('undeclared', 'session_undeclared'),
                                'x2': ('undeclared', 'session_undeclared'),
                                'x3': (B, None), 'x3_child': (A, None)})

    def test_a_sidechain_declaration_without_agent_id_does_not_switch_the_session(self):
        """回归（主线程/子代理）：分界之后，主文件里缺 agentId 的 sidechain 声明（抽取成 agent_id 为空的回合声明）
        不再切换主会话；线程身份只看 hook 记录的 agent_id。"""
        f, A, B = self.f, self.A, self.B
        f.evidence('main', A, at='2026-11-20T01:00:00.000Z')
        f.claim('sidechain', B, at='2026-11-20T02:00:00.000Z')
        f.usage('after', at='2026-11-20T03:00:00.000Z')
        f.claim('alone', B, sid='s2', at='2026-11-20T02:00:00.000Z')
        f.usage('alone', sid='s2', at='2026-11-20T03:00:00.000Z')
        self.assertEqual(self.rows(), {'after': A, 'alone': 'undeclared'})

    def hook_call(self, wi, sid, callback, **fields):
        """hook_row 的记录直接进汇总库。"""
        table, row = self.hook_row(wi, sid, callback, **fields)
        self.f._listed(wi, True)
        self.f._insert(table, row)

    def hook_row(self, wi, sid, callback, *, agent=None, duration=None, call='toolu', action='execute',
                 request_id=None, ok=True, failure=False):
        """一次 pulse_work_item 调用经真实 CC hook（runtime/cc-wi-evidence-hook.py）与抽取器进库：
        callback 是 hook 被调用的时刻，duration 为 None 即 hook 输入缺 duration_ms；request_id 是桥写进
        pulse_call 行的、该 execute 发给内核的请求号；failure=True 即 PostToolUseFailure（CC 交来的 MCP 错误，没有
        pulse_call 行）。"""
        import importlib.util
        from datetime import datetime
        from types import SimpleNamespace
        from pulse_meter import extract_wi_evidence
        spec = importlib.util.spec_from_file_location('cc_wi_evidence_hook', ROOT / 'ComputeCost/runtime/cc-wi-evidence-hook.py')
        hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook)
        line = {'call_status': 'ok' if ok else 'failed', 'work_item_id': wi,
                **({'request_id': request_id} if request_id else {})}
        response = 'MCP error -32001: Request timed out' if failure else \
            [{'type': 'text', 'text': 'pulse_call: ' + json.dumps(line)}]
        event = {'hook_event_name': 'PostToolUseFailure' if failure else 'PostToolUse',
                 'tool_name': 'mcp__pulse__pulse_work_item', 'session_id': sid,
                 'tool_use_id': call, 'tool_input': {'action': action, 'work_item_id': wi},
                 'tool_response': response,
                 **({'agent_id': agent} if agent else {}), **({'duration_ms': duration} if duration is not None else {})}
        record = hook.evidence(event, datetime.fromisoformat(callback.replace('Z', '+00:00')))
        notes = []
        ctx = SimpleNamespace(node='ownermac', note=notes.append)
        [(table, row)] = extract_wi_evidence.Extractor(ctx, {}).feed(json.dumps(record).encode())
        self.assertEqual(notes, [])
        return table, row

    def write_diagnostics(self):
        conn = publish.connect(self.f.path)
        try:
            publish.events(conn, date(2026, 11, 1), date(2026, 12, 1))
            return publish.holder_write_diagnostics(conn)
        finally:
            conn.close()

    def bases(self):
        """有切换点的依据及其个数（holder_write_diagnostics 的 points_by_basis，去掉为零的）。"""
        diagnostics = self.write_diagnostics()
        self.assertEqual(diagnostics['unverified_writes'], diagnostics['points_by_basis']['unverified'])
        return {k: v for k, v in diagnostics['points_by_basis'].items() if v}

    def opened(self, sid, wi=None):
        """会话在 01:00 由主线程声明 A（或 wi）开始。"""
        self.f.evidence('d_' + sid, wi or self.A, sid=sid, at='2026-11-20T01:00:00.000Z', action='declare')

    def test_a_kernel_write_goes_to_the_thread_whose_call_sent_its_request_id(self):
        """回归（P1，#1972 第 2 轮评审复现与其反向）：写入按 (会话, request_id) 接到发出它的那次 hook 调用，
        不看时间。子代理写 B、主线程同时 inspect B（回调更早）：主线程不切，子代理切到 B；主线程写 B、
        子代理同时 inspect B：主线程切到 B。切换时刻取内核写入时刻：hook 输入缺 duration_ms、回调迟到都不影响。"""
        f, A, B = self.f, self.A, self.B
        write, before, between, after = ('2026-11-20T04:00:10.300Z', '2026-11-20T04:00:09.000Z',
                                         '2026-11-20T04:00:12.000Z', '2026-11-20T04:00:16.000Z')
        for sid in ('sub_writes', 'main_writes', 'main_late'):
            self.opened(sid)
            for agent in ('', 'ag'):
                f.usage(f'{sid}_{agent or "main"}_before', sid=sid, agent_id=agent, at=before)
                f.usage(f'{sid}_{agent or "main"}_between', sid=sid, agent_id=agent, at=between)
                f.usage(f'{sid}_{agent or "main"}_after', sid=sid, agent_id=agent, at=after)
        # 评审复现：子代理 execute B（缺 duration_ms，回调 10.600），主线程并行 inspect B（回调 10.400）
        f.session_write('sub_writes', B, write, request_id='tool.sub')
        self.hook_call(B, 'sub_writes', '2026-11-20T04:00:10.600Z', agent='ag', call='t1', request_id='tool.sub')
        self.hook_call(B, 'sub_writes', '2026-11-20T04:00:10.400Z', call='t2', action='inspect')
        # 反向：主线程 execute B（缺 duration_ms），子代理并行 inspect B（回调更早）
        f.session_write('main_writes', B, write, request_id='tool.main')
        self.hook_call(B, 'main_writes', '2026-11-20T04:00:10.600Z', call='t1', request_id='tool.main')
        self.hook_call(B, 'main_writes', '2026-11-20T04:00:10.400Z', agent='ag', call='t2', action='inspect')
        # 回调迟到：duration 推出的开始也晚于写入
        f.session_write('main_late', B, write, request_id='tool.late')
        self.hook_call(B, 'main_late', '2026-11-20T04:00:15.000Z', call='t1', request_id='tool.late', duration=100)
        rows = self.rows()
        expected = {}
        for sid, main, sub in (('sub_writes', A, B), ('main_writes', B, B), ('main_late', B, B)):
            for agent, wi in (('main', main), ('ag', sub)):
                expected[f'{sid}_{agent}_before'] = B if agent == 'ag' and sid == 'sub_writes' else A
                expected[f'{sid}_{agent}_between'] = wi
                expected[f'{sid}_{agent}_after'] = wi
        self.assertEqual(rows, expected)
        sources = self.rows('wi_source')
        self.assertEqual((sources['main_writes_main_after'], sources['sub_writes_ag_after']),
                         ('holder_supplement', 'holder_supplement'))
        self.assertEqual(self.bases(), {'request_id': 3})

    def test_a_relay_write_moves_the_main_thread_even_under_a_parallel_inspect(self):
        """内核记下由 Relay Host 提交的写入（submitted_via=relay_host，如 /wi switch）没有 hook 记录，照样切主线程、
        取内核时刻；子代理同时 inspect 同一 WI 不遮住它。"""
        f, A, B, C = self.f, self.A, self.B, self.C
        self.opened('relay')
        f.session_write('relay', B, '2026-11-20T02:00:00.000Z', request_id='tool.b')
        self.hook_call(B, 'relay', '2026-11-20T02:00:00.200Z', call='t1', request_id='tool.b')
        f.session_write('relay', C, '2026-11-20T03:00:00.000Z', request_id='channel.switch', submitted_via='relay_host')
        self.hook_call(C, 'relay', '2026-11-20T03:00:00.100Z', agent='ag', call='t2', action='inspect')
        f.usage('mid', sid='relay', at='2026-11-20T02:30:00.000Z')
        f.usage('after', sid='relay', at='2026-11-20T03:30:00.000Z')
        f.usage('sub', sid='relay', agent_id='ag', at='2026-11-20T03:30:00.000Z')
        self.assertEqual(self.rows(), {'mid': B, 'after': C, 'sub': C})
        self.assertEqual(self.write_diagnostics()['unverified_writes'], 0)

    def test_a_channel_prefix_in_the_request_id_proves_nothing(self):
        """回归（P1，#1978 第 1 轮）：调用方可以自己给 request_id。子代理以 channel. 开头的请求号写入、hook 记录对上：
        归子代理；没有 hook 记录、内核也没记 Relay Host 提交的 channel. 写入：未核实，不切主线程。"""
        f, A, B, C = self.f, self.A, self.B, self.C
        self.opened('forged')
        f.session_write('forged', B, '2026-11-20T02:00:00.000Z', request_id='channel.fake')
        self.hook_call(B, 'forged', '2026-11-20T02:00:00.300Z', agent='ag', call='t1', request_id='channel.fake')
        f.session_write('forged', C, '2026-11-20T03:00:00.000Z', request_id='channel.unrecorded')
        f.usage('main', sid='forged', at='2026-11-20T03:30:00.000Z')
        f.usage('sub', sid='forged', agent_id='ag', at='2026-11-20T03:30:00.000Z')
        self.assertEqual(self.rows(), {'main': A, 'sub': B})
        self.assertEqual(self.bases(), {'request_id': 1, 'unverified': 1})

    def test_a_write_without_its_hook_record_is_unverified(self):
        """hook 漏记一次调用：该写入对不上任何记录，不移动分段、计入 unverified_writes；hook 记录的 WI 与写入都
        不相符的请求同样不算。"""
        f, A, B, C = self.f, self.A, self.B, self.C
        self.opened('lost')
        f.session_write('lost', B, '2026-11-20T02:00:00.000Z', request_id='tool.b')
        self.hook_call(B, 'lost', '2026-11-20T02:00:00.200Z', call='t1', request_id='tool.b')
        f.session_write('lost', C, '2026-11-20T03:00:00.000Z', request_id='tool.unrecorded')
        f.session_write('lost', A, '2026-11-20T04:00:00.000Z', request_id='tool.other')
        self.hook_call(C, 'lost', '2026-11-20T04:00:00.200Z', call='t2', request_id='tool.other')
        f.usage('after', sid='lost', at='2026-11-20T04:30:00.000Z')
        self.assertEqual(self.rows(), {'after': B})
        self.assertEqual(self.bases(), {'request_id': 1, 'unverified': 2})

    def test_one_request_writing_two_wis_switches_to_the_wi_its_hook_record_names(self):
        """一次请求写了两个 WI（如新建子 WI 同时写父 WI）：取 hook 记录里内核解析出的 WI，另一个不是切换点、
        也不算 unverified；子代理发出的同样只切它自己。"""
        f, A, B, C = self.f, self.A, self.B, self.C
        for sid, agent in (('two_main', None), ('two_sub', 'ag')):
            self.opened(sid)
            f.session_write(sid, B, '2026-11-20T02:00:00.000Z', request_id='req.child')
            f.session_write(sid, C, '2026-11-20T02:00:00.000Z', request_id='req.child')
            self.hook_call(C, sid, '2026-11-20T02:00:00.300Z', agent=agent, call='t1', request_id='req.child')
            f.usage(sid + '_main', sid=sid, at='2026-11-20T03:00:00.000Z')
            f.usage(sid + '_sub', sid=sid, agent_id='ag', at='2026-11-20T03:00:00.000Z')
        self.assertEqual(self.rows(), {'two_main_main': C, 'two_main_sub': C, 'two_sub_main': A, 'two_sub_sub': C})
        self.assertEqual(self.write_diagnostics()['unverified_writes'], 0)

    def test_without_request_ids_in_the_export_successful_execute_records_stand_in(self):
        """回退：导出的写入还没有 request_id 时，成功的 execute hook 记录作它线程的切换点（回调时刻）；
        部署边界未知，会话里没有链接的内核写入（含没有记录的 Relay 写入）都不移动分段、计入 unverified_writes；
        inspect、失败的 execute 不是切换点。"""
        f, A, B, C = self.f, self.A, self.B, self.C
        self.opened('old_export')
        f.session_write('old_export', B, '2026-11-20T02:00:00.000Z')
        self.hook_call(B, 'old_export', '2026-11-20T02:00:00.500Z', agent='ag', call='t1', request_id='tool.b')
        self.hook_call(B, 'old_export', '2026-11-20T02:00:00.400Z', call='t2', action='inspect')
        f.session_write('old_export', C, '2026-11-20T03:00:00.000Z')
        self.hook_call(C, 'old_export', '2026-11-20T03:00:00.500Z', call='t3', request_id='tool.c')
        self.hook_call(B, 'old_export', '2026-11-20T03:30:00.000Z', call='t4', request_id='tool.x', ok=False)
        f.session_write('old_export', B, '2026-11-20T04:00:00.000Z')         # Relay 的写入，没有 hook 记录
        for at in ('2026-11-20T02:30:00.000Z', '2026-11-20T03:00:00.200Z', '2026-11-20T04:30:00.000Z'):
            f.usage('main@' + at[11:16], sid='old_export', at=at)
        f.usage('sub', sid='old_export', agent_id='ag', at='2026-11-20T02:30:00.000Z')
        self.assertEqual(self.rows(), {'main@02:30': A, 'main@03:00': A, 'main@04:30': C, 'sub': B})
        self.assertEqual(self.bases(), {'hook_record': 2, 'unverified': 3})

    def test_a_session_spanning_the_upgrade_keeps_each_switch_point_by_its_own_evidence(self):
        """回归（P1，#1978 第 1 轮）：依据按切换点定，不按会话。部署边界之前的写入照常切主线程；Relay 桥升级前的
        成功 execute 记录（没有 request_id）作切换点，它对应的写入在边界之后、没有链接，未核实；之后精确对上的写入
        只取代与之对应的切换点，前面的照旧。"""
        f, A, B, C = self.f, self.A, self.B, self.C
        D = 'wi_20261121_004'
        f.inventory(D)
        f.hook_deployed('2026-11-20T02:30:00.000Z')
        f.evidence('d_span', A, sid='span', at='2026-11-20T01:00:00.000Z')                 # 旧 hook 的声明
        f.session_write('span', B, '2026-11-20T02:00:00.000Z')                              # hook 之前的写入
        f.session_write('span', C, '2026-11-20T03:00:00.200Z')                              # 导出还没有 request_id
        self.hook_call(C, 'span', '2026-11-20T03:00:00.500Z', call='t1', duration=1000)    # 桥还没有 request_id
        f.session_write('span', D, '2026-11-20T04:00:00.000Z', request_id='tool.d')
        self.hook_call(D, 'span', '2026-11-20T04:00:00.300Z', agent='ag', call='t2', request_id='tool.d')
        f.session_write('span', B, '2026-11-20T05:00:00.000Z', request_id='tool.b')
        self.hook_call(B, 'span', '2026-11-20T05:00:00.300Z', call='t3', request_id='tool.b')
        for at in ('01:30', '02:30', '03:30', '04:30', '05:30'):
            f.usage('main@' + at, sid='span', at=f'2026-11-20T{at}:00.000Z')
        f.usage('sub@04:30', sid='span', agent_id='ag', at='2026-11-20T04:30:00.000Z')
        self.assertEqual(self.rows(), {'main@01:30': A, 'main@02:30': B, 'main@03:30': C, 'main@04:30': C,
                                       'main@05:30': B, 'sub@04:30': D})
        self.assertEqual(self.bases(), {'kernel': 1, 'hook_record': 1, 'request_id': 2, 'unverified': 1})

    def test_a_failure_callback_is_never_a_switch_point_nor_proof(self):
        """回归（P1-1，#1978 第 3 轮）：部署边界之后，子代理写 B（没有 request_id），本节点第一条新版记录是它的
        PostToolUseFailure（缺 duration_ms、没有 request_id）；失败回调不作切换点、不证明任何写入，B 未核实，
        主线程始终是 A，子代理随后精确对上的 C 照常切它自己。主线程写 B 的同样情形主线程也不切到 B；带 request_id
        的失败回调同样不把写入接到它的线程。"""
        f, A, B, C = self.f, self.A, self.B, self.C
        D = 'wi_20261121_004'
        f.inventory(D)
        f.hook_deployed('2026-11-20T00:30:00.000Z')
        for sid, agent in (('fail_sub', 'ag'), ('fail_main', None)):
            f.evidence('d_' + sid, A, sid=sid, at='2026-11-20T01:00:00.000Z')            # 旧 hook 的声明
            f.session_write(sid, B, '2026-11-20T02:00:00.000Z')
            self.hook_call(B, sid, '2026-11-20T02:00:00.300Z', agent=agent, call='t1', failure=True)
            f.session_write(sid, D, '2026-11-20T02:10:00.000Z', request_id='tool.d')
            self.hook_call(D, sid, '2026-11-20T02:10:00.300Z', agent=agent, call='t2', request_id='tool.d', ok=False)
            f.session_write(sid, C, '2026-11-20T03:00:00.000Z', request_id='tool.c')
            self.hook_call(C, sid, '2026-11-20T03:00:00.300Z', agent=agent, call='t3', request_id='tool.c')
            for at in ('01:30', '02:30', '03:30'):
                f.usage(f'{sid}_main@{at}', sid=sid, at=f'2026-11-20T{at}:00.000Z')
                f.usage(f'{sid}_sub@{at}', sid=sid, agent_id='ag', at=f'2026-11-20T{at}:00.000Z')
        self.assertEqual(self.rows(), {
            'fail_sub_main@01:30': A, 'fail_sub_main@02:30': A, 'fail_sub_main@03:30': A,
            'fail_sub_sub@01:30': C, 'fail_sub_sub@02:30': C, 'fail_sub_sub@03:30': C,   # 子代理取它第一个切换点
            'fail_main_main@01:30': A, 'fail_main_main@02:30': A, 'fail_main_main@03:30': C,
            'fail_main_sub@01:30': A, 'fail_main_sub@02:30': A, 'fail_main_sub@03:30': C})
        self.assertEqual(self.bases(), {'request_id': 2, 'unverified': 4})

    def test_a_receipt_without_request_id_never_removes_a_pre_boundary_write(self):
        """回归（P1-2，#1978 第 3 轮）：部署边界 01:30 之前主线程 01:10 由 A 切到 B；之后子代理（或主线程）写 B，
        成功回调没有 request_id。记录只作它线程的切换点，不按 WI 相同吞掉 01:10 的写入；02:00 的写入没有链接、
        未核实。主线程 01:10 起是 B。"""
        f, A, B = self.f, self.A, self.B
        f.hook_deployed('2026-11-20T01:30:00.000Z')
        for sid, agent in (('swallow_sub', 'ag'), ('swallow_main', None)):
            f.evidence('d_' + sid, A, sid=sid, at='2026-11-20T00:30:00.000Z')            # 旧 hook 的声明
            f.session_write(sid, B, '2026-11-20T01:10:00.000Z')
            f.session_write(sid, B, '2026-11-20T02:00:00.000Z')
            self.hook_call(B, sid, '2026-11-20T02:00:00.300Z', agent=agent, call='t1', duration=300)
            for at in ('01:00', '01:20', '02:30'):
                f.usage(f'{sid}_main@{at}', sid=sid, at=f'2026-11-20T{at}:00.000Z')
                f.usage(f'{sid}_sub@{at}', sid=sid, agent_id='ag', at=f'2026-11-20T{at}:00.000Z')
        expected = {}
        for sid in ('swallow_sub', 'swallow_main'):
            for thread in ('main', 'sub'):
                expected.update({f'{sid}_{thread}@01:00': A, f'{sid}_{thread}@01:20': B, f'{sid}_{thread}@02:30': B})
        expected['swallow_sub_sub@01:00'] = B          # 子代理在它第一个切换点之前取该切换点
        self.assertEqual(self.rows(), expected)
        self.assertEqual(self.bases(), {'kernel': 2, 'hook_record': 2, 'unverified': 2})

    def test_without_a_recorded_boundary_writes_in_hooked_sessions_are_unverified(self):
        """节点没有记下部署边界：会话里有新版记录的，没有链接的内核写入一律未核实，再早于第一条记录也一样
        （观察到的记录不是边界）；同节点没有新版记录的会话照常按 kernel 切主线程；精确对上的照常。"""
        f, A, B, C = self.f, self.A, self.B, self.C
        f.evidence('d_unknown', A, sid='unknown', at='2026-11-20T00:30:00.000Z')          # 旧 hook 的声明
        f.session_write('unknown', B, '2026-11-20T01:00:00.000Z')
        self.hook_call(A, 'unknown', '2026-11-20T02:00:00.300Z', call='t1', action='inspect')
        f.session_write('unknown', C, '2026-11-20T03:00:00.000Z', request_id='tool.c')
        self.hook_call(C, 'unknown', '2026-11-20T03:00:00.300Z', call='t2', request_id='tool.c')
        f.evidence('d_plain', A, sid='plain', at='2026-11-20T00:30:00.000Z')
        f.session_write('plain', B, '2026-11-20T01:00:00.000Z')
        for at in ('01:30', '03:30'):
            f.usage('unknown@' + at, sid='unknown', at=f'2026-11-20T{at}:00.000Z')
        f.usage('plain@01:30', sid='plain', at='2026-11-20T01:30:00.000Z')
        self.assertEqual(self.rows(), {'unknown@01:30': A, 'unknown@03:30': C, 'plain@01:30': B})
        self.assertEqual(self.bases(), {'kernel': 1, 'request_id': 1, 'unverified': 1})

    def test_writes_before_the_nodes_hook_deployment_stay_on_the_main_thread(self):
        """部署边界取节点记下的部署时刻，按节点不按会话：只有部署之前写入的会话照旧；跨部署的会话里早于边界的写入
        照常切主线程，边界之后来源不明的写入未核实。另一节点的边界不作数。"""
        f, A, B, C = self.f, self.A, self.B, self.C
        f.hook_deployed('2026-11-20T01:00:00.000Z')
        f.hook_deployed('2026-11-19T00:00:00.000Z', node='oracle')
        f.evidence('d_old', A, sid='before', at='2026-11-20T00:10:00.000Z')
        f.session_write('before', B, '2026-11-20T00:20:00.000Z')
        f.usage('before@02:30', sid='before', at='2026-11-20T02:30:00.000Z')
        f.evidence('d_span', A, sid='span', at='2026-11-20T00:10:00.000Z')
        f.session_write('span', B, '2026-11-20T00:30:00.000Z')      # 部署之前
        self.hook_call(C, 'span', '2026-11-20T02:00:00.300Z', call='t1', request_id='tool.c')
        f.session_write('span', C, '2026-11-20T02:00:00.000Z', request_id='tool.c')
        f.session_write('span', A, '2026-11-20T03:00:00.000Z')      # 部署之后，来源不明
        for at in ('00:45', '02:30', '03:30'):
            f.usage('span@' + at, sid='span', at=f'2026-11-20T{at}:00.000Z')
        self.assertEqual(self.rows(), {'before@02:30': B, 'span@00:45': B, 'span@02:30': C, 'span@03:30': C})
        self.assertEqual(self.bases(), {'kernel': 2, 'request_id': 1, 'unverified': 1})

    def test_a_session_still_running_the_old_hook_after_deployment_keeps_its_writes(self):
        """回归（wi_20261127_089 审计 A4，12-04 ownermac 部署后 Ken、Pulse、Hestia 的 5 次写入）：部署前启动的会话
        部署后仍跑旧 hook，写入只有旧 hook 记录（action、request_id 都空）。该会话第一条新版记录之前、旧 hook 记录
        回调及其之前的写入按部署前办，照常切主线程；旧记录之后、新版记录之前没有旧记录佐证的写入仍未核实；
        第一条新版记录之后的旧格式记录不再延长旧 hook 时段。没有新版记录的会话本来就按 kernel。"""
        f, A, B, C = self.f, self.A, self.B, self.C
        f.hook_deployed('2026-11-20T01:00:00.000Z')
        f.evidence('d_lag', A, sid='lag', at='2026-11-20T00:10:00.000Z')                       # 声明服务的记录
        f.session_write('lag', B, '2026-11-20T02:00:00.000Z')                                    # 部署之后、旧 hook
        f.evidence('old_b', B, tool='work_item', sid='lag', at='2026-11-20T02:00:00.100Z',
                   until='2026-11-20T02:00:00.300Z')
        f.session_write('lag', A, '2026-11-20T02:40:00.000Z')                                    # 没有记录佐证
        f.session_write('lag', C, '2026-11-20T03:00:00.000Z', request_id='tool.c')              # 换上新版 hook
        self.hook_call(C, 'lag', '2026-11-20T03:00:00.300Z', call='t1', request_id='tool.c', duration=300)
        f.session_write('lag', B, '2026-11-20T04:00:00.000Z')                                    # 新版之后来源不明
        f.evidence('old_late', B, tool='work_item', sid='lag', at='2026-11-20T04:00:00.100Z',
                   until='2026-11-20T04:00:00.300Z')
        for at in ('01:30', '02:30', '02:50', '03:30', '04:30'):
            f.usage('lag@' + at, sid='lag', at=f'2026-11-20T{at}:00.000Z')
        self.assertEqual(self.rows(), {'lag@01:30': A, 'lag@02:30': B, 'lag@02:50': B, 'lag@03:30': C,
                                       'lag@04:30': C})
        self.assertEqual(self.bases(), {'kernel': 1, 'request_id': 1, 'unverified': 2})

    def test_a_failed_old_hook_receipt_alone_does_not_extend_the_window(self):
        f = self.f
        declared, written = 'wi_20261121_007', 'wi_20261121_008'
        f.hook_deployed('2026-11-20T01:00:00.000Z')
        f.evidence('declared', declared, sid='failed', at='2026-11-20T00:10:00.000Z')
        f.evidence('old_failed', declared, sid='failed', tool='work_item', ok=False,
                   at='2026-11-20T02:00:00.000Z', until='2026-11-20T02:00:00.300Z')
        f.session_write('failed', written, '2026-11-20T02:00:00.150Z', request_id='unmatched.write')
        f.evidence('new', None, sid='failed', tool='work_item', action='inspect',
                   at='2026-11-20T03:00:00.000Z')
        f.usage('main', sid='failed', at='2026-11-20T02:30:00.000Z')
        self.assertEqual(self.rows(), {'main': declared})
        self.assertEqual(self.bases(), {'unverified': 1})

    def test_old_hook_callback_cannot_cover_writes_at_or_after_the_first_new_call(self):
        f, A, B, C = self.f, self.A, self.B, self.C
        f.hook_deployed('2026-11-20T02:00:00.000Z')
        f.evidence('declared', A, sid='overlap', at='2026-11-20T01:00:00.000Z')
        f.evidence('old', None, sid='overlap', tool='work_item', at='2026-11-20T02:59:59.000Z',
                   until='2026-11-20T03:00:00.300Z')
        f.evidence('new', None, sid='overlap', tool='work_item', action='inspect',
                   at='2026-11-20T03:00:00.000Z', until='2026-11-20T03:00:00.500Z')
        f.session_write('overlap', A, '2026-11-20T02:59:59.999Z', request_id='old.write')
        f.session_write('overlap', B, '2026-11-20T03:00:00.000Z', request_id='equal.write')
        f.session_write('overlap', C, '2026-11-20T03:00:00.100Z', request_id='late.write')
        f.usage('main', sid='overlap', at='2026-11-20T03:01:00.000Z')
        self.assertEqual(self.rows(), {'main': A})
        self.assertEqual(self.bases(), {'kernel': 1, 'unverified': 2})

    def test_a_new_call_without_duration_leaves_no_old_hook_window(self):
        """回归（PR #2006 审核第 1 轮 P1）：旧 hook 的成功记录 03:00:00.300 回调；子代理首条新版调用 03:00:00.000
        开始、.500 失败；没有对上的写入在 .100。有 duration_ms 时开始可核实，写入在新版之后，未核实，主线程留在
        声明的 WI；缺 duration_ms 时记录的开始等于回调时刻、开始未知，该会话不设旧 hook 时段，结论相同，
        不能因回调时刻晚于写入就把写入当成旧 hook 时段的 kernel。"""
        f = self.f
        declared, written = 'wi_20261121_001', 'wi_20261121_002'
        f.hook_deployed('2026-11-20T01:00:00.000Z')
        for sid, duration in (('timed', 500), ('untimed', None)):
            f.evidence(f'd_{sid}', declared, sid=sid, at='2026-11-20T00:10:00.000Z')
            f.evidence(f'old_{sid}', None, sid=sid, tool='work_item', at='2026-11-20T02:59:59.000Z',
                       until='2026-11-20T03:00:00.300Z')
            self.hook_call(written, sid, '2026-11-20T03:00:00.500Z', agent='sub', call=f'n_{sid}',
                           duration=duration, failure=True)
            f.session_write(sid, written, '2026-11-20T03:00:00.100Z', request_id=f'unmatched.{sid}')
            f.usage(f'{sid}@03:01', sid=sid, at='2026-11-20T03:01:00.000Z')
        self.assertEqual(self.rows(), {'timed@03:01': declared, 'untimed@03:01': declared})
        self.assertEqual(self.bases(), {'unverified': 2})

    def test_an_unknown_new_start_disables_the_window_even_when_the_write_precedes_every_record(self):
        """开始未知的新版记录可能早于任何写入开始，所以会话里只要有一条，旧 hook 记录也佐证不了更早的写入；
        同样的会话、新版记录带 duration_ms 时，写入照旧 hook 时段归 kernel。"""
        f, A, B = self.f, self.A, self.B
        f.hook_deployed('2026-11-20T01:00:00.000Z')
        for sid, duration in (('timed', 1000), ('untimed', None)):
            f.evidence(f'd_{sid}', A, sid=sid, at='2026-11-20T00:10:00.000Z')
            f.evidence(f'old_{sid}', None, sid=sid, tool='work_item', at='2026-11-20T02:00:00.000Z',
                       until='2026-11-20T02:00:00.300Z')
            f.session_write(sid, B, '2026-11-20T02:00:00.200Z', request_id=f'old.{sid}')
            self.hook_call(B, sid, '2026-11-20T03:00:00.500Z', call=f'n_{sid}', action='inspect',
                           duration=duration)
            f.usage(f'{sid}@02:30', sid=sid, at='2026-11-20T02:30:00.000Z')
        self.assertEqual(self.rows(), {'timed@02:30': B, 'untimed@02:30': A})
        self.assertEqual(self.bases(), {'kernel': 1, 'unverified': 1})

    def test_a_zero_millisecond_new_call_has_a_known_start_and_keeps_the_old_hook_window(self):
        """回归（PR #2006 审核第 2 轮 P1）：部署后旧写入在 02:00:00.200，成功的旧回执 .300 回调，首条新版 inspect
        03:00:00.500 回调，全部经真实 hook、抽取器进库。duration_ms 为 1 与显式 0 时开始都已知（0 毫秒的记录起止相等，
        靠 start_known 认出），旧写入归 kernel，02:30 的主线程用量归写入的 WI；缺 duration_ms 时开始未知，写入未核实，
        用量留在原声明的 WI。没有 start_known 的旧行起止相等时同样按开始未知办。"""
        f = self.f
        declared, written = 'wi_20261121_001', 'wi_20261121_002'
        f.hook_deployed('2026-11-20T01:00:00.000Z')
        for sid, duration in (('one', 1), ('zero', 0), ('missing', None), ('legacy', None)):
            f.evidence(f'd_{sid}', declared, sid=sid, at='2026-11-20T00:10:00.000Z')
            f.evidence(f'old_{sid}', None, sid=sid, tool='work_item', at='2026-11-20T02:00:00.000Z',
                       until='2026-11-20T02:00:00.300Z')
            f.session_write(sid, written, '2026-11-20T02:00:00.200Z', request_id=f'old.{sid}')
            if sid == 'legacy':                     # 加列之前进库的新版记录：没有 start_known，列记默认 0
                f.evidence(f'n_{sid}', written, sid=sid, tool='work_item', action='inspect',
                           at='2026-11-20T03:00:00.500Z')
            else:
                self.hook_call(written, sid, '2026-11-20T03:00:00.500Z', call=f'n_{sid}', action='inspect',
                               duration=duration)
            f.usage(f'{sid}@02:30', sid=sid, at='2026-11-20T02:30:00.000Z')
        db = sqlite3.connect(self.f.path)
        known = dict(db.execute("SELECT call_id, start_known FROM wi_evidence WHERE action <> ''"))
        db.close()
        self.assertEqual(known, {'n_one': 1, 'n_zero': 1, 'n_missing': 0, 'n_legacy': 0})
        self.assertEqual(self.rows(), {'one@02:30': written, 'zero@02:30': written,
                                       'missing@02:30': declared, 'legacy@02:30': declared})
        self.assertEqual(self.bases(), {'kernel': 2, 'unverified': 2})

    def test_an_old_format_resend_after_a_lost_ack_keeps_the_verified_start(self):
        """回归（PR #2006 审核第 3 轮 P1）：0 毫秒与缺 duration_ms 的新版 inspect 经真实 hook、抽取器进节点库，用
        ship.send 按 v5 上送，汇总库提交了、确认回执却丢了；此时 0 毫秒的会话旧写入归 kernel，02:30 的主线程用量归
        写入的 WI。节点回滚后按 v4 格式（没有 start_known）重发同一批未确认的行，汇总库照收，但已核验的 1 不改回 0：
        证据、诊断与归属都不变；缺 duration_ms 的会话始终开始未知，留在原声明的 WI。"""
        from pulse_meter import ship
        f = self.f
        declared, written = 'wi_20261121_001', 'wi_20261121_002'
        f.hook_deployed('2026-11-20T01:00:00.000Z')
        node_db = Path(self.tmp.name) / 'node' / 'node.sqlite'
        node = store.connect(node_db, node='ownermac')
        try:
            with store.transaction(node) as writer:
                for sid, duration in (('zero', 0), ('missing', None)):
                    f.evidence(f'd_{sid}', declared, sid=sid, at='2026-11-20T00:10:00.000Z')
                    f.evidence(f'old_{sid}', None, sid=sid, tool='work_item', at='2026-11-20T02:00:00.000Z',
                               until='2026-11-20T02:00:00.300Z')
                    f.session_write(sid, written, '2026-11-20T02:00:00.200Z', request_id=f'old.{sid}')
                    f.usage(f'{sid}@02:30', sid=sid, at='2026-11-20T02:30:00.000Z')
                    f._listed(written, True)
                    writer.put(*self.hook_row(written, sid, '2026-11-20T03:00:00.500Z', call=f'n_{sid}',
                                              action='inspect', duration=duration))
            v4 = None

            def lost_ack(data, _timeout):
                nonlocal v4
                ship.receive(f.path, data, peer='ownermac', allowed_peers={'ownermac'})
                head, rows = ship._decode(data)
                v4 = ship.encode({**head, 'schema': 'pulse_meter_batch/v4'},
                                 [{k: v for k, v in r.items() if k != 'start_known'} for r in rows])
                raise ship.ShipError('ack lost')
            self.assertEqual(ship.send(node_db, 'central', 'ownermac', transport=lost_ack)['error'], 'ack lost')
        finally:
            node.close()
        db = sqlite3.connect(f.path)
        known = "SELECT call_id, start_known FROM wi_evidence WHERE action <> ''"
        expected = {'n_zero': 1, 'n_missing': 0}
        self.assertEqual(dict(db.execute(known)), expected)
        attribution = {'zero@02:30': written, 'missing@02:30': declared}
        self.assertEqual(self.rows(), attribution)
        diagnostics = self.write_diagnostics()
        self.assertEqual(self.bases(), {'kernel': 1, 'unverified': 1})
        ship.receive(f.path, v4, peer='ownermac', allowed_peers={'ownermac'})     # 回滚的节点按 v4 重发
        self.assertEqual(dict(db.execute(known)), expected)
        db.close()
        self.assertEqual(self.rows(), attribution)
        self.assertEqual(self.write_diagnostics(), diagnostics)

    def test_sessions_without_new_hook_records_keep_kernel_writes_on_the_main_thread(self):
        """没有新版 hook 记录的会话（旧 hook 只记了 work_item 调用、没有 action）：内核写入照常切主线程，
        带不带 request_id 都一样。"""
        f, A, B, C = self.f, self.A, self.B, self.C
        f.evidence('d_old', A, sid='old_hook', at='2026-11-20T01:00:00.000Z')
        f.evidence('w_old', B, tool='work_item', sid='old_hook', agent_id='ag', at='2026-11-20T02:00:00.000Z',
                   until='2026-11-20T02:00:01.000Z')
        f.session_write('old_hook', B, '2026-11-20T02:00:00.500Z')
        f.session_write('old_hook', C, '2026-11-20T03:00:00.000Z', request_id='tool.c')
        f.usage('mid', sid='old_hook', at='2026-11-20T02:30:00.000Z')
        f.usage('after', sid='old_hook', at='2026-11-20T03:30:00.000Z')
        self.assertEqual(self.rows(), {'mid': B, 'after': C})
        self.assertEqual(self.bases(), {'kernel': 2})

    def test_transcript_claims_that_stay_evidence_after_the_cutover(self):
        """分界之后仍用的转写证据：CC 子代理首行 [WI: x] 标记，Pi 的声明。"""
        f, A, B = self.f, self.A, self.B
        f.evidence('d', A)
        f.claim('marker:s1:ag', B, scope='subagent', agent_id='ag')
        f.usage('sub', agent_id='ag', at='2026-11-20T05:00:00.000Z')
        f.claim('pi', B, runtime='pi', sid='p1')
        f.usage('pi', runtime='pi', sid='p1', at='2026-11-20T05:00:00.000Z')
        self.assertEqual(self.rows(), {'sub': B, 'pi': B})

    def test_sessions_before_the_cutover_and_on_nodes_without_records_keep_transcript_claims(self):
        """会话起点早于本节点首条记录的、所在节点还没有任何记录的，仍用转写声明（含声明待确认），新记录照样并入；
        分界由数据决定，两次读结果逐字相同。"""
        f, A, B = self.f, self.A, self.B
        f.claim('old', A, sid='old', at='2026-11-19T10:00:00.000Z')
        f.usage('old_start', sid='old', at='2026-11-19T11:00:00.000Z')
        f.evidence('new', B, sid='old', at='2026-11-20T01:00:00.000Z')
        f.usage('old_after', sid='old', at='2026-11-20T02:00:00.000Z')
        f.claim('pend', A, sid='old2', status='pending', at='2026-11-19T10:00:00.000Z')
        f.usage('old_pending', sid='old2', at='2026-11-19T11:00:00.000Z')
        f.claim('oracle', B, sid='o1', at='2026-11-20T01:00:00.000Z')
        f.usage('oracle', sid='o1', node='oracle-node-1', at='2026-11-20T02:00:00.000Z')
        rows = {e['event_id']: (e['wi'], e['unlinked_reason']) for e in f.events()}
        self.assertEqual(rows, {'old_start': (A, None), 'old_after': (B, None),
                                'old_pending': ('unassigned', 'declaration_pending'), 'oracle': (B, None)})
        self.assertEqual(json.dumps(f.events(), sort_keys=True), json.dumps(f.events(), sort_keys=True))

    def test_host_usage_without_a_turn_and_without_wi_evidence_is_undeclared(self):
        """Antigravity 等只有 Host 回合用量（没有回合号）、Relay 启动记录也没带 WI 的会话：没有任何 WI 证据，
        记未声明 WI，不是未关联；启动记录带了 WI 的照记该 WI。"""
        f, A = self.f, self.A
        for sid, wi in (('g1', None), ('g2', A)):
            f.launch('b' + sid, 'session_binding', sid=sid, runtime='agy', attempt_ref='a' + sid,
                     at='2026-11-20T01:00:00.000Z')
            f.launch('e' + sid, 'execution', runtime='agy', attempt_ref='a' + sid, agent='aki', wi=wi,
                     entrypoint='telegram', at='2026-11-20T01:00:00.000Z')
            f.usage(sid, runtime='agy', sid=sid, source='host', granularity='turn', turn_id='', cwd=None,
                    at='2026-11-20T02:00:00.000Z')
        rows = {e['event_id']: (e['wi'], e['state']) for e in f.events()}
        self.assertEqual(rows, {'g1': ('undeclared', 'undeclared'), 'g2': (A, 'known')})

    def test_kernel_writes_reach_an_agy_session_through_its_registered_conversation(self):
        """agy 会话只有 Host 用量、没有会话号：节点登记的对话号（native_sessions）接上它对内核的写入，
        按写入的切换点分段；没登记对话号的 agy 会话接不上，别的会话的写入也不误接。"""
        f, A, B = self.f, self.A, self.B
        conversation, other = '18fa6fab-87e5-43a5-97bc-6da2f575652e', '58eedafd-e6ac-41d7-95c7-b21eabbdb774'
        f._insert('native_sessions', {'node': 'ownermac', 'runtime': 'agy', 'session_ref': session('agy', conversation),
                                      'session_id': conversation})
        f.session_write(conversation, A, '2026-11-20T02:00:00.000Z', actor='aki')
        f.session_write(conversation, B, '2026-11-20T03:00:00.000Z', actor='aki')
        f.session_write(other, B, '2026-11-20T02:00:00.000Z', actor='bb')
        for event, sid, at in (('g1', conversation, '2026-11-20T01:00:00.000Z'),
                               ('g2', conversation, '2026-11-20T02:30:00.000Z'),
                               ('g3', conversation, '2026-11-20T03:30:00.000Z'),
                               ('bb', other, '2026-11-20T02:30:00.000Z')):
            f.usage(event, runtime='agy', sid=sid, source='host', granularity='turn', turn_id='', cwd=None, at=at)
        rows = {e['event_id']: (e['wi'], e['wi_source']) for e in f.events()}
        self.assertEqual(rows, {'g1': (A, 'holder_supplement'), 'g2': (A, 'holder_supplement'),
                                'g3': (B, 'holder_supplement'), 'bb': ('undeclared', 'undeclared')})

    def test_akis_agy_session_stays_on_the_wi_it_wrote(self):
        """生产样本（Aki 的 agy 会话）：只有 Host 回合用量、没有 hook 记录，经节点登记的对话号接上它对内核的写入，
        整段归 wi_20261112_293（持有补充）；导出带不带 request_id 结果都一样。"""
        f, wi = self.f, 'wi_20261112_293'
        conversation = '7c1f2a8e-3b4d-4e5f-8a9b-0c1d2e3f4a5b'
        f._insert('native_sessions', {'node': 'ownermac', 'runtime': 'agy', 'session_ref': session('agy', conversation),
                                      'session_id': conversation})
        f.session_write(conversation, wi, '2026-11-20T02:00:00.000Z', actor='aki', request_id='tool.aki1')
        f.session_write(conversation, wi, '2026-11-20T05:00:00.000Z', actor='aki')
        for event, at in (('g1', '2026-11-20T01:00:00.000Z'), ('g2', '2026-11-20T03:00:00.000Z'),
                          ('g3', '2026-11-20T06:00:00.000Z')):
            f.usage(event, runtime='agy', sid=conversation, source='host', granularity='turn', turn_id='', cwd=None,
                    at=at)
        rows = {e['event_id']: (e['wi'], e['wi_source']) for e in f.events()}
        self.assertEqual(rows, {g: (wi, 'holder_supplement') for g in ('g1', 'g2', 'g3')})

    def _legacy(self):
        db = sqlite3.connect(self.f.path)
        try:
            return db.execute("SELECT claim_id, wi, status FROM wi_claims_legacy ORDER BY claim_id").fetchall()
        finally:
            db.close()

    def _live(self, sql, *args):
        db = sqlite3.connect(self.f.path)
        db.execute(sql, args)
        db.commit()
        db.close()

    def test_legacy_claims_mirror_the_live_table_until_frozen(self):
        """回归：转写解析还在时 wi_claims 是唯一权威，每次打开汇总库 wi_claims_legacy 整表跟成它的镜像：迟到的补进，
        解析更正的照改，活表撤销的同步删掉，分界前后的会话都一样。写下冻结键（删转写解析前）后同步停止，
        活表的旧行没了，分界之前的会话照用副本。"""
        f, A, B, C = self.f, self.A, self.B, self.C
        f.claim('old', A, sid='old', at='2026-11-19T10:00:00.000Z')
        f.usage('old', sid='old', at='2026-11-19T11:00:00.000Z')
        f.claim('new', A, sid='new', at='2026-11-20T01:00:00.000Z')
        f.usage('new', sid='new', at='2026-11-20T02:00:00.000Z')
        self.assertEqual(self.rows(), {'old': A, 'new': 'undeclared'})
        self.assertEqual(self._legacy(), [('new', A, 'accepted'), ('old', A, 'accepted')])
        f.claim('late', B, sid='late', status='pending', at='2026-11-19T10:00:00.000Z')     # 迟到
        f.usage('late', sid='late', at='2026-11-19T11:00:00.000Z')
        self._live("UPDATE wi_claims SET wi=?, parser_version=1 WHERE claim_id='old'", C)      # 解析更正
        self.assertEqual(self.rows(), {'old': C, 'new': 'undeclared', 'late': 'unassigned'})
        self.assertEqual(self._legacy(), [('late', B, 'pending'), ('new', A, 'accepted'), ('old', C, 'accepted')])
        self._live("DELETE FROM wi_claims WHERE claim_id IN ('late', 'new')")                  # 撤销
        self.assertEqual(self.rows(), {'old': C, 'new': 'undeclared', 'late': 'undeclared'})
        self.assertEqual(self._legacy(), [('old', C, 'accepted')])
        self._live("INSERT INTO meta(key, value) VALUES(?, ?)", publish.LEGACY_FROZEN, AT)   # 停同步后删解析
        self._live("DELETE FROM wi_claims")
        self.assertEqual(self.rows(), {'old': C, 'new': 'undeclared', 'late': 'undeclared'})
        self.assertEqual(self._legacy(), [('old', C, 'accepted')])

    def test_a_retracted_claim_leaves_no_legacy_copy_across_batches(self):
        """回归（P1，第 2 轮）：CC 子代理标记与 Pi 声明先到、会话还没有用量，下一批来了分界之后的用量，再下一批活表撤销了声明：
        子代理与 Pi 会话都不再归被撤销的 WI。每批之间都发布一次（同步照跑）。"""
        f, A, B = self.f, self.A, self.B
        f.evidence('d', A)
        f.claim('marker:s1:ag', B, scope='subagent', agent_id='ag')
        f.claim('pi', B, runtime='pi', sid='p1')
        self.assertEqual(self.rows(), {})                                                   # 第 1 批：只有声明
        self.assertEqual([r[0] for r in self._legacy()], ['marker:s1:ag', 'pi'])
        f.usage('sub', agent_id='ag', at='2026-11-20T05:00:00.000Z')
        f.usage('pi', runtime='pi', sid='p1', at='2026-11-20T05:00:00.000Z')
        self.assertEqual(self.rows(), {'sub': B, 'pi': B})                                   # 第 2 批：分界之后的用量
        self._live("DELETE FROM wi_claims")                                                  # 第 3 批：撤销
        self.assertEqual(self.rows(), {'sub': A, 'pi': 'undeclared'})
        self.assertEqual(self._legacy(), [])

if __name__ == '__main__':
    unittest.main()
