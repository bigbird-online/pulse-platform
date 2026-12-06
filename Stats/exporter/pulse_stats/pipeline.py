"""「产线 · PR审核与合并」：内核已登记、尚未合并或撤回的 PR，按当前环节排队。

只读 harness.stats_facts/v1 每个 WI 的 ``pull_request_pipeline``（内核导出的当前轮次与
该轮日志时间线）和 ``merged_pull_requests``（内核合并并读回的 PR），不另建状态账本，
不读 GitHub 开放 PR。登记被内核拒绝的 PR 不进日志，也就不在这里。

- 身份：仓库（不分大小写）+ PR 号只计一次；同号出现在多个 WI 时只留当前轮次登记最晚的
  那一行，其余计入历史。旧头与旧轮次本来就不在导出里。
- 环节：由内核状态与当前轮次的派审、审核、合并事实分出，见 ``stage``。没有当前派发的
  接收回执不说审核中；合并没读回成功不说已合并。
- 停留：从进入当前环节的那条日志时刻，算到导出的原观测时刻 ``generated_at``；找不到
  进入时刻就是未知，不拿 WI 年龄、登记或刷新时间代替。
- 来源：读不到或格式不对是 unavailable，旧内核没有该字段也是 unavailable（未接入）；
  有 WI 读不出是 partial（数量只是已读部分）；超过 75 分钟是 stale（旧记录，停留冻结在
  原观测时刻）；完整读到且没有在途才是确证的 0。
- 子 WI：每行的 ``work_item_parent`` 是所属 WI 的父 WI（内核 ``parent``），其余为 null。
- 在途与成本期间无关；最近合并按原观测时刻前 24 小时另列，不计入在途，也不代表部署或
  业务验收。

快照值是扁平行：第一行 ``pipeline`` 汇总，其后每件在途一行 ``pr``（显示顺序），最后是
``merged`` 行。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Tuple

from . import wi_facts
from .live_contract import DISPLAY_TZ

METRIC_ID = 'pipeline.pull_requests'
FIELD = 'pull_request_pipeline'
MERGED_WINDOW = timedelta(hours=24)
MERGED_LIMIT = 20
BUCKET_RANK = {'blocked': 0, 'working': 1, 'queued': 2}
CHECK_WAIT = {'checks_pending', 'checks_missing'}
MERGE_PENDING_STAGES = {'merge_queued', 'merge_readback', 'awaiting_checks', 'merge_retrying', 'merge_blocked'}
REVIEW_STAGES = {'awaiting_dispatch', 'reviewing', 'dispatch_blocked'}
# stage: (环节, 分档, 色调)
STAGES = {
    'awaiting_dispatch': ('待派审', 'queued', 'muted'),
    'reviewing': ('审核中', 'working', 'blue'),
    'dispatch_blocked': ('派审受阻', 'blocked', 'warn'),
    'changes_requested': ('待修改', 'blocked', 'warn'),
    'human_confirmation': ('需人类确认', 'blocked', 'warn'),
    'merge_queued': ('待合并', 'queued', 'muted'),
    'merge_readback': ('合并待读回', 'working', 'blue'),
    'awaiting_checks': ('等待检查', 'working', 'blue'),
    'merge_retrying': ('合并重试中', 'working', 'blue'),
    'merge_blocked': ('合并受阻', 'blocked', 'bad'),
    'checks_failed': ('检查失败', 'blocked', 'bad'),
    'merge_failed': ('合并失败', 'blocked', 'bad'),
    'merge_cancelled': ('合并已取消', 'blocked', 'bad'),
    'unrecognized': ('状态未识别', 'blocked', 'warn'),
}
REASONS = {
    'checks_pending': '检查未完成', 'checks_missing': '检查缺失或读不到', 'checks_failed': '检查失败',
    'merge_refused': 'GitHub 拒绝合并', 'merged_outside_kernel': 'GitHub 已在内核外合并',
    'merge_retry_exhausted': '合并重试耗尽', 'round_superseded': '轮次已被新提交取代',
}
STEPS = {
    'registered': '登记本轮提交', 'review_received': '审核会话接收', 'confirmed': '人类确认合并',
    'dispatch_requested': '请求派审', 'dispatch_started': '派审发出', 'dispatch_observed': '派审结果',
    'dispatch_retry_requested': '请求重试派审', 'dispatch_cancelled': '派审撤销',
    'merge_requested': '请求合并', 'merge_started': '合并尝试开始', 'merge_observed': '合并结果',
    'merge_retry_requested': '请求重试合并', 'merge_cancelled': '合并撤销',
}
WI_HOLD = {'draft': 'WI 仍是草案', 'stopped': 'WI 已停', 'transferring': 'WI 移交中'}


class PipelineError(ValueError):
    pass


def _date(value) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    return stamp.astimezone(timezone.utc) if stamp.tzinfo is not None else None


def _clock(value: Optional[datetime]) -> str:
    return value.astimezone(DISPLAY_TZ).strftime('%m-%d %H:%M') if value else '时间未知'


def _name(actor) -> str:
    text = str(actor or '')
    return text[:1].upper() + text[1:] if text else '负责人'


def stage(pr: Mapping) -> str:
    """The current phase of one row, from the core's own facts only."""
    status = pr['status']
    dispatch, merge = pr.get('dispatch'), pr.get('merge')
    if status == 'awaiting_review':
        if dispatch and dispatch.get('blocked'):
            return 'dispatch_blocked'
        # Only a receipt of the current dispatch attempt proves a review is under way.
        if dispatch and dispatch.get('received') and dispatch.get('status') in {
                'attempt_started', 'unknown', 'observed_success'}:
            return 'reviewing'
        return 'awaiting_dispatch'
    if status == 'changes_requested':
        return 'changes_requested'
    if status == 'human_confirmation_required':
        return 'human_confirmation'
    if status == 'merge_pending' and merge:
        effect = merge.get('status')
        if effect == 'requested':
            return 'merge_queued'
        if effect in {'attempt_started', 'unknown'}:
            return 'merge_readback'
        if effect == 'observed_absence':
            if merge.get('blocked'):
                return 'merge_blocked'
            return 'awaiting_checks' if merge.get('reason') in CHECK_WAIT else 'merge_retrying'
    return {'checks_failed': 'checks_failed', 'merge_failed': 'merge_failed',
            'cancelled': 'merge_cancelled'}.get(status, 'unrecognized')


def _last(timeline, *steps) -> Optional[str]:
    found = [s['at'] for s in timeline if s.get('step') in steps]
    return found[-1] if found else None


def _run_start(timeline, inside) -> Optional[str]:
    """Start of the trailing run in a merge-absence phase matching ``inside``.

    A new request leaves the phase. A retry request that the kernel marks as
    lifting a spent budget (``budget_exhausted``) ends 「合并受阻」 without a new
    observation: the round re-enters the phase its last reason names at the
    retry's own time, and later observations of the same phase keep that start.
    A retry while attempts remained changes no phase and keeps the start.
    """
    start, last = None, None
    for item in timeline:
        step = item.get('step')
        if step == 'merge_requested':
            start, last = None, None
        elif step == 'merge_retry_requested':
            if item.get('budget_exhausted') is True:
                start = item['at'] if last is not None and inside(last) else None
        elif step == 'merge_observed':
            last = item.get('reason')
            if inside(last):
                start = start or item['at']
            else:
                start = None
    return start


def entered_at(pr: Mapping, phase: str) -> Optional[str]:
    """When the round entered ``phase``, as the journal commit time of the event that put it there."""
    timeline = pr.get('timeline') or []
    if phase == 'awaiting_dispatch':
        mark, received = None, False
        for item in timeline:
            step = item.get('step')
            if step in {'registered', 'dispatch_retry_requested'}:
                mark, received = item['at'], False
            elif step == 'review_received':
                received = True
            elif step == 'dispatch_observed' and received:
                # The reviewer that received it ended without a result: back in the queue.
                mark, received = item['at'], False
        return mark
    if phase == 'reviewing':
        return _last(timeline, 'review_received')
    if phase == 'dispatch_blocked':
        return _last(timeline, 'dispatch_observed')
    if phase == 'changes_requested':
        return _last(timeline, 'reviewed')
    if phase == 'human_confirmation':
        # A reused or human-only round has no review event of its own: it entered at registration.
        return _last(timeline, 'reviewed', 'registered')
    if phase == 'merge_queued':
        return _last(timeline, 'merge_requested', 'merge_retry_requested')
    if phase == 'merge_readback':
        return _last(timeline, 'merge_started')
    if phase == 'awaiting_checks':
        return _run_start(timeline, lambda reason: reason in CHECK_WAIT)
    if phase == 'merge_retrying':
        return _run_start(timeline, lambda reason: reason not in CHECK_WAIT)
    if phase in {'merge_blocked', 'checks_failed', 'merge_failed'}:
        return _last(timeline, 'merge_observed')
    if phase == 'merge_cancelled':
        return _last(timeline, 'merge_cancelled')
    return None


def _review_text(pr: Mapping, phase: str) -> Tuple[str, str]:
    review, current = pr.get('review'), pr['round']
    if review is None:
        if phase == 'reviewing':
            return f'第{current}轮 · 审核中', '已接收当前派发，尚无结论；不预测结果和完成时间。'
        if not pr.get('review_requested'):
            return f'第{current}轮 · 不派审', '本轮由人类确认决定，内核不派独立审核。'
        return f'第{current}轮 · 未取得结论', '没有当前派发的有效接收回执，不说审核中。'
    verdict = '通过' if review.get('passed') else '未通过'
    score = f" · {review['score']}分" if review.get('score') is not None else ''
    note = '同一提交重新登记，沿用原审核结论，不算新一轮。' if review.get('reused') else '当前有效提交的独立审核结论。'
    return f"第{review.get('round') or pr['reviewed_rounds']}轮审核 · {verdict}{score}", note


def _checks_text(pr: Mapping) -> Tuple[str, str]:
    checks = pr.get('checks')
    if not checks:
        return '未读到', '内核在发送合并前读取当前提交的检查；尚未读到时不当作通过或失败。'
    state = checks.get('state')
    override = '；人类确认越过了检查' if checks.get('overridden') else ''
    if state == 'not_required':
        return '无适用检查', '本次变更没有选中的检查' + override + '。'
    parts = [f"{label} {checks[key]}" for key, label in (('failed', '失败'), ('pending', '未完成'), ('passed', '通过'))
             if checks.get(key)]
    names = checks.get('failed_names') or checks.get('pending_names') or []
    note = ('、'.join(names) if names else '内核合并前读到的当前提交检查') + override
    return ' · '.join(parts) or '未读到', note


def _dispatch_text(pr: Mapping) -> str:
    dispatch = pr.get('dispatch')
    if dispatch is None:
        return '无派审记录' if pr.get('review_requested') or pr.get('review') else '本轮不派审'
    if dispatch.get('blocked'):
        return f"受阻：派发重试耗尽（已派 {dispatch['attempts']} 次）"
    received = '已接收当前派发' if dispatch.get('received') else '当前派发未见接收回执'
    return f"已派 {dispatch['attempts']} 次 · {received}" if dispatch['attempts'] else '已请求，尚未派发'


def _blocker(pr: Mapping, phase: str, owner: str) -> Tuple[str, str]:
    author = _name(pr.get('author'))
    merge, checks, review = pr.get('merge') or {}, pr.get('checks') or {}, pr.get('review') or {}
    reason = REASONS.get(merge.get('reason') or '', merge.get('reason') or '原因未读到')
    if phase == 'awaiting_dispatch':
        dispatch = pr.get('dispatch') or {}
        waiting = f"已派 {dispatch['attempts']} 次，未见接收" if dispatch.get('attempts') else '等待派审'
        return waiting, '内核：按原节奏派发审核'
    if phase == 'reviewing':
        return '审核已接收', '审核会话：交回评分'
    if phase == 'dispatch_blocked':
        return '派审重试耗尽', f'{_name(owner)}：查明后重试派审'
    if phase == 'changes_requested':
        score = f" · {review['score']}分" if review.get('score') is not None else ''
        return f'审核未通过{score}', f'{author}：修改后登记新提交'
    if phase == 'human_confirmation':
        why = '已满三轮审核' if pr.get('review_block') == 'three_rounds' or pr['reviewed_rounds'] >= 3 else '需人类决定'
        return why, '你：决定是否确认合并（常设合并授权可代）'
    if phase == 'merge_queued':
        return '合并已请求，未发送', '内核：发送合并'
    if phase == 'merge_readback':
        # The attempt starts before the check gate and the send itself: it proves no send.
        return '合并尝试已开始，发送状态待核对', '内核：读回原结果，不重发'
    if phase == 'awaiting_checks':
        count = checks.get('pending')
        return (f'{count}项检查未完成' if count else reason), '检查完成后内核续办'
    if phase == 'merge_retrying':
        return reason, '内核：按退避重试'
    if phase == 'merge_blocked':
        return '合并重试耗尽', f'{_name(owner)}：查明后重试合并'
    if phase == 'checks_failed':
        count = checks.get('failed')
        return (f'{count}项检查失败' if count else '检查失败'), f'{author}：修复后登记新提交'
    if phase in {'merge_failed', 'merge_cancelled'}:
        return reason, f'{author}：重新登记或撤回'
    return f"内核状态 {pr['status']}", 'Pulse：核对内核状态'


def _timeline_text(pr: Mapping) -> str:
    lines = []
    if pr.get('timeline_omitted'):
        lines.append(f"（中间 {pr['timeline_omitted']} 条略）")
    for item in pr.get('timeline') or []:
        step = item.get('step')
        if step == 'reviewed':
            text = '审核' + ('通过' if item.get('passed') else '未通过') + (
                f" · {item['score']}分" if item.get('score') is not None else '')
        else:
            text = STEPS.get(step, str(step))
            if item.get('outcome'):
                text += f" · {item['outcome']}" + (f" · {REASONS.get(item['reason'], item['reason'])}"
                                                   if item.get('reason') else '')
        lines.append(f"{_clock(_date(item.get('at')))} {text}")
    return '\n'.join(lines)


def _in_flight(pr: Mapping, phase: str, wi_status: str) -> bool:
    if pr['status'] in {'merged', 'withdrawn'} or wi_status == 'terminated':
        return False
    # A completed WI still lets an open merge read back; nothing else moves there.
    return wi_status != 'completed' or phase in MERGE_PENDING_STAGES


def pr_row(item: Mapping, pr: Mapping, observed: datetime) -> Optional[Dict[str, object]]:
    phase = stage(pr)
    if not _in_flight(pr, phase, item['status']):
        return None
    label, bucket, tone = STAGES[phase]
    blocker, step = _blocker(pr, phase, item['owner'])
    hold = WI_HOLD.get(item['status'])
    if hold and (phase in REVIEW_STAGES or phase in MERGE_PENDING_STAGES):
        # The core advances neither review nor merge on a WI that is not active.
        bucket, tone, blocker, step = 'blocked', 'warn', hold + '，内核暂不推进', f"{_name(item['owner'])}：恢复 WI"
    entry = entered_at(pr, phase)
    entered = _date(entry)
    dwell = int((observed - entered).total_seconds()) if entered and entered <= observed else None
    review, review_note = _review_text(pr, phase)
    checks, checks_note = _checks_text(pr)
    title = item['title'].splitlines()[0] if item['title'] else item['id']
    repository = str(pr['repository'])
    basis = f"内核状态 {pr['status']}" + (f" · 合并 {pr['merge']['status']}" if pr.get('merge') else '')
    basis += ('；停留自 ' + _clock(entered) + ' 进入本环节，算到原观测 ' + _clock(observed) if dwell is not None
              else '；缺进入本环节的准确时刻，停留未知，不以登记、WI 年龄或刷新时间代替')
    return dict(
        kind='pr', id=f"{repository.lower()}#{pr['number']}", repository=repository,
        repo_name=repository.split('/')[-1], number=pr['number'], work_item_id=item['id'],
        work_item_title=title[:64], work_item_parent=item.get('parent'), owner=item['owner'], author=str(pr.get('author') or ''),
        wi_status=item['status'], stage=phase, phase=label, bucket=bucket, tone=tone,
        round=pr['round'], reviewed_rounds=pr['reviewed_rounds'], superseded_rounds=pr['round'] - 1,
        head_sha=pr['head_sha'], blocker=blocker, next=step,
        entered_at=entered.isoformat() if entered else None, dwell_seconds=dwell,
        review=review, review_note=review_note, checks=checks, checks_note=checks_note,
        dispatch=_dispatch_text(pr), timeline=_timeline_text(pr), basis=basis)


def merged_rows(facts: Mapping, observed: datetime) -> Tuple[List[Dict[str, object]], int, int]:
    """Kernel merges read back within 24 hours before the observation; (rows, count, time unknown)."""
    rows, unknown = [], 0
    for item in facts['items']:
        for pr in item.get('merged_pull_requests') or []:
            at = _date(pr.get('observed_at'))
            if at is None:
                merged = _date(pr.get('merged_at'))
                unknown += bool(merged and observed - MERGED_WINDOW <= merged <= observed)
                continue
            if not observed - MERGED_WINDOW <= at <= observed:
                continue
            title = item['title'].splitlines()[0] if item['title'] else item['id']
            rows.append(dict(
                kind='merged', id=f"merged:{str(pr['repository']).lower()}#{pr['number']}",
                repository=pr['repository'], repo_name=str(pr['repository']).split('/')[-1],
                number=pr['number'], work_item_id=item['id'], work_item_title=title[:64],
                work_item_parent=item.get('parent'), owner=item['owner'],
                observed_at=at.isoformat(), merged_at=pr.get('merged_at'), score=pr.get('score'),
                reviewed_rounds=pr.get('reviewed_rounds'), decision=pr.get('decision'),
                head_sha=pr.get('head_sha'), merge_commit=pr.get('merge_commit')))
    rows.sort(key=lambda r: (r['observed_at'], r['id']), reverse=True)
    return rows[:MERGED_LIMIT], len(rows), unknown


def _summary(status, reason, observed, now, **counts) -> Dict[str, object]:
    stale = int((now - observed).total_seconds() // 60) if observed and status == 'stale' else None
    base = dict(kind='pipeline', id='pipeline', status=status, reason=reason,
                observed_at=observed.isoformat() if observed else None, stale_minutes=stale,
                active_count=None, blocked_count=None, working_count=None, queued_count=None,
                count_exact=False, unreadable_work_items=None, history_count=None,
                merged_count=None, merged_time_unknown=None, merged_window_hours=24)
    base.update(counts)
    return base


def rows(facts: Optional[Mapping], reason: Optional[str], now: datetime) -> List[Dict[str, object]]:
    """Validated facts (or None with the loader's reason) to ordered card rows."""
    if facts is None:
        return [_summary('unavailable', reason or 'source_not_configured', None, now)]
    observed = _date(facts.get('generated_at'))
    if observed is None:
        raise PipelineError('observation time required')
    stale = reason == 'wi_facts_stale' or now - observed > wi_facts.MAX_AGE
    try:
        merged, merged_count, merged_unknown = merged_rows(facts, observed)
        items = facts['items']
        if any(FIELD not in item for item in items):
            # An older core exports merges but no pipeline: in flight is unknown, merges still read.
            return [_summary('unavailable', 'core_export_without_pull_request_pipeline', observed, now,
                             merged_count=merged_count, merged_time_unknown=merged_unknown), *merged]
        # A repository and number the core merged and read back is out of flight on every WI,
        # whether or not the merge falls in the 24-hour list.
        landed = {f"{str(pr['repository']).lower()}#{pr['number']}"
                  for item in items for pr in item.get('merged_pull_requests') or []}
        chosen: Dict[str, Tuple[str, Dict[str, object]]] = {}
        history = 0
        for item in items:
            for pr in item[FIELD]:
                history += max(0, int(pr['round']) - 1)
                row = pr_row(item, pr, observed)
                if row is None or row['id'] in landed:
                    history += 1
                    continue
                registered = max((s['at'] for s in pr.get('timeline') or [] if s.get('step') == 'registered'),
                                 default='')
                previous = chosen.get(row['id'])
                if previous is not None:
                    # One repository and number counts once: the later current registration wins.
                    history += 1
                    if previous[0] >= registered:
                        continue
                chosen[row['id']] = (registered, row)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise PipelineError('invalid pull request pipeline facts') from exc
    active = [row for _, row in chosen.values()]
    active.sort(key=lambda r: (BUCKET_RANK[r['bucket']], r['entered_at'] is None, r['entered_at'] or '', r['id']))
    partial = facts.get('coverage') != 'complete'
    status = 'stale' if stale else 'partial' if partial else 'complete'
    summary = _summary(
        status, 'wi_facts_stale' if stale else 'work_items_unreadable' if partial else None, observed, now,
        active_count=len(active), count_exact=status == 'complete',
        blocked_count=sum(r['bucket'] == 'blocked' for r in active),
        working_count=sum(r['bucket'] == 'working' for r in active),
        queued_count=sum(r['bucket'] == 'queued' for r in active),
        unreadable_work_items=len(facts.get('unavailable_items') or []), history_count=history,
        merged_count=merged_count, merged_time_unknown=merged_unknown)
    return [summary, *active, *merged]


def collect(path: Optional[Path], facts: Optional[Mapping], reason: Optional[str],
            now: datetime) -> List[Dict[str, object]]:
    """Card rows from the collection's WI facts; stale facts are re-read as old records."""
    if facts is None and reason == 'wi_facts_stale':
        facts, _ = wi_facts.load(path, now, max_age=None)
    try:
        return rows(facts, reason, now)
    except PipelineError:
        return [_summary('unavailable', 'invalid_pull_request_pipeline', _date((facts or {}).get('generated_at')),
                         now)]
