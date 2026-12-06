"""「在办」看板：分组、计数守恒与卡住判据。"""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'Stats/exporter'))
from pulse_stats import wi_facts, work_board as b

NOW = datetime(2026, 10, 26, 0, tzinfo=timezone.utc)


def at(days=0, hours=0, minutes=0):
    return (NOW - timedelta(days=days, hours=hours, minutes=minutes)).isoformat()


def item(wi, status, updated, owner='pulse', holder=None, summary=None, created=None, main_only=False):
    return {'id': wi, 'title': wi + ' 标题\n第二行', 'owner': owner, 'holder': holder, 'status': status,
            'summary': summary, 'created_at': created or updated, 'updated_at': updated, 'closed_at': None,
            'main_only': main_only}


def contract(cid, status, steps, sender='hestia', recipients=('pulse',), next_step=None, main_only=False,
             purpose='GROK 周配额纳入 Stats。另附说明', deadline=None):
    value = {'contract_id': cid, 'kind': 'request', 'main_only': main_only, 'status': status,
             'offered_by': {'actor': sender, 'surface': 'surface_v1_local_macos'},
             'recipients': [{'actor': r} for r in recipients], 'purpose': purpose,
             'work_item_id': 'wi_20261015_422', 'work_item_title': '经营 PULSE 平台\n细节',
             'timeline': [{'at': when, 'action': action, 'actor': actor, **({'reason': why} if why else {})}
                          for when, action, actor, why in steps],
             'next': next_step, 'required': True, 'settled': status in ('withdrawn', 'rejected')}
    if deadline:
        value['deadline'] = deadline
    return value


def recipient(*actors, actions=('accept', 'reject')):
    return {'role': 'recipient', 'actors': list(actors), 'actions': list(actions)}


def requester(*actors, actions=('adopt',)):
    return {'role': 'requester', 'actors': list(actors), 'actions': list(actions)}


ITEMS = [
    item('wi_pulse_old', 'active', at(days=10), summary='PULSE 生产态标准 3：存量 WI 清零'),
    item('wi_pulse_new', 'active', at(hours=17)),
    item('wi_hestia_held', 'active', at(hours=3), owner='pulse', holder='hestia'),
    item('wi_hestia_draft', 'draft', at(days=4), owner='hestia'),
    item('wi_amanda', 'active', at(hours=7), owner='amanda'),
    item('wi_ken', 'stopped', at(hours=1), owner='ken'),
    item('wi_done', 'completed', at(hours=1)),
    item('wi_gone', 'terminated', at(hours=1)),
]
CONTRACTS = [
    contract('op_wait_old', 'pending', [(at(days=5), 'offered', 'hestia', None)], next_step=recipient('pulse'),
             main_only=True),
    contract('op_wait_new', 'pending', [(at(hours=5, minutes=59), 'offered', 'hestia', None)],
             next_step=recipient('pulse')),
    contract('op_back', 'returned', [(at(days=1), 'offered', 'pulse', None), (at(hours=2), 'returned', 'hestia', '部分成果')],
             sender='pulse', recipients=('hestia',), purpose='AGENTS.md 写明声明 WI',
             next_step=requester('pulse', actions=('resend', 'reassign', 'withdraw', 'adopt_partial'))),
    contract('op_done', 'completed', [(at(days=1), 'offered', 'pulse', None), (at(hours=4), 'completed', 'hestia', '已修')],
             sender='pulse', recipients=('hestia',), purpose='限制 HA 重复日志', next_step=requester('pulse')),
    contract('op_self', 'accepted', [(at(days=5), 'offered', 'hestia', None), (at(days=5), 'accepted', 'hestia', None)],
             recipients=('hestia',), purpose='WI632 子任务：手机调查', next_step=recipient('hestia', actions=('complete', 'return'))),
    contract('op_rejected', 'rejected', [(at(hours=3), 'offered', 'aki', None), (at(hours=2), 'rejected', 'pulse', '不归我')],
             sender='aki', purpose='请重取字幕'),
    contract('op_withdrawn', 'withdrawn', [(at(hours=3), 'offered', 'aki', None), (at(hours=2), 'withdrawn', 'aki', None)],
             sender='aki'),
]


def facts(items=ITEMS, contracts=CONTRACTS):
    return {'schema': wi_facts.SCHEMA, 'generated_at': at(minutes=5), 'namespace': 'n', 'items': list(items),
            'collaborations': list(contracts), 'unavailable_items': [], 'coverage': 'complete',
            'source': 'journal', 'read_only': True}


def board(document=None, now=NOW):
    rows = b.rows(document or facts(), now)
    head = rows[0]
    agents = [r for r in rows if r['kind'] == 'agent']
    entries = {r['id']: r for r in rows if r['kind'] in ('wi', 'contract')}
    return head, agents, entries, rows


def _legacy_next_text(step):
    """`work_board._next_text` before `groups` existed, verbatim."""
    if step is None:
        return '无需再处理'
    who = '、'.join(b._name(a) for a in step['actors'])
    role = '发起方 ' if step['role'] == 'requester' else ''
    return f"{role}{who}：可{'／'.join(b.OPTION[o] for o in step['actions'])}"


class WorkBoardTests(unittest.TestCase):
    def test_counts_are_conserved_and_every_item_appears_once(self):
        head, agents, entries, rows = board()
        in_flight = [i['id'] for i in ITEMS if i['status'] in b.IN_FLIGHT]
        shown = [c['contract_id'] for c in CONTRACTS if c['status'] != 'withdrawn']
        self.assertEqual((head['wi_total'], head['contract_total'], head['contracts_available']),
                         (len(in_flight), len(shown), True))
        ids = [r['id'] for r in rows if r['kind'] in ('wi', 'contract')]
        self.assertEqual(sorted(ids), sorted(in_flight + shown))
        self.assertEqual(sum(a['wi_count'] for a in agents), head['wi_total'])
        self.assertEqual(sum(a['contract_count'] for a in agents), head['contract_total'])
        self.assertNotIn('op_withdrawn', entries)
        # Agent rows precede exactly their own entries.
        current = None
        for row in rows[1:]:
            if row['kind'] == 'agent':
                current = row['agent']
            else:
                self.assertEqual(row['agent'], current)

    def test_contracts_go_to_whoever_moves_next_and_wis_to_their_holder(self):
        _, _, entries, _ = board()
        self.assertEqual(entries['op_wait_old']['agent'], 'pulse')        # recipient accepts
        self.assertEqual(entries['op_self']['agent'], 'hestia')           # recipient is working
        self.assertEqual(entries['op_back']['agent'], 'pulse')            # requester settles a hand-back
        self.assertEqual(entries['op_done']['agent'], 'pulse')            # requester adopts the result
        self.assertEqual(entries['op_rejected']['agent'], 'aki')          # no next step: requester
        self.assertEqual(entries['wi_hestia_held']['agent'], 'hestia')    # holder before owner
        self.assertEqual(entries['wi_amanda']['agent'], 'amanda')

    def test_one_line_per_item_with_direction_status_and_elapsed_time(self):
        _, _, entries, _ = board()
        wait = entries['op_wait_old']
        self.assertEqual((wait['line'], wait['status'], wait['main_only']), ('Hestia：GROK 周配额纳入 Stats', '待接 5 天', True))
        self.assertEqual((entries['op_back']['line'], entries['op_back']['status']), ('Hestia 交回：AGENTS.md 写明声明 WI', '交回待处理 2 时'))
        self.assertEqual((entries['op_done']['line'], entries['op_done']['status']), ('Hestia 完成：限制 HA 重复日志', '完成待采用 4 时'))
        self.assertEqual((entries['op_self']['line'], entries['op_self']['status']), ('自派：WI632 子任务：手机调查', '办理中 5 天'))
        self.assertEqual(entries['op_rejected']['status'], '已拒绝')
        self.assertEqual((entries['wi_pulse_old']['line'], entries['wi_pulse_old']['status']), ('PULSE 生产态标准 3：存量 WI 清零', '10 天没推进'))
        self.assertEqual((entries['wi_pulse_new']['line'], entries['wi_pulse_new']['status']), ('wi_pulse_new 标题', '17 时前'))
        self.assertEqual(entries['wi_hestia_draft']['status'], '草案 · 4 天没推进')
        self.assertEqual(entries['wi_ken']['status'], '已停 · 1 时前')
        # Evidence stays in the row for the expanded view.
        self.assertTrue(entries['op_back']['timeline'].splitlines()[-1].endswith('退回 · Hestia · 部分成果'))
        self.assertEqual(entries['op_back']['next'], '发起方 Pulse：可重发／改派／撤回／采用部分成果')
        self.assertEqual(entries['op_back']['work_item_title'], '经营 PULSE 平台')

    def test_recipients_with_different_answers_show_each_groups_actions(self):
        step = {'role': 'recipient', 'actors': ['amanda'], 'actions': ['reject'],
                'groups': [{'actors': ['amanda'], 'actions': ['reject']},
                           {'actors': ['hestia'], 'actions': ['complete', 'return']}]}
        row = b.contract_row(contract('op_mixed', 'accepted', [(at(hours=2), 'offered', 'pulse', None)],
                                      sender='pulse', recipients=('amanda', 'hestia'), next_step=step), NOW)
        self.assertEqual(row['next'], 'Amanda：可拒绝；Hestia：可完成／退回')
        self.assertEqual(row['agent'], 'amanda')
        # A Stats reader older than `groups` (its `_next_text`, kept verbatim
        # below) renders one real group: every action it shows is one that
        # recipient may give.
        self.assertEqual(_legacy_next_text(step), 'Amanda：可拒绝')

    def test_stuck_rules(self):
        _, _, entries, _ = board()
        stuck = {k for k, r in entries.items() if r['stuck']}
        self.assertEqual(stuck, {'op_wait_old', 'op_back', 'op_done', 'wi_pulse_old', 'wi_hestia_draft'})
        # Six hours to the minute pending, a deadline, seven versus eight days, three versus four days of draft.
        later = NOW + timedelta(minutes=2)
        _, _, entries, _ = board(now=later)
        self.assertTrue(entries['op_wait_new']['stuck'])
        due = contract('op_due', 'pending', [(at(minutes=10), 'offered', 'hestia', None)], next_step=recipient('pulse'),
                       deadline=at(minutes=1))
        edge = [item('wi_seven', 'active', at(days=7, hours=23)), item('wi_eight', 'active', at(days=8)),
                item('wi_draft3', 'draft', at(days=3, hours=23)), item('wi_draft4', 'draft', at(days=4))]
        _, _, entries, _ = board(facts(edge, [due]))
        self.assertEqual({k for k, r in entries.items() if r['stuck']}, {'op_due', 'wi_eight', 'wi_draft4'})

    def test_agents_with_stuck_items_first_then_most_recent_activity(self):
        _, agents, _, rows = board()
        self.assertEqual([a['agent'] for a in agents], ['pulse', 'hestia', 'ken', 'aki', 'amanda'])
        pulse = agents[0]
        self.assertEqual((pulse['wi_count'], pulse['contract_count'], pulse['stuck_count']), (2, 4, 4))
        self.assertEqual(pulse['summary'], '待接合同 2（最久 5 天） · 交回待处理 1 · 完成待采用 1 · 停滞 WI 1')
        self.assertEqual(next(a for a in agents if a['agent'] == 'amanda')['summary'], '最近 7 时前')
        # Within an Agent: stuck first, contracts before WIs, longest waiting first.
        order = [r['id'] for r in rows if r.get('agent') == 'pulse' and r['kind'] != 'agent']
        self.assertEqual(order, ['op_wait_old', 'op_back', 'op_done', 'wi_pulse_old', 'op_wait_new', 'wi_pulse_new'])

    def test_malformed_contracts_keep_the_work_items(self):
        for broken in ([{'contract_id': 'op_bad'}], [CONTRACTS[0], CONTRACTS[0]],
                       [contract('op_x', 'pending', [(at(), 'offered', 'hestia', None)], main_only='yes')], None):
            document = facts(contracts=broken or [])
            if broken is None:
                document.pop('collaborations')
            head, agents, entries, _ = board(document)
            self.assertEqual((head['contracts_available'], head['contract_total']), (False, 0))
            self.assertEqual(head['wi_total'], 6)
            self.assertFalse(any(r['kind'] == 'contract' for r in entries.values()))

    def test_wi_main_body_label_is_the_wis_own_and_matches_the_act_count(self):
        labelled = ITEMS + [item('wi_main', 'active', at(hours=2), owner='amanda', main_only=True),
                            item('wi_main_done', 'completed', at(hours=2), main_only=True)]
        document = facts(labelled)
        head, _, entries, _ = board(document)
        self.assertTrue(entries['wi_main']['main_only'])
        self.assertFalse(entries['wi_pulse_old']['main_only'])
        # A contract delivered only to the main session does not label any WI.
        self.assertTrue(entries['op_wait_old']['main_only'])
        self.assertFalse(any(r['main_only'] for r in entries.values()
                             if r['kind'] == 'wi' and r['id'] != 'wi_main'))
        self.assertEqual(head['main_total'], 1)
        self.assertEqual(head['main_total'], len(wi_facts.human_requests(document, NOW)))
        self.assertEqual(board()[0]['main_total'], 0)

    def test_first_sentence_is_one_line(self):
        self.assertEqual(b.first_sentence('第一句。第二句'), '第一句')
        self.assertEqual(b.first_sentence('上一行\n下一行'), '上一行')
        self.assertEqual(b.first_sentence('被内核截断的目的…'), '被内核截断的目的')
        self.assertEqual(len(b.first_sentence('长' * 200)), b.LINE_LIMIT)

    def test_children_follow_their_parent_nested_and_the_family_sorts_by_the_parent(self):
        def child(wi, parent, updated, **extra):
            return {**item(wi, 'active', updated, **extra), 'parent': parent}
        family = [
            item('wi_parent', 'active', at(hours=20)),
            item('wi_other', 'active', at(hours=10)),
            child('wi_child_new', 'wi_parent', at(hours=1)),
            child('wi_child_stuck', 'wi_parent', at(days=9)),        # stuck, still under its parent
            child('wi_grandchild', 'wi_child_new', at(hours=2)),
            child('wi_orphan', 'wi_parent_done', at(hours=5)),       # parent completed
            child('wi_away', 'wi_parent', at(hours=6), owner='amanda'),  # parent in another group
            {**item('wi_parent_done', 'completed', at(hours=1)), 'parent': None},
        ]
        head, agents, entries, rows = board(facts(family, []))
        order = [r['id'] for r in rows if r.get('agent') == 'pulse' and r['kind'] == 'wi']
        self.assertEqual(order, ['wi_parent', 'wi_child_stuck', 'wi_child_new', 'wi_grandchild',
                                 'wi_other', 'wi_orphan'])
        self.assertEqual({k for k, r in entries.items() if r['nested']},
                         {'wi_child_stuck', 'wi_child_new', 'wi_grandchild'})
        self.assertTrue(entries['wi_child_stuck']['stuck'])
        self.assertEqual((entries['wi_orphan']['parent'], entries['wi_orphan']['nested']), ('wi_parent_done', False))
        self.assertEqual((entries['wi_away']['parent'], entries['wi_away']['nested']), ('wi_parent', False))
        self.assertIsNone(entries['wi_parent']['parent'])
        # Children still count as WIs; the stuck child still counts as stuck.
        self.assertEqual(head['wi_total'], 7)
        self.assertEqual(sum(a['wi_count'] for a in agents), 7)
        self.assertEqual(agents[0]['stuck_count'], 1)

    def test_rows_without_parent_and_parent_cycles_still_show_once(self):
        loop = [{**item('wi_a', 'active', at(hours=1)), 'parent': 'wi_b'},
                {**item('wi_b', 'active', at(hours=2)), 'parent': 'wi_a'},
                item('wi_plain', 'active', at(hours=3))]
        head, _, entries, rows = board(facts(loop, []))
        self.assertEqual(sorted(r['id'] for r in rows if r['kind'] == 'wi'), ['wi_a', 'wi_b', 'wi_plain'])
        self.assertEqual((entries['wi_plain']['parent'], entries['wi_plain']['nested']), (None, False))

    def test_a_contract_names_the_parent_of_its_work_item(self):
        family = [item('wi_20261015_400', 'active', at(hours=3)),
                  {**item('wi_20261015_422', 'active', at(hours=2)), 'parent': 'wi_20261015_400'}]
        _, _, entries, _ = board(facts(family, CONTRACTS[:1]))
        self.assertEqual(entries['op_wait_old']['work_item_parent'], 'wi_20261015_400')
        _, _, entries, _ = board(facts(ITEMS, CONTRACTS[:1]))
        self.assertIsNone(entries['op_wait_old']['work_item_parent'])


PLAIN_WI = 'wi_20260720_001'
LABELLED_WI = 'wi_20260720_002'
OWNER_DECISION_MESSAGE = f'{PLAIN_WI} 的发布方式需要大鸟拍板\nA：今晚原生部署；B：等周末整批部署'
OWNER_DECISION_FIXTURE = Path(__file__).resolve().parent / 'fixtures' / 'owner-decision-request-snapshot.json'


def _app_fixture(snapshot):
    """导出快照里 App 主身入口用到的部分；其余键保持真实形状，供 Swift 夹具解码。"""
    keep = {b.METRIC_ID}
    return {
        'schema_version': snapshot['schema_version'], 'generated_at': snapshot['generated_at'],
        'expires_at': snapshot['expires_at'], 'baseline_version': snapshot['baseline_version'],
        'overall': snapshot['overall'],
        'capabilities': [c for c in snapshot['capabilities'] if c['id'] == 'notify.action_package'],
        'incidents': [], 'metrics': [m for m in snapshot['metrics'] if m['id'] in keep],
        'alerts': [a for a in snapshot['alerts'] if a['tier'] == 'act'],
        'alert_tiers': snapshot['alert_tiers'],
        'provenance': {'producer': snapshot['provenance']['producer'], 'source_revisions': {}, 'sources': []},
    }


class LiveBoardTests(unittest.TestCase):
    def test_live_snapshot_publishes_the_board_from_native_facts(self):
        from Stats.exporter.tests.test_live import LiveFixture, FakeRunner, ack_result, systemd_result, NOW as LIVE_NOW
        with tempfile.TemporaryDirectory() as temp:
            fixture = LiveFixture(Path(temp))
            path = Path(temp) / 'wi-facts-v1.json'
            document = facts()
            document['generated_at'] = (LIVE_NOW - timedelta(minutes=5)).isoformat()
            path.write_text(json.dumps(document))
            os.chmod(path, 0o600)
            fixture.paths = replace(fixture.paths, wi_facts=path)
            snapshot = json.loads(fixture.service(FakeRunner(ack=ack_result(), systemd=systemd_result())).render_json())
        metric = next(m for m in snapshot['metrics'] if m['id'] == b.METRIC_ID)
        self.assertEqual(metric['status'], 'available')
        head = metric['value'][0]
        self.assertEqual((head['wi_total'], head['contract_total']), (6, 6))
        self.assertFalse(any(m['id'] == 'automation.collaboration_contracts' for m in snapshot['metrics']))

    @staticmethod
    def _owner_decision_snapshot():
        """真实导出链路：非主身在办 WI 上一条两行 owner_decision（第二行是 A/B 决策）+ 一个主身 WI。

        记录形状照 Harness 结构化 escalation：ref_ids 显式点名 WI，另带经过/影响/建议。
        """
        from Stats.exporter.tests.test_live import LiveFixture, FakeRunner, ack_result, systemd_result, NOW as LIVE_NOW
        live_at = lambda **delta: (LIVE_NOW - timedelta(**delta)).isoformat()
        document = facts([
            dict(item(PLAIN_WI, 'active', live_at(hours=3)), title='普通在办 WI'),
            dict(item(LABELLED_WI, 'active', live_at(hours=2), owner='amanda', main_only=True), title='需大鸟拍板的 WI'),
        ], [])
        document['generated_at'] = live_at(minutes=5)
        decision = {
            'schema_version': '1.0', 'event_id': 'ev-owner-decision', 'event_type': 'escalation_event',
            'agent_id': 'pulse', 'severity': 'critical', 'match_label': 'red_line_flag',
            'occurred_at': live_at(hours=1), 'message': OWNER_DECISION_MESSAGE,
            'what_happened': '两种部署方式都已验证。', 'impact': None, 'suggested_action': '倾向 A。',
            'ref_ids': [PLAIN_WI, '/tmp/memo.md'], 'is_drill': False,
            'requires_human': True, 'human_decision_kind': 'owner_decision',
        }
        with tempfile.TemporaryDirectory() as temp:
            fixture = LiveFixture(Path(temp))
            path = Path(temp) / 'wi-facts-v1.json'
            path.write_text(json.dumps(document))
            os.chmod(path, 0o600)
            fixture.paths = replace(fixture.paths, wi_facts=path)
            fixture.alerts.joinpath(f'escalation_event-{LIVE_NOW:%Y-%m}.jsonl').write_text(
                json.dumps(decision) + '\n', encoding='utf-8')
            return json.loads(fixture.service(FakeRunner(ack=ack_result(), systemd=systemd_result())).render_json())

    def test_act_count_splits_into_main_body_rows_and_standalone_requests(self):
        """菜单 WI 数 act = 主身 WI 行（main_total）+ 不属于主身 WI 的独立请求。

        独立请求的导出带由来源证明的 work_item_id 与有界多行原文（detail），
        App 展开即可看到要决定什么；reason 仍是原来的一行摘要。
        """
        snapshot = self._owner_decision_snapshot()
        board = next(m for m in snapshot['metrics'] if m['id'] == b.METRIC_ID)['value']
        head = board[0]
        main_rows = [r for r in board if r['kind'] == 'wi' and r['main_only']]
        self.assertEqual(head['main_total'], 1)
        self.assertEqual([r['work_item_id'] for r in main_rows], [LABELLED_WI])
        self.assertFalse(next(r for r in board if r.get('id') == PLAIN_WI)['main_only'])

        act = [a for a in snapshot['alerts'] if a['tier'] == 'act']
        self.assertEqual(snapshot['alert_tiers']['act'], len(act))
        self.assertEqual(snapshot['alert_tiers']['act'], 2)
        main_ids = {r['work_item_id'] for r in main_rows}
        covered = [a for a in act if a.get('work_item_id') in main_ids]
        standalone = [a for a in act if a.get('work_item_id') not in main_ids]
        self.assertEqual(len(covered), head['main_total'])
        self.assertEqual(len(covered) + len(standalone), snapshot['alert_tiers']['act'])
        self.assertEqual(len(standalone), 1)
        request = standalone[0]
        self.assertEqual(request['work_item_id'], PLAIN_WI)
        second_line = OWNER_DECISION_MESSAGE.split('\n')[1]
        self.assertIn(second_line, request['detail'].split('\n'))
        self.assertIn('建议：倾向 A。', request['detail'])
        self.assertNotIn('影响', request['detail'])
        # 旧的一行摘要语义不变：只有首行。
        self.assertNotIn(second_line, request['reason'])
        self.assertNotIn(second_line, request['title'])
        self.assertEqual(snapshot['overall']['open_incident_count'], 0)
        action = next(c for c in snapshot['capabilities'] if c['id'] == 'notify.action_package')
        self.assertEqual(action['freshness']['state'], 'fresh')

        # App 侧回归读的夹具必须就是这条链路的导出，不能手写漂移。
        expected = json.loads(OWNER_DECISION_FIXTURE.read_text(encoding='utf-8'))
        exported = _app_fixture(snapshot)
        if os.environ.get('PULSE_REGENERATE_FIXTURES') == '1':
            OWNER_DECISION_FIXTURE.write_text(json.dumps(exported, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
        self.assertEqual(exported, expected)

    def test_act_detail_is_bounded_and_work_item_only_when_named(self):
        from pulse_stats import live_sources
        long = {'message': '第一行\n' + '长' * 2000}
        detail = live_sources._alert_detail(long)
        self.assertTrue(detail.startswith('第一行\n'))
        self.assertIn('原文已截断', detail)
        self.assertLessEqual(len(detail), live_sources.ALERT_DETAIL_CHARS + 40)
        self.assertIsNone(live_sources._alert_detail({'message': '  '}))
        named = live_sources._alert_work_item_id
        self.assertEqual(named({'ref_ids': ['wi_20260720_001', 'ho_20260720_001']}), 'wi_20260720_001')
        self.assertEqual(named({'work_item_id': 'wi_20260720_009', 'ref_ids': ['wi_20260720_001']}), 'wi_20260720_009')
        # 两个 WI、没有结构化字段、只在正文里提到：都不猜。
        self.assertIsNone(named({'ref_ids': ['wi_20260720_001', 'wi_20260720_002']}))
        self.assertIsNone(named({'message': 'wi_20260720_001 要决定'}))
        self.assertIsNone(named(None))

    def test_missing_escalation_shard_reports_requests_unverified_not_a_certain_zero(self):
        """WI facts 有效、当月 escalation 分片缺失：act=0、main_total=0，但请求来源标为未读全。

        App 用 notify.action_package 的新鲜度区分“确认没有请求”与“独立请求没读全”。
        """
        from Stats.exporter.tests.test_live import LiveFixture, FakeRunner, ack_result, systemd_result, NOW as LIVE_NOW
        document = facts([item('wi_20260720_001', 'active', (LIVE_NOW - timedelta(hours=3)).isoformat())], [])
        document['generated_at'] = (LIVE_NOW - timedelta(minutes=5)).isoformat()
        with tempfile.TemporaryDirectory() as temp:
            fixture = LiveFixture(Path(temp))
            path = Path(temp) / 'wi-facts-v1.json'
            path.write_text(json.dumps(document))
            os.chmod(path, 0o600)
            fixture.paths = replace(fixture.paths, wi_facts=path)
            for shard in fixture.alerts.glob('escalation_event-*.jsonl'):
                shard.unlink()
            snapshot = json.loads(fixture.service(FakeRunner(ack=ack_result(), systemd=systemd_result())).render_json())
        head = next(m for m in snapshot['metrics'] if m['id'] == b.METRIC_ID)['value'][0]
        self.assertEqual((head['main_total'], snapshot['alert_tiers']['act']), (0, 0))
        action = next(c for c in snapshot['capabilities'] if c['id'] == 'notify.action_package')
        self.assertNotEqual(action['freshness']['state'], 'fresh')
        self.assertIn('部分请求来源不可读', action['reason'])

if __name__ == '__main__':
    unittest.main()
