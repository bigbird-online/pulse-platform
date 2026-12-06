"""Project selected automation services from native facts, never from probe heartbeats."""
from __future__ import annotations
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import json
import re
import subprocess
import unicodedata
from pathlib import Path
from .automation_source import catalog, catalog_digest, gather, SCHEMA, SITES as SOURCE_SITES
from .automation_layout import category, family_plan, groups, plan_lines, plan_text, schedule_zone
from .agent_day import REPOSITORIES
from .live_contract import DISPLAY_TZ

METRIC_ID = 'automation.tasks'
MAX_AGE = 2700
# A peer stamps its own observation; its clock may lead this reader's slightly.
CLOCK_SKEW = timedelta(seconds=5)
# Relay claims a due slot at its cron instant and persists the claim (`currentRun`)
# within its 200 ms state debounce; a slot it could not claim then (maintenance
# barrier, restart) is claimed by its missed-run reconciliation, which runs every
# 60 s (Relay DEFAULT_MISSED_RUN_RECONCILE_INTERVAL_MS). Within this window after
# a slot, a round without a receipt or a recorded run is still starting.
START_WINDOW = timedelta(seconds=61)
SITES = set(SOURCE_SITES)
# Family row ids, as the service map names them.
INBOX_ID = 'collab-inbox'
DELIVER_ID = 'collab-deliver'
REVIEW_ID = 'pr-review-dispatch'
# A round in progress is not a missed round.
RUNNING = {'执行中', '排队中'}
# This round still running or not yet started, the round right before it on time (7.1).
ON_TIME_RUNNING = '上轮按时 · 本轮执行中'
ON_TIME_QUEUED = '上轮按时 · 本轮排队中'
ON_TIME = {ON_TIME_RUNNING, ON_TIME_QUEUED}
UNCHECKED = '已执行 · 未核验'
DUE = '未到时间'
SKIPPED = '本轮跳过（有据）'
NOT_PERMITTED = '未获许可'
# A standing platform gap is one sentence of the row's own reason, read when the row opens.
NO_CHECK = '未配业务结果检查，只能确认程序跑完'
NO_CAPTION_RECEIPT = '本轮未读到飞书说明文字回执，只能确认文档送达'
CAPTION_FAILED = '文档已发出，说明文字发送失败'
# Neither a due slot nor a first round still ahead can be confirmed.
UNKNOWN_SLOT = '启用时刻未知、计划无法解析或八天计划投影内找不到已到时点，不能确认本轮时点；'
# A one-time moment has passed with neither a receipt nor a claim of its run.
ONCE_UNSEEN = '时刻已过，未见运行记录'


def family_members(valid, family):
    """Job id -> (label, owner) for every job a family row folds, from the service map's rule.

    `named`: every job whose id matches; an owner unlike the id prefix is a conflict.
    `permitted_own`: only an Agent's own, permitted job; any other keeps its own row.
    """
    pattern = re.compile(family['pattern'])
    members = {}
    for source in valid.values():
        for job in source['jobs']:
            match = pattern.fullmatch(job.get('id') or '')
            if match is None:
                continue
            label = family['label'].format(*match.groups(), agent=_name(match[1]))
            if family['admit'] == 'named':
                members[job['id']] = (label, match[1])
            elif (match[1] == job.get('owner') and isinstance(source.get('execution_control'), dict)
                  and _permitted(source, job)):
                members[job['id']] = (label, job['owner'])
    return members


def date(value):
    if not isinstance(value, str):
        raise ValueError('missing timestamp')
    stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if stamp.tzinfo is None:
        raise ValueError('unqualified timestamp')
    return stamp.astimezone(timezone.utc)


def fetch():
    """Read this node in process and each registered peer over its Stats identity."""
    try:
        return gather(Path.home())
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _field(text, minimum, maximum):
    result = set()
    for part in text.split(','):
        pieces = part.split('/')
        if len(pieces) > 2:
            raise ValueError('unsupported cron')
        span = pieces[0]
        step = int(pieces[1]) if len(pieces) == 2 else 1
        if step <= 0:
            raise ValueError('invalid cron step')
        if span == '*':
            lo, hi = minimum, maximum
        elif '-' in span:
            lo, hi = map(int, span.split('-'))
        else:
            lo = hi = int(span)
        if not minimum <= lo <= hi <= maximum:
            raise ValueError('invalid cron range')
        result.update(range(lo, hi + 1, step))
    return result


@lru_cache(maxsize=64)
def slots(expr, tz, minute, floor):
    """Bounded projection of the installed numeric five-field schedule, not a scheduler.

    Unsupported calendars are unknown; no guessed default cadence or manual backfill.
    Iterate UTC instants so repeated or nonexistent local times remain real instants.
    Returns the last and next slots and whether the last one is settled: found,
    or no slot between the activation floor and `minute` because the scan
    reached the floor. A floor beyond the scan leaves the last slot unknown.
    """
    fields = expr.split()
    if len(fields) != 5:
        raise ValueError('unsupported cron')
    allowed = [_field(t,*bounds) for t,bounds in zip(fields,((0,59),(0,23),(1,31),(1,12),(0,7)))]
    zone = schedule_zone(tz)
    if zone is None:
        raise ValueError('unknown schedule zone')
    now = date(minute)
    start = date(floor)
    def matches(stamp):
        local = stamp.astimezone(zone)
        dow = (local.weekday() + 1) % 7
        dom_ok, dow_ok = local.day in allowed[2], dow in allowed[4] or (dow == 0 and 7 in allowed[4])
        day_ok = dom_ok or dow_ok if fields[2] != '*' and fields[4] != '*' else dom_ok and dow_ok
        return local.minute in allowed[0] and local.hour in allowed[1] and local.month in allowed[3] and day_ok
    last, upcoming, floored = None, None, False
    for offset in range(8*24*60 + 1):
        if last is None and not floored:
            prior = now - timedelta(minutes=offset)
            if prior < start:
                floored = True
            elif matches(prior):
                last = prior
        if upcoming is None:
            future = now + timedelta(minutes=offset + 1)
            if future >= start and matches(future):
                upcoming = future
        if upcoming is not None and (last is not None or floored):
            break
    return last, upcoming, last is not None or floored


def _at(job):
    """A one-time job's moment as written, or None for a recurring job or an unknown plan."""
    schedule = job.get('schedule')
    return schedule.get('at') if isinstance(schedule, dict) else None


# Triggers of the schedule itself; only they run a one-time job's round.
SCHEDULED_TRIGGERS = ('cron', 'reconcile')


def _once_round(job, run):
    """Whether `run` is a one-time job's round: this definition, exactly its moment, started by the schedule."""
    try:
        return (isinstance(run, dict) and run.get('trigger') in SCHEDULED_TRIGGERS
                and run.get('definitionHash') == job['state'].get('definitionHash')
                and date(run.get('scheduledFor')) == date(_at(job)))
    except ValueError:
        return False


def _once_waiting(job, now):
    """The deferred receipt a one-time row stands for while its round waits or is retried, or None.

    Only the round's own receipt (`_once_round`: this definition, exactly the
    moment, started by the schedule), current and deferred, of an enabled job
    whose definition is verified. The row then shows 「等待重试」, or 排队中 /
    执行中 when the live run is that round's retry; a live run of anything else
    changes neither. `stage` decides the wait and `shown_run` leaves the receipt
    out of what is owed by this one call, so both judge the same record.
    """
    if _at(job) is None or not job.get('enabled') or not job.get('definition_verified'):
        return None
    raw, _, _, _, stale = _round(job, now)
    return raw if raw is not None and not stale and raw.get('deferred') and _once_round(job, raw) else None


def _receipt(job, now):
    state = job['state']
    raw = state.get('lastResult')
    if not isinstance(raw, dict) or not raw.get('runId') or raw.get('definitionHash') != state.get('definitionHash'):
        return None
    try:
        if not date(state['activatedAt']) <= date(raw['startedAt']) <= date(raw['finishedAt']) <= _clock(job, now):
            return None
        if raw.get('status') not in ('ok','error','timeout'):
            return None
    except (KeyError, ValueError):
        return None
    return raw




def _clock(job, now):
    """The instant the node's scheduler state was read; receipts, the due slot and the next slot
    are all judged there, not at the later render."""
    try:
        return date(job['observed_at'])
    except (KeyError, ValueError):
        return now


def _round(job, now):
    """This definition's receipt, the due and next slots, whether the due slot is known,
    and whether the receipt is not proven to be this round's.

    The due slot is the one at the source's own observation: a slot that
    falls after the read, while peers are still being read, has no facts yet.
    It is known only where the projection settles it; with `due` None it then
    means no slot since activation. An unknown activation, plan, or a last
    slot beyond the projection leaves it unknown, and then no receipt is this round's.
    """
    state = job['state']
    raw = _receipt(job, now)
    floor = state.get('activatedAt')
    clock = _clock(job, now)
    try:
        if date(floor) > clock:
            raise ValueError('future activation')
        if _at(job) is not None:
            # A one-time job is a plan of one slot, its moment; a zone outside the contract is an unknown plan.
            if schedule_zone(job['schedule'].get('tz')) is None:
                raise ValueError('unknown schedule zone')
            at = date(_at(job))
            due, upcoming, known = (at if at <= clock else None), (at if at > clock else None), True
        else:
            due, upcoming, known = slots(job['schedule']['expr'], job['schedule']['tz'],
                clock.replace(second=0, microsecond=0).isoformat(), floor)
    except (ValueError, KeyError, TypeError):
        due = upcoming = None
        known = False
    try:
        stale = raw is not None and (not known or due is not None and (
            not raw.get('scheduledFor') or date(raw['scheduledFor']) < due))
    except ValueError:
        stale = True
    return raw, due, upcoming, known, stale


def _round_before(job, raw, due):
    """Whether the last receipt is exactly the round of the plan's slot right before `due`.

    Otherwise a job whose period is shorter than the start window would look
    like it is starting with its scheduler stopped, and an older receipt would
    stand in for a round never claimed. A first round after activation, or a
    previous slot beyond the bounded projection (e.g. a monthly plan), cannot
    be confirmed. A receipt names no trigger source: a cron or reconciliation
    run records its slot, an event run the minute it started, a manual run
    none. So the receipt is that round's only where `scheduledFor` is exactly
    that slot; an event run between two slots is no round's.
    """
    if raw is None or due is None or _at(job) is not None:
        # A one-time job has no round before its moment to have been the last one.
        return False
    try:
        before, _, _ = slots(job['schedule']['expr'], job['schedule']['tz'],
            (due - timedelta(minutes=1)).isoformat(), job['state']['activatedAt'])
        return before is not None and date(raw['scheduledFor']) == before
    except (KeyError, TypeError, ValueError):
        return False


def _starting(job, raw, due, now):
    """Whether the due slot is still inside its start window with the round before it received."""
    return due is not None and _clock(job, now) < due + START_WINDOW and _round_before(job, raw, due)


def _before_on_time(job, raw, due, now, spec):
    """Whether the round right before `due` has its own receipt and is green, judged at its own slot.

    The same rules as any round apply (delivery, checks, declared skips), read
    as the state stood just before `due`; a round that ended after `due` is
    not yet in it, so it is not on time.
    """
    if not _round_before(job, raw, due):
        return False
    prior = dict(job, current_run_live=False, observed_at=(due - timedelta(microseconds=1)).isoformat(),
                 state={k: v for k, v in job['state'].items() if k != 'currentRun'})
    color, status = stage(prior, now, spec)[:2]
    return color == 'green' and status != DUE


def outcome(result):
    """The producer's own failure kind for one receipt."""
    if result.get('status') == 'timeout':
        return '执行超时'
    if result.get('deliveryStatus') == 'failed':
        return '交付失败'
    return '核验失败' if result.get('verifyStatus') == 'failed' else '执行失败'


# A live run that is not a one-time job's round is said apart from the round.
OTHER_RUN = '另有一次运行仍在进行，不属本轮（旧定义、其他时刻或非计划触发）'


def stage(job, now, spec=None):
    """This round's colour, status text, detail, latest result timestamp, next plan.

    Only the current definition's current round speaks here; earlier unsettled
    rounds and history gaps are `history`, never this status. A one-time job's
    round is in flight only when the live run is that round (`_once_round`).
    """
    if (job.get('enabled') and job.get('current_run_live') and _at(job) is not None
            and not _once_round(job, job['state'].get('currentRun'))):
        color, status, reason, latest, next_at = _stage(dict(job, current_run_live=False), now, spec)
        return color, status, '；'.join(part for part in (reason, OTHER_RUN) if part), latest, next_at
    return _stage(job, now, spec)


def _stage(job, now, spec):
    spec = spec or {}
    state = job['state']
    if not job['enabled'] and job.get('current_run_live'):
        return 'orange','暂停后仍有运行','暂停配置不等于上一轮已停止；本次观察不干预在途执行。',None,None
    if not job['enabled']:
        return 'gray','暂停待恢复','',None,None
    if not job.get('definition_verified'):
        # The reader names a missing check dependency; it never stands in for a match.
        reason = job.get('definition_reason')
        return 'orange','配置待核验',reason if isinstance(reason,str) and reason else '尚不能确认运行记录属于当前任务定义。',None,None
    raw, due, upcoming, known, stale = _round(job, now)
    latest = raw.get('finishedAt') if raw else None
    next_at = upcoming.isoformat() if upcoming else None
    if job.get('current_run_live'):
        # On time only for this slot's own run with the round right before it received and green.
        current = state.get('currentRun') or {}
        queued = current.get('phase') == 'queued'
        try:
            this_slot = due is not None and date(current.get('scheduledFor')) == due
        except ValueError:
            this_slot = False
        if this_slot and _before_on_time(job, raw, due, now, spec):
            return 'green',ON_TIME_QUEUED if queued else ON_TIME_RUNNING,'',latest,next_at
        return 'orange','排队中' if queued else '执行中','',latest,next_at
    if raw and not stale and raw.get('deferred') and (_at(job) is None or _once_waiting(job, now) is not None):
        # Relay marks a round deferred only while its slot is planned to run again;
        # a one-time job's wait is only its round's own receipt.
        return 'orange','等待重试','',latest,next_at
    if raw and not stale and raw['status'] in ('error','timeout'):
        return 'red',outcome(raw),CAPTION_FAILED if raw.get('captionStatus') == 'failed' else '',latest,next_at
    if stale or (raw is None and due is not None):
        if _starting(job, raw, due, now):
            if _before_on_time(job, raw, due, now, spec):
                return 'green',ON_TIME_RUNNING,'',latest,next_at
            return 'orange','执行中','',latest,next_at
    if known and due is None:
        # The scan reached activation without a slot: the first round is confirmed not yet due.
        return 'green',DUE,'',latest,next_at
    if raw is None and known and _at(job) is not None:
        # Whether a passed moment is still run is the scheduler's to decide; the row only says what it sees.
        if state.get('onceFiredFor') == _at(job):
            return 'orange','结果待核验','调度器已认领这一次，未见运行结果；不会用历史记录补猜。',None,None
        return 'orange',ONCE_UNSEEN,'',None,None
    if raw is None:
        return ('orange','结果待核验',UNKNOWN_SLOT if not known else
                '缺少与当前定义绑定的运行结果；不会用历史错误或退出码补猜。',None,next_at)
    if stale:
        prior = raw.get('scheduledFor') or raw.get('finishedAt')
        try:
            when = date(prior).astimezone(DISPLAY_TZ).strftime('%m-%d %H:%M')
        except ValueError:
            when = '时间无效'
        result = outcome(raw) if raw['status'] in ('error','timeout') else '已结束'
        if not known:
            return 'orange','本轮结果待核验',f'{UNKNOWN_SLOT}最后已知结果（{when} {result}）不能确认属于本轮。',latest,next_at
        return 'orange','本轮结果待核验',f'最后已知结果属于上一轮（{when} {result}），不代表本轮。',latest,next_at
    if raw.get('skipped') and raw.get('reasonCode') == 'automatic_paused':
        return 'gray',NOT_PERMITTED,'',latest,next_at
    if raw.get('skipped') and raw.get('reasonCode') == 'wake_delivered':
        # A wake job starts no session of its own; what the woken session does is its WI's record.
        return 'green','已唤醒','',latest,next_at
    if raw.get('skipped') and raw.get('reasonCode') == 'wake_not_delivered':
        reminded = raw.get('deliveryStatus') == 'sent'
        return ('orange','未送达','没有会话握着该 WI，或握着它的会话没接下这一轮，本轮唤醒未送达；'
                + ('已提醒负责人。' if reminded else '提醒也未发出。'),latest,next_at)
    if raw.get('skipped') and raw.get('reasonCode') == 'wake_unknown':
        # Relay took the wake or did not answer, and did not confirm the turn started in time.
        return ('orange','结果未知','唤醒已发给 Relay，但没在时限内确认会话开始处理，可能已送达；'
                '确认时限内未发提醒，随后确认被拒收才补发提醒。',latest,next_at)
    if raw.get('skipped') and job.get('skip_allowed'):
        summary = raw.get('skipSummary')
        declared = spec.get('skip')
        if declared and isinstance(summary, str):
            if declared.get('attention') and re.search(declared['attention'], summary):
                return 'orange',declared['attention_status'],declared['attention_detail'],latest,next_at
            return 'green',declared['status'],'',latest,next_at
        return 'green',SKIPPED,'',latest,next_at
    if raw.get('executionStatus') != 'ok':
        return 'orange','结果待核验','运行结束，但缺少明确的执行结果。',latest,next_at
    return checked(job, raw, spec, latest, next_at)


# Each configured check needs its own receipt in this same-definition round's result.
CHECKS = (('requires_artifact', '产物检查', lambda raw: raw.get('artifactVerified') is True),
          ('requires_verify', '核验命令', lambda raw: raw.get('verifyStatus') == 'passed'))
# A Feishu document's template caption goes out as a separate text with its own
# receipt (`captionStatus`); a round recorded by an older scheduler has none. A
# captionPath text, or a Telegram caption on the document itself, is inside the
# delivery receipt.


def _separate_caption(job):
    """Whether this Feishu document's delivery needs the template caption's own receipt.

    The reader states `template_caption` true or false. An older reader has no
    such field and cannot rule a template caption out: it names only the
    captionPath (`file`) when both are set, and skips a whitespace-only
    template the scheduler still sends; so its rounds need the receipt too.
    """
    return job['delivery'] == 'feishu_document' and job.get('template_caption') is not False


def checked(job, raw, spec, latest, next_at):
    """An exited round is complete only by every producer receipt its stage requires.

    Delivery, artifact check and verify command keep their own scope; a
    condition the service map names as unproven has no producer receipt.
    """
    proven = []
    delivers = job['delivery'] not in (None, 'none')
    if delivers:
        if raw.get('deliveryStatus') != 'sent':
            return 'orange','投递待核验','执行结束，尚无本轮成功投递凭据。',latest,next_at
        separate = _separate_caption(job)
        if separate and raw.get('captionStatus') == 'failed':
            return 'red','交付失败',CAPTION_FAILED,latest,next_at
        caption_gap = separate and raw.get('captionStatus') != 'sent'
        proven.append('投递出口记录成功' + ('（含说明文字）' if job.get('caption') else ''))
    configured = [(name, passed) for key, name, passed in CHECKS if job.get(key)]
    missing = [name for name, passed in configured if not passed(raw)]
    if missing:
        return ('orange','结果待核验',f"已配置{'、'.join(missing)}，本轮缺核验回执；"
                '不以配置存在或程序退出代替核验结果。',latest,next_at)
    checks = '、'.join(name for name, _ in configured)
    if checks:
        proven.append(f'{checks}本轮通过')
    if not proven:
        return 'green',UNCHECKED,NO_CHECK,latest,next_at
    # The delivery line repeats the status; only further checks are this row's own fact.
    further = proven[1:] if delivers else proven
    if delivers and caption_gap:
        # A round without the caption's receipt (older scheduler or reader):
        # once every configured check passed, the colour follows the document.
        return 'green','文档已送达','；'.join(further + [NO_CAPTION_RECEIPT]),latest,next_at
    if spec.get('unproven'):
        gap = f"{'、'.join(spec['unproven'])}没有生产者回执，只能确认已核验的部分"
        return 'green','部分已核验','；'.join(further + [gap]),latest,next_at
    return 'green','已送达' if delivers else '本轮已核验','；'.join(further),latest,next_at


HISTORY_SHOWN = 3


def _when(result):
    try:
        return date(result.get('scheduledFor') or result['finishedAt']).astimezone(DISPLAY_TZ).strftime('%m-%d %H:%M')
    except (KeyError, ValueError):
        return '时间无效'


def history(site, job, now, shown=None):
    """Unsettled rounds outside the current one, and gaps in the kept summary.

    Each kind keeps its own scope: an earlier round of this definition, a
    round of a replaced definition, an incomplete record, a truncated summary.
    None of them is cleared by a later success or counted as this round.
    Only the failed receipt this round's row actually shows (`shown`, its
    runId) is left out; every other copy and status keeps all unsettled rounds.
    """
    state = job['state']
    owed, old, invalid = [], [], 0
    for prior in state.get('unresolvedResults', []):
        if not isinstance(prior, dict):
            invalid += 1
            continue
        try:
            if not date(prior['startedAt']) <= date(prior['finishedAt']) <= now:
                raise ValueError('invalid prior time')
        except (KeyError, ValueError):
            invalid += 1
            continue
        if prior.get('status') not in ('error', 'timeout'):
            continue
        if shown is not None and prior.get('runId') == shown:
            continue
        (owed if prior.get('definitionHash') == state.get('definitionHash') else old).append(prior)
    label = f"{site} · {job['id']}"
    def rounds(kind, items):
        items = sorted(items, key=lambda r: r.get('scheduledFor') or r.get('finishedAt') or '', reverse=True)
        shown = '；'.join(f'{_when(r)} {outcome(r)}' for r in items[:HISTORY_SHOWN])
        more = f' 等 {len(items)} 轮' if len(items) > HISTORY_SHOWN else ''
        return f'{label} · {kind} {len(items)} 轮（{shown}{more}）'
    lines = []
    if owed:
        lines.append(rounds('上期欠交', owed))
    if old:
        lines.append(rounds('旧定义未核销', old))
    if invalid:
        lines.append(f'{label} · {invalid} 条未核销记录不完整，不能确认是否欠交')
    if state.get('resultHistoryIncomplete'):
        lines.append(f'{label} · 历史摘要不完整：调度器只保留最近 32 个未核销轮次，更早欠交缺原证据'
                     + ('；收敛任务的成功轮重读全部状态，只证明现态，不补证更早欠交' if job.get('convergent') else ''))
    return lines


def _history_fields(lines):
    """Row fields for history kept apart from this round's status; the query interface reads them, the card does not."""
    if not lines:
        return dict(history='', note='', attention=False)
    return dict(history='\n'.join(lines), attention=True,
                note=f'另有 {len(lines)} 项历史待核销，不计入本期状态')


def _executable(source, job):
    if job.get('current_run_live') is True:
        return True
    control = source.get('execution_control')
    if control is None:
        return job.get('enabled') is True
    permission = control.get('entries', {}).get('job:' + job['id'], {})
    return (job.get('enabled') is True and control.get('automatic_enabled') is True
            and permission.get('enabled') is True and permission.get('owner') == job['owner'])


def _permission_gap(source, job):
    """Why an enabled job may not run under a globally enabled execution control, or None."""
    control = source.get('execution_control')
    if not isinstance(control, dict) or control.get('automatic_enabled') is not True or not job.get('enabled'):
        return None
    permission = control.get('entries', {}).get('job:' + job['id'])
    if not isinstance(permission, dict):
        return f"执行登记缺 job:{job['id']}"
    if permission.get('enabled') is not True:
        return f"执行登记 job:{job['id']} 未许可"
    if permission.get('owner') != job['owner']:
        return f"执行登记 job:{job['id']} 负责人为 {permission.get('owner')}，任务为 {job['owner']}"
    return None


def _name(actor):
    return actor[:1].upper() + actor[1:]


def _safe_stage(job, now, spec=None):
    try:
        return stage(job, now, spec)
    except (KeyError, TypeError, ValueError):
        return ('orange', '结果待核验', '该节点运行记录不符合当前读取契约。', None, None)


def shown_run(job, result, now):
    """The runId of the failed current receipt a displayed stage result shows, or None.

    A one-time job's round waiting for its subscription limit, or retried now,
    is shown by its row: the receipt `_once_waiting` names is that round's, not
    an earlier one owed, whatever else runs beside it.
    """
    try:
        waiting = _once_waiting(job, now)
        raw, _, _, _, stale = _round(job, now)
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    if waiting is not None:
        return waiting.get('runId')
    if raw is None or stale or raw.get('status') not in ('error', 'timeout'):
        return None
    if result[0] == 'red' and result[1] == outcome(raw):
        return raw.get('runId')
    return None


def _safe_history(site, job, now, shown=None):
    try:
        return history(site, job, now, shown)
    except (KeyError, TypeError, ValueError, AttributeError):
        return [f"{site} · {job.get('id')} · 历史记录不符合当前读取契约"]


def _missing(valid):
    """Expected nodes whose source this projection could not use, by name."""
    return '、'.join(sorted(SITES - set(valid)))


def _found(valid, job_id):
    """Every node's copy of a job, by node name rather than source position."""
    return sorted(((site, j) for site, s in valid.items() for j in s['jobs'] if j['id'] == job_id),
                  key=lambda pair: pair[0])


# A service speaks with its weakest stage: proven failure, evidence to check,
# a round in progress, a stage still due or on time and in progress, then a completed stage.
GREEN_PENDING = {DUE}


def _weight(result):
    color, status = result[0], result[1]
    if color == 'red':
        return 0
    if color == 'orange':
        return 2 if status in RUNNING else 1
    if color == 'gray':
        return 2.5  # Not run: weaker than any green, still after every orange.
    return 3 if status in GREEN_PENDING or status in ON_TIME else 4


def _draft(job, result, now):
    """An executed local stage with no result check of its own."""
    receipt = _receipt(job, now)
    return (receipt is not None and receipt.get('executionStatus') == 'ok' and result[1] == UNCHECKED
            and job['delivery'] in (None, 'none') and not job.get('requires_artifact')
            and not job.get('requires_verify') and job.get('definition_verified'))


def aggregate(results, now):
    """One service result from (site, job, stage spec, stage result), whatever their order.

    Ties break on job id and node name, never on catalog or source position.
    A draft stage counts as its delivering stage only where the service map
    says so (`proven_by`) and that stage delivered.
    """
    delivered = {job['id']: result for _, job, _, result in results if result[1] == '已送达'}
    judged = []
    for site, job, spec, result in results:
        proof = (spec or {}).get('proven_by')
        if proof in delivered and _draft(job, result, now):
            result = delivered[proof]
        judged.append((site, job, spec, result))
    return sorted(judged, key=lambda item: (_weight(item[3]), item[1]['id'], item[0]))[0][3]


def folded_row(valid, now, pause, spec, members):
    """One row for a family of jobs; `members` maps each job id to (label, owner)."""
    unit, count = spec['unit'], spec['count']
    complete = set(valid) == SITES
    owners, problems, paused, results, sites, past, schedules, running, waiting = set(), [], [], [], [], [], [], [], []
    for job_id, (label, owner) in sorted(members.items()):
        found = _found(valid, job_id)
        active = [(site, j) for site, j in found if j.get('enabled') is True]
        conflicted = len(active) > 1 or any(j.get('owner') != owner for _, j in active)
        runs = [] if conflicted else [(site, j) for site, j in (active or found[:1]) if _executable(valid[site], j)]
        result = _safe_stage(runs[0][1], now, spec) if runs else None
        past.extend(f'{label} · {line}' for site, j in found for line in _safe_history(
            site, j, now, shown_run(j, result, now) if runs and j is runs[0][1] else None))
        if conflicted:
            owners.add(owner)
            problems.append((label, '多处', ('orange', '运行归属冲突', spec['conflict'], None, None), None))
            continue
        if not runs:
            paused.append(label)
            continue
        site, job = runs[0]
        owners.add(owner)
        sites.append(site)
        schedules.append(job.get('schedule'))
        results.append(result)
        # A member that did not run (gray) is no more a success than a failure.
        if result[0] in ('red', 'gray') or (result[0] == 'orange' and result[1] not in RUNNING):
            problems.append((label, site, result, job.get('schedule')))
        elif result[0] == 'orange':
            running.append(label)
        elif result[1] in GREEN_PENDING:
            # Before its first slot a member has no round to be on time in.
            waiting.append(label)
    red = [p for p in problems if p[2][0] == 'red']
    idle = [p for p in problems if p[2][0] == 'gray']
    pending = len(problems) - len(red) - len(idle)
    # The first count names the unit (e.g. "个 Agent"), later ones only the counter.
    parts = [(n, word) for n, word in ((len(red), '有失败'), (pending, '待核验'), (len(idle), '未运行')) if n]
    tally = '，'.join(f'{n} {unit if i == 0 else count}{word}' for i, (n, word) in enumerate(parts))
    latest = max((r[3] for r in results if r[3]), default=None)
    next_at = min((r[4] for r in results if r[4]), default=None)
    # Group by each member's own status so the summary claims no more than its rows.
    groups = {}
    for problem in problems:
        groups.setdefault(problem[2][1], []).append(problem)
    if len(groups) == 1:
        (label, members_), = groups.items()
        summary = f'{len(members_)} {unit}为{label}。{members_[0][2][2]}'
    else:
        head = '，'.join(part for part in (
            f'{len(red)} {unit}有失败证据' if red else '', f'{pending} {count}证据待核验' if pending else '',
            f'{len(idle)} {count}未运行' if idle else '') if part)
        if not red and pending:
            head = head.replace(f'{pending} {count}证据待核验', f'{pending} {unit}证据待核验', 1) + '，尚无失败证据'
        summary = head + '：' + '；'.join(f'{label} {len(members_)} {count}' for label, members_ in groups.items()) + '。'
    if not complete:
        color, status = ('red', f'{len(red)} {unit}有失败') if red else ('orange', '来源待核验')
        reason = _missing(valid) + ' 来源不可读取，' + spec['partial'] + (' 已读取节点中' + summary if problems else '')
    elif not owners:
        color, status, reason = 'gray', '暂停' + pause['reason'], spec['idle']
    elif problems:
        color = 'red' if red else 'orange' if pending else 'gray'
        if len(problems) == 1:
            status = problems[0][0] + ' ' + problems[0][2][1]
        elif len(groups) == 1:
            status = f'{len(problems)} {unit}{problems[0][2][1]}'
        else:
            status = tally
        reason = problems[0][2][2] if len(problems) == 1 else summary
    elif running:
        # A round still in progress is not late, nor yet proven on time.
        color, status, reason = 'orange', '执行中', f"{'、'.join(running)} 本轮尚无回执"
    elif waiting:
        # On time only where every executable member's current round has its receipt.
        color = 'green'
        status = (DUE if len(waiting) == len(results) else
                  f'{waiting[0]} {DUE}' if len(waiting) == 1 else f'{len(waiting)} {unit}{DUE}')
        reason = f"{'、'.join(waiting)} 启用后第一轮尚未到点"
    else:
        clock = datetime.fromisoformat(latest.replace('Z', '+00:00')).astimezone(DISPLAY_TZ).strftime('%H:%M') if latest else ''
        color, status, reason = 'green', (clock + ' 全部按时').strip(), ''
    lines = [f'{label} · {site} · {result[1]}' for label, site, result, _ in problems]
    if paused:
        lines.append('未启用：' + '、'.join(paused))
    plans = '；'.join(f"{label} {plan_text(plan)}" for label, _, _, plan in problems if isinstance(plan, dict))
    observed = min((date(s['observed_at']) for s in valid.values()), default=now)
    past_fields = _history_fields(past)
    past_fields['attention'] = past_fields['attention'] or bool(problems)
    return dict(id=spec['id'], title=f"{spec['title']} · {len(owners)} 个 Agent", owner='各 Agent', color=color,
        status=status, reason=reason, expectation=spec['expectation'],
        plan=plans or '各 Agent 按各自登记的计划运行', progress='\n'.join(lines),
        # A family is inactive only when no member runs; one that runs keeps the row in its purpose.
        idle=color == 'gray' and all(r[0] == 'gray' for r in results),
        next_at=next_at, last_result_at=latest, reference=','.join(sorted(members)),
        node=','.join(dict.fromkeys(sites)) or '未运行', mapping='',
        source_at=observed.isoformat(), expires_at=(observed+timedelta(seconds=MAX_AGE)).isoformat(),
        coverage=f'已读 {len(valid)}/{len(SITES)} 个节点的任务来源', decision_ref=pause['source_ref'],
        **family_plan(schedules, now), **past_fields)


def _permitted(source, job):
    control = source.get('execution_control') or {}
    permission = control.get('entries', {}).get('job:' + job['id'], {})
    return (job['enabled'] and control.get('automatic_enabled') is True
            and permission.get('enabled') is True and permission.get('owner') == job['owner'])


# A one-time job that succeeded leaves the board this long after its moment.
ONCE_DONE_SHOWN = timedelta(hours=24)


def _once_done(job, result, now):
    """A one-time job whose single run ended green and whose moment is long past: finished, nothing to show."""
    try:
        at = date(job['schedule']['at'])
    except (KeyError, TypeError, ValueError):
        return False
    return result[0] == 'green' and result[1] != DUE and at + ONCE_DONE_SHOWN <= now


def _valid_sources(document, now):
    """Sources of the expected inventory whose producer matches this reader's map and contract."""
    valid = {}
    if not isinstance(document, dict) or document.get('schema') != 'pulse_stats_automation_sources/v1':
        return valid
    try:
        sources = document['sources']
        if len(sources) != len(SITES) or {s['site'] for s in sources} != SITES:
            raise ValueError('incomplete site inventory')
        for source in sources:
            if source.get('schema') != SCHEMA or source.get('status') != 'available' or source.get('catalog_digest') != catalog_digest():
                continue
            stamp = date(source['observed_at'])
            if not stamp - CLOCK_SKEW <= now < stamp + timedelta(seconds=MAX_AGE):
                continue
            if any(not isinstance(source.get(key),str) or not re.fullmatch('[0-9a-f]{64}',source[key]) for key in ('config_digest','state_digest')):
                continue
            jobs = source['jobs']
            if not isinstance(jobs,list) or any(not isinstance(j,dict) or type(j.get('enabled')) is not bool or not isinstance(j.get('state'),dict) for j in jobs):
                continue
            if len({j['id'] for j in jobs}) != len(jobs):
                continue
            # Each job carries its source's observation, the instant its round is judged at.
            valid[source['site']] = dict(source, jobs=[dict(j, observed_at=source['observed_at']) for j in jobs])
    except (ValueError, TypeError, KeyError):
        return {}
    return valid


SYNC_ID = 'checkout-follow'
# The convergence script's kinds of local change (`blocked_paths[].kind`).
KINDS = {'tracked': '未提交修改', 'untracked': '未提交文件'}
# The convergence script's own reasons; any other is to be checked.
SYNC_REASONS = ((re.compile(r'^local main has commits that are not on GitHub'), '本地 main 有未推送到 GitHub 的提交'),
                (re.compile(r'^local main and GitHub main have diverged'), '本地 main 与 GitHub main 分叉'),
                (re.compile(r'^fetch failed'), '拉取 GitHub main 失败'),
                (re.compile(r'^checkout is on (.+), not main$'), '检出在 {0} 分支，不在 main'),
                (re.compile(r'^(?:path is a linked worktree|path is not the repository root|origin is not the registered)'),
                 '该目录不是登记的共享检出'))
SHOWN_PATHS = 3


def visible(path):
    """A file name as one line of text: controls, line or paragraph separators and format characters escaped."""
    return ''.join({'\n': '\\n', '\t': '\\t', '\r': '\\r'}.get(c) or (
        f'\\u{ord(c):04x}' if unicodedata.category(c) in ('Cc', 'Cf', 'Zl', 'Zp') else c) for c in path)


def path_owner(repository, path, workspaces):
    """(Agent or None, path shown from its workspace) for a repository-relative path, by the registry."""
    prefix = next((inner for _, slug, inner in REPOSITORIES if slug.lower() == repository.lower()), None)
    if prefix is None or not workspaces:
        return None, path
    full = prefix + path
    home = max((w for w in workspaces if full.startswith(w)), key=len, default=None)
    if home is None:
        return None, path
    return workspaces[home], home.rstrip('/').rsplit('/', 1)[-1] + '/' + full[len(home):]


def blocker(site, root, workspaces):
    """One blocked or failed shared checkout: node, repository, and whose change in what form blocks it."""
    head = f"{site} · {root['repository'].rsplit('/', 1)[-1]}："
    reason = root.get('reason') or ''
    if root['status'] == 'failed':
        return head + f"同步出错（{reason or '原因未记'}）"
    # Paths come only from the script's structured list; Git's words name nobody.
    found = root.get('blocked_paths')
    if isinstance(found, list) and found and all(
            isinstance(e, dict) and isinstance(e.get('path'), str) and e.get('kind') in KINDS for e in found):
        owners = {}
        for entry in found:
            agent, shown = path_owner(root['repository'], entry['path'], workspaces)
            # Unregistered changes are one group whatever their kind.
            owners.setdefault((agent, KINDS[entry['kind']] if agent else None), []).append(visible(shown))
        parts = []
        for (agent, kind), shown in owners.items():
            who = (f'{_name(agent)} 工作区的{kind}' if agent else
                   '未登记的改动' if workspaces is not None else '归属不可读的改动')
            more = ' 等' if len(shown) > SHOWN_PATHS else ''
            parts.append(f"{who}与 main 冲突（{'、'.join(shown[:SHOWN_PATHS])}{more}）")
        return head + '，'.join(parts) + ('（路径清单被截断，可能还有其它挡路改动）' if root.get('blocked_paths_truncated') else '')
    for pattern, text in SYNC_REASONS:
        match = pattern.search(reason)
        if match:
            return head + text.format(*match.groups())
    # An older script's receipt, or a refusal no local change explains: Git's text is not parsed for paths.
    return head + '挡路原因待核验：回执没有结构化的挡路路径，无法确认是哪些文件、归谁'


def sync_blockers(valid, raw, workspaces):
    """What blocked each node's shared checkouts in the round `raw` records, as far as it is proven.

    A node's convergence receipt speaks for that round only when it carries
    that round's run id (`relay_run_id`, the gate's `RELAY_JOB_RUN_ID`): the
    manual entry and other rounds write the same file, so a time inside the
    round proves nothing. A node read by an older reader exports no receipt
    and says nothing.
    """
    run = raw.get('runId')
    named, unbound, unreadable = [], [], []
    for site in SOURCE_SITES:
        if site not in valid or 'checkout_sync' not in valid[site]:
            continue
        sync = valid[site]['checkout_sync']
        if not isinstance(sync, dict) or sync.get('status') != 'available':
            unreadable.append(site)
        elif not isinstance(run, str) or not run or sync.get('relay_run_id') != run:
            unbound.append(site)
        else:
            named.extend(blocker(site, root, workspaces) for root in sync.get('roots') or []
                         if isinstance(root, dict) and isinstance(root.get('repository'), str)
                         and root.get('status') in ('blocked', 'failed'))
    lines = list(named)
    if unbound:
        lines.append(f"挡路原因待核验：{'、'.join(unbound)} 最近的同步回执不带该轮运行号，不能确认属于该轮")
    if unreadable:
        lines.append(f"{'、'.join(unreadable)} 的同步回执不可读")
    return lines


def _sync_reason(reason, results, valid, now, workspaces):
    """The checkout row's reason, naming what blocks each node where its shown round failed or skipped on a block."""
    for _, job, spec, result in results:
        raw = _receipt(job, now)
        attention = (spec or {}).get('skip') or {}
        blocked = raw is not None and (raw.get('status') in ('error', 'timeout') or (
            raw.get('skipped') and attention.get('attention') and isinstance(raw.get('skipSummary'), str)
            and re.search(attention['attention'], raw['skipSummary'])))
        if not blocked or not (result[0] == 'red' or result[1] in (attention.get('attention_status'), '本轮结果待核验')):
            continue
        lines = sync_blockers(valid, raw, workspaces)
        if lines:
            reason += '；'.join(lines) + '。'
    return reason


def service_row(service, valid, now, pause, workspaces=None):
    """One service row: its stages' current round, mapping differences and history, apart."""
    complete = set(valid) == SITES
    entries, diffs, copies, gaps = [], [], [], []
    conflict = retired_live = False
    accounted = True
    for spec in service['stages']:
        job_id = spec['job']
        owner = spec.get('owner', service['owner'])
        found = _found(valid, job_id)
        active = [(site, j) for site, j in found if j.get('enabled') is True]
        accounted &= bool(active)
        if len(active) > 1:
            conflict = True
            diffs.append(f"{job_id} 在 {'、'.join(site for site, _ in active)} 同时启用")
        for site, j in active:
            if j.get('owner') != owner:
                conflict = True
                diffs.append(f"{job_id} 负责人：目录为 {owner}，{site} 实际为 {j.get('owner')}")
            lack = _permission_gap(valid[site], j)
            if lack:
                gaps.append(lack)
        if not found and complete:
            diffs.append(f'{job_id} 未在任何节点配置')
        copies.extend((site, j, '') for site, j in found)
        entries.extend((site, j, spec) for site, j in (active or found[:1]))
    for old in service.get('retired', []):
        for site, j in _found(valid, old['job']):
            if j.get('enabled') is True:
                retired_live = True
                diffs.append(f"已退役的 {old['job']} 仍在 {site} 启用")
            copies.append((site, j, '（已退役任务）'))
    diffs.extend(gaps)
    activated = [(site, j, spec) for site, j, spec in entries if _executable(valid[site], j)]
    results = [(site, j, spec, _safe_stage(j, now, spec)) for site, j, spec in activated]
    # A conflicting or unconfirmed map shows no stage result, so it settles no receipt.
    shown = {} if conflict or retired_live else {(site, j['id']): shown_run(j, r, now) for site, j, _, r in results}
    past = [line + tag for site, j, tag in copies
            for line in _safe_history(site, j, now, None if tag else shown.get((site, j['id'])))]
    if service.get('retired') and not complete:
        # An unread node may still hold a retired job's unsettled rounds.
        past.append(f"{_missing(valid)} 来源不可读取：已退役任务"
                    f"{'、'.join(old['job'] for old in service['retired'])}的历史欠交不可得，不当作无欠交")
    known_red = aggregate(results, now) if any(r[0] == 'red' for *_, r in results) else None
    # A missing node affects only services whose every stage is not already
    # running on a readable node; the others keep their known results.
    settled = complete or (accounted and len(activated) == len(service['stages']))
    mapping = '；'.join(diffs)
    if conflict:
        color, status, reason = 'orange', '运行归属冲突', f'服务映射与实际任务不符：{mapping}；不合并为成功。'
    elif retired_live:
        color, status, reason = 'orange', '映射待核对', f'服务映射与实际任务不符：{mapping}。'
    elif not settled:
        color, status, reason = (known_red[:3] if known_red else ('orange', '来源待核验',
            f'{_missing(valid)} 来源不可读取，不能确认该服务的阶段是否在其上运行；不从已知暂停推断全部仍暂停。'))
    elif not activated:
        decided = str(pause.get('decision_date', ''))[5:]
        color, status, reason = (('gray', NOT_PERMITTED, f"缺执行许可：{'；'.join(gaps)}")
            if gaps else ('gray', '暂停' + pause['reason'],
                          f"{decided} 决定恢复，" + ('尚未启用' if any(_found(valid, s['job']) for s in service['stages']) else '至今未部署')))
    elif len(activated) != len(service['stages']):
        color, status, reason = known_red[:3] if known_red else ('orange', '部分阶段未启用',
            '该服务的部分技术阶段仍暂停' + (f'：{mapping}。' if mapping else '。'))
    else:
        color, status, reason = aggregate(results, now)[:3]
    if service['id'] == SYNC_ID and not conflict and not retired_live:
        reason = _sync_reason(reason, results, valid, now, workspaces)
    # Stage lines only where a row has more than one stage; one stage is the row itself.
    details = '\n'.join(([f"{site} · {job['id']} · {r[1]}" for site, job, _, r in results]
                          if len(service['stages']) > 1 else [])
                         + ([f'{_missing(valid)} · 来源不可读取'] if not complete and results else []))
    plan = '；'.join(plan_text(j['schedule']) for _, j, _ in entries if isinstance(j.get('schedule'), dict))
    latest = max((r[3] for *_, r in results if r[3]), default=None)
    next_at = min((r[4] for *_, r in results if r[4]), default=None)
    observed = min((date(s['observed_at']) for s in valid.values()), default=now)
    return dict(id=service['id'], title=service['title'], owner=service['owner'], color=color, status=status,
        reason=reason, expectation=service['expectation'],
        plan=plan or ('参考定义尚未部署；当前按迭代安排暂停' if complete and not activated else '未取得有效计划'),
        progress=details, next_at=next_at, last_result_at=latest,
        reference=','.join(spec['job'] for spec in service['stages']),
        node=','.join(dict.fromkeys(site for site, _, _ in activated)) or '未运行', mapping=mapping,
        source_at=observed.isoformat(), expires_at=(observed+timedelta(seconds=MAX_AGE)).isoformat(),
        coverage=f'已读 {len(valid)}/{len(SITES)} 个节点的任务来源', decision_ref=pause['source_ref'],
        **plan_lines([j.get('schedule') for _, j, _ in entries],
                     ('计划未定', '未部署 · 暂停') if complete else ('计划未知', '来源待核验'), now),
        **_history_fields(past))


def metrics(document, now):
    cfg = catalog()
    valid = _valid_sources(document, now)
    stamps = [date(s['observed_at']) for s in valid.values()]
    observed = min(stamps) if stamps else now
    workspaces = document.get('agent_workspaces') if isinstance(document, dict) else None
    if not isinstance(workspaces, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in workspaces.items()):
        workspaces = None
    rows = [service_row(service, valid, now, cfg['pause'], workspaces) for service in cfg['services']]
    known = {spec['job'] for service in cfg['services'] for spec in service['stages']}
    known |= {old['job'] for service in cfg['services'] for old in service.get('retired', [])}
    for family in cfg['families']:
        members = family_members(valid, family)
        known |= set(members)
        if members or family.get('show_empty'):
            rows.append(folded_row(valid, now, cfg['pause'], family, members))
    for site, native in valid.items():
        control = native.get('execution_control')
        if not isinstance(control, dict):
            continue
        # Execution control registers named jobs only (2026-10-19). A permitted job
        # without a service row shows under its own name and is judged from its own
        # results; an enabled unpermitted one keeps the notice; a disabled one is omitted.
        for job in native['jobs']:
            if job['id'] in known:
                continue
            entry = 'job:' + job['id']
            expires = (date(native['observed_at'])+timedelta(seconds=MAX_AGE)).isoformat()
            if not job['enabled']:
                # A stopped job is omitted unless it still owes rounds; stopping settles none.
                past = _safe_history(site, job, now)
                if past:
                    rows.append(dict(id='job:' + site + ':' + job['id'], title=job.get('name') or job['id'],
                        owner=job['owner'], color='gray', status='已停用', reason='', expectation='',
                        plan=plan_text(job.get('schedule') or {}),
                        progress='', next_at=None, last_result_at=None,
                        reference=entry, node=site, source_at=native['observed_at'], expires_at=expires,
                        coverage='实际任务来源', mapping='未归入服务目录',
                        decision_ref=control.get('decision_ref', 'missing_execution_registration'),
                        **plan_lines([job.get('schedule')], ('计划未知', ''), now), **_history_fields(past)))
                continue
            if _permitted(native, job):
                color, status, reason, latest, next_at = result = _safe_stage(job, now)
                past = _safe_history(site, job, now, shown_run(job, result, now))
                if _once_done(job, result, now) and not past:
                    continue
                rows.append(dict(id='job:' + site + ':' + job['id'], title=job.get('name') or job['id'],
                    owner=job['owner'], color=color, status=status, reason=reason, expectation='',
                    plan=plan_text(job.get('schedule') or {}),
                    progress='', next_at=next_at, last_result_at=latest,
                    reference=entry, node=site, source_at=native['observed_at'], expires_at=expires,
                    coverage='实际任务来源', mapping='未归入服务目录', decision_ref=control.get('entries', {}).get(entry, {}).get('decision_ref')
                    or control.get('decision_ref', 'missing_execution_registration'),
                    **plan_lines([job.get('schedule')], ('计划未知', ''), now), **_history_fields(past)))
                continue
            # Without permission nothing runs this round; a withdrawn permission settles no earlier round.
            past = _safe_history(site, job, now)
            rows.append(dict(id='job:' + site + ':' + job['id'], title=job.get('name') or job['id'],
                owner=job['owner'], color='gray', status=NOT_PERMITTED, reason='', expectation='',
                plan=(job.get('schedule') or {}).get('expr') or plan_text(job.get('schedule') or {}), progress='', next_at=None, last_result_at=None,
                reference=entry, node=site, source_at=native['observed_at'], expires_at=expires,
                coverage='实际任务来源', mapping='未归入服务目录', decision_ref=control.get('decision_ref','missing_execution_registration'),
                **plan_lines([job.get('schedule')], ('计划未知', ''), now), **_history_fields(past)))
    layout = groups()
    for row in rows:
        job_id = row['reference'][4:] if row['id'].startswith('job:') else None
        row.update(category(row['id'], job_id, layout, idle=row.pop('idle', row['color'] == 'gray')))
    metric=dict(id=METRIC_ID,capability_id='automation.service_results',status='available',value=rows,
        unit='tasks',window='current',sample_count=len(rows),quality='descriptive',scope='Selected automation services',
        observed_at=observed.isoformat(),reason='暂停是已确认安排；只有有证据的本轮失败才用红色。')
    source=dict(id='automation-native-sources',freshness='fresh' if set(valid)==SITES else 'error',
        observed_at=observed.isoformat(),error_code=None if set(valid)==SITES else 'incomplete_source_coverage')
    return [metric],source
