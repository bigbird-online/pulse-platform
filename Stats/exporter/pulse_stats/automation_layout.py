"""Display layout of automation rows: purpose group and a two-line plan.

Grouping is a reading aid only. It never changes a row's status, permission or
mapping, and it is not part of the service map digest that peers report.
"""
from __future__ import annotations
from calendar import monthrange
from datetime import datetime
from functools import lru_cache
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo, available_timezones

GROUPS_SCHEMA = 'pulse_stats_automation_groups/v1'
DISPLAY_ZONE = 'Asia/Shanghai'
WEEKDAYS = '日一二三四五六日'


def check_groups(value, catalog) -> list[str]:
    """Every difference that keeps each row in at most one purpose group."""
    if not isinstance(value, dict) or value.get('schema') != GROUPS_SCHEMA:
        return [f'用途分组 schema 不是 {GROUPS_SCHEMA}']
    unassigned, inactive, groups = value.get('unassigned'), value.get('inactive'), value.get('groups')
    if not isinstance(unassigned, dict) or not isinstance(inactive, dict) or not isinstance(groups, list):
        return ['用途分组缺 unassigned、inactive 或 groups']
    known = {s['id'] for s in catalog['services']} | {f['id'] for f in catalog['families']}
    diffs, rows = [], {}
    ids = {unassigned.get('id'), inactive.get('id')}
    if len(ids) != 2 or None in ids:
        diffs.append('unassigned 与 inactive 的 id 缺失或相同')
    for group in groups:
        gid = group.get('id') if isinstance(group, dict) else None
        if not isinstance(gid, str) or gid in ids or not isinstance(group.get('title'), str):
            diffs.append(f'用途 id 缺失或重复：{gid}'); continue
        ids.add(gid)
        for row in group.get('rows', []):
            if row not in known:
                diffs.append(f'用途 {gid} 的 {row} 不在服务目录')
            elif row in rows:
                diffs.append(f'{row} 同时归入用途 {rows[row]} 与 {gid}')
            else:
                rows[row] = gid
        for pattern in group.get('jobs', []):
            try:
                re.compile(pattern)
            except re.error:
                diffs.append(f'用途 {gid} 的任务规则无效：{pattern}')
    return diffs


def groups() -> dict:
    from .automation_source import catalog
    value = json.loads((Path(__file__).resolve().parents[1]/'config/automation-groups.json').read_text())
    diffs = check_groups(value, catalog())
    if diffs:
        raise ValueError('自动任务用途分组校验失败：' + '；'.join(diffs))
    return value


def category(row_id: str, job_id: str | None, layout: dict, idle: bool = False) -> dict:
    """The one purpose group of a row; a single job is matched by its own id.

    A row that does not run (gray) moves to the last group,「未激活」, and keeps
    the title of the purpose it came from in `category_origin_title`.
    """
    own = layout['unassigned'] | dict(rank=len(layout['groups']))
    for rank, group in enumerate(layout['groups']):
        if row_id in group['rows'] or (job_id and any(re.fullmatch(p, job_id) for p in group['jobs'])):
            own = group | dict(rank=rank)
            break
    if idle:
        inactive = layout['inactive']
        return dict(category=inactive['id'], category_title=inactive['title'],
                    category_rank=len(layout['groups']) + 1, category_origin_title=own['title'])
    return dict(category=own['id'], category_title=own['title'], category_rank=own['rank'], category_origin_title='')


def _clock(hour: str, minute: str) -> str | None:
    if hour.isdigit() and minute.isdigit():
        return f'{int(hour):02d}:{int(minute):02d}'
    return None


def _days(dow: str) -> str | None:
    if not re.fullmatch(r'[0-7](,[0-7])*', dow):
        return None
    return '、'.join(dict.fromkeys(WEEKDAYS[int(d)] for d in dow.split(',')))


@lru_cache(maxsize=1)
def _zones() -> frozenset[str]:
    return frozenset(available_timezones())


def schedule_zone(tz) -> ZoneInfo | None:
    """The zone `schedule.tz` names, or None: `UTC`, or a name zoneinfo lists in exactly this spelling.

    Every zone Relay writes now (`UTC` or Intl's canonical Area/Location
    spelling) is such a name. Relay still loads older definitions with any zone
    Intl knows; a name not listed here (`PST`, `+08:00`, another casing such as
    `us/eastern` that a case-insensitive disk would still open, or a zone newer
    than this host's tzdata) makes only that row's plan unknown.
    """
    if tz != 'UTC' and not (isinstance(tz, str) and tz in _zones()):
        return None
    return ZoneInfo(tz)


def _once(at: str, tz) -> datetime | None:
    """A one-time job's moment on its own schedule clock."""
    zone = schedule_zone(tz)
    try:
        moment = datetime.fromisoformat(at.replace('Z', '+00:00'))
        return moment.astimezone(zone) if moment.tzinfo and zone else None
    except (ValueError, TypeError, KeyError):
        return None


def plan_text(schedule) -> str:
    """The raw plan in one line: the expression, or `once` and the moment, with the zone."""
    if not isinstance(schedule, dict):
        return ''
    if isinstance(schedule.get('at'), str):
        return f"once {schedule['at']} ({schedule.get('tz')})"
    if isinstance(schedule.get('expr'), str):
        return f"{schedule['expr']} ({schedule.get('tz')})"
    return ''


def describe(schedule, now: datetime | None = None) -> tuple[str, str]:
    """(cadence, time) of a one-time moment or a numeric five-field schedule; anything else keeps its raw text.

    A one-time moment names its year when that is not the year of `now` on the display clock.
    """
    if isinstance(schedule, dict) and isinstance(schedule.get('at'), str):
        tz = schedule.get('tz')
        moment = _once(schedule['at'], tz)
        if moment is None:
            return '计划未知', ''
        zone = '' if tz == DISPLAY_ZONE else f' ({tz})'
        year = now is not None and moment.year != now.astimezone(ZoneInfo(DISPLAY_ZONE)).year
        return f"一次 {moment:{'%Y-%m-%d' if year else '%m-%d'}}", f'{moment:%H:%M}{zone}'
    if not isinstance(schedule, dict) or not isinstance(schedule.get('expr'), str):
        return '计划未知', ''
    expr, tz = schedule['expr'], schedule.get('tz')
    if tz is not None and schedule_zone(tz) is None:
        return '计划未知', ''
    fields = expr.split()
    zone = '' if tz in (None, DISPLAY_ZONE) else f' ({tz})'
    if len(fields) != 5:
        return expr, zone.strip()
    minute, hour, dom, month, dow = fields
    clock = _clock(hour, minute)
    if clock and dom.isdigit() and month.isdigit() and dow == '*' and 1 <= int(month) <= 12:
        # A fixed month and day recurs: every year, or only in leap years for 02-29.
        # A day its month never has keeps the raw expression.
        cadence = ('每年' if int(dom) <= monthrange(2025, int(month))[1]
                   else '闰年' if int(dom) <= monthrange(2024, int(month))[1] else None)
        if cadence and int(dom) >= 1:
            return f'{cadence} {int(month):02d}-{int(dom):02d}', (clock + zone).strip()
    months = '' if month == '*' else f' · {month.replace(",", "、")}月'
    head = None
    if dom == '*' and clock:
        days = _days(dow)
        head = '每日' if dow == '*' else f'每周{days}' if days else None
        sub = clock
    elif dom == '*' and dow == '*' and hour == '*' and month == '*' and minute == '*':
        head, sub = '每分钟', ''
    elif dom == '*' and dow == '*' and hour == '*':
        step = re.fullmatch(r'(?:\*|(\d+)-59)/(\d+)', minute)
        if step:
            head, sub = f'每{step[2]}分', (f':{int(step[1]):02d} 起' if step[1] else '')
        elif re.fullmatch(r'\d+(,\d+)*', minute):
            head, sub = '每小时', ' / '.join(f':{int(m):02d}' for m in minute.split(','))
    if head is None:
        return expr, zone.strip()
    return head, (sub + months + zone).strip()


def plan_lines(schedules, empty: tuple[str, str], now: datetime | None = None) -> dict:
    """Two scalar lines for the plan column; several stages list the first and the rest."""
    lines = list(dict.fromkeys(describe(s, now) for s in schedules))
    if not lines:
        head, sub = empty
    elif len(lines) == 1:
        head, sub = lines[0]
    else:
        head = ' '.join(part for part in lines[0] if part)
        sub = '；'.join(' '.join(part for part in line if part) for line in lines[1:])
    return dict(plan_head=head, plan_sub=sub)


def family_plan(schedules, now: datetime | None = None) -> dict:
    """A folded family shows the members' shared cadence, or says each keeps its own."""
    lines = list(dict.fromkeys(describe(s, now) for s in schedules))
    if len(lines) == 1:
        return dict(plan_head=lines[0][0], plan_sub=lines[0][1])
    return dict(plan_head='按各自计划' if lines else '计划未定', plan_sub='各 Agent 分别登记' if lines else '无启用成员')
