"""The goal map (摸索图) of an exploratory WorkItem: structured, versioned, kernel-rendered.

The Agent holding a started exploratory WI writes the whole map as data
(`write_goal_map {based_on, map}`): stones, edges between stones, next steps that
point at stones, and the round log. The kernel validates it, keeps every version in
the WI's journal (`GoalMapWritten`), and the project page renders each version as
plain text with its difference to the version before. A write names the version it
was based on; a write on any other than the latest is refused, so a concurrent
writer reads the newer map first. Every write is a version; the human's decision on
a stone is a later slice, so writing the map needs no human confirmation.

The fields start from the explore-domain-map template and goal-graph v0.1.0.
"""

from __future__ import annotations

import re
from typing import Any

from . import guide
from .model import Decision, HostContext, Json, Rejected, encoded, fields

INTENT = "write_goal_map"
EVENT = "GoalMapWritten"
KEY = "goal_maps"
MAP_FIELDS = {"stones", "edges", "next_steps", "log"}
STONE_FIELDS = {"id", "text", "purpose", "status", "round", "falsifies", "refs"}
STONE_OPTIONAL = {"result"}
EDGE_FIELDS = {"from", "to", "note"}
STEP_FIELDS = {"stone", "text"}
LOG_FIELDS = {"round", "text"}
# Statuses of the explore-domain-map stepping-stone ledger; `active` is the stone being tried.
STATUSES = ("candidate", "active", "stood", "sank", "retired", "promoted")
STONE_ID = re.compile(r"[A-Za-z0-9_-]{1,32}")
TEXT_LIMIT = 300
LONG_LIMIT = 600
LIMITS = {"stones": 100, "edges": 300, "next_steps": 10, "log": 50}
REF_LIMIT = 10
SIZE_LIMIT = 65536
# Labels of every stone field in the order a difference lists them.
STONE_LABELS = (
    ("text", "石头"), ("purpose", "目的"), ("status", "状态"), ("round", "轮次"),
    ("falsifies", "证伪"), ("refs", "出处"), ("result", "结果"),
)


def _count(items: Any) -> dict[Any, int]:
    counts: dict[Any, int] = {}
    for item in items:
        counts[item] = counts.get(item, 0) + 1
    return counts


def _text(value: Any, where: str, name: str, limit: int = TEXT_LIMIT) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise Rejected("invalid_input", f"{where}: {name} must be nonempty text of at most {limit} characters")
    if any(not ch.isprintable() for ch in value):
        raise Rejected("invalid_input", f"{where}: {name} must be printable text on one line")
    return value.strip()


def _round(value: Any, where: str) -> int:
    if type(value) is not int or value < 1:
        raise Rejected("invalid_input", f"{where}: round must be a positive integer")
    return value


def _items(data: Json, name: str) -> list[Any]:
    items = data[name]
    if not isinstance(items, list) or len(items) > LIMITS[name]:
        raise Rejected("invalid_input", f"{name} must be a list of at most {LIMITS[name]} items")
    if name == "stones" and not items:
        raise Rejected("invalid_input", "A goal map has at least one stone")
    return items


def _shape(value: Any, where: str, required: set[str], optional: frozenset[str] | set[str] = frozenset()) -> Json:
    if not isinstance(value, dict):
        raise Rejected("invalid_input", f"{where}: expected an object with " + ", ".join(sorted(required)))
    missing = sorted(required - set(value))
    extra = sorted(set(value) - required - optional)
    if missing:
        raise Rejected("invalid_input", f"{where}: missing field {missing[0]}")
    if extra:
        raise Rejected("invalid_input", f"{where}: unsupported field {extra[0]}")
    return value


def _stone(value: Any, index: int) -> Json:
    raw = value.get("id") if isinstance(value, dict) else None
    where = f"stone {raw}" if isinstance(raw, str) and STONE_ID.fullmatch(raw) else f"stone #{index + 1}"
    _shape(value, where, STONE_FIELDS, STONE_OPTIONAL)
    if not isinstance(raw, str) or not STONE_ID.fullmatch(raw):
        raise Rejected("invalid_input", f"{where}: id must be 1 to 32 letters, digits, _ or -")
    if value["status"] not in STATUSES:
        raise Rejected("invalid_input", f"{where}: status must be one of " + ", ".join(STATUSES))
    if type(value["falsifies"]) is not bool:
        raise Rejected("invalid_input", f"{where}: falsifies must be true or false")
    refs = value["refs"]
    if not isinstance(refs, list) or len(refs) > REF_LIMIT:
        raise Rejected("invalid_input", f"{where}: refs must be a list of at most {REF_LIMIT} sources")
    clean = {
        "id": raw,
        "text": _text(value["text"], where, "text"),
        "purpose": _text(value["purpose"], where, "purpose"),
        "status": value["status"],
        "round": _round(value["round"], where),
        "falsifies": value["falsifies"],
        "refs": [_text(ref, where, "each ref", TEXT_LIMIT) for ref in refs],
    }
    if len(set(clean["refs"])) != len(clean["refs"]):
        raise Rejected("invalid_input", f"{where}: refs repeat a source")
    if "result" in value:
        clean["result"] = _text(value["result"], where, "result", LONG_LIMIT)
    return clean


def validate(data: Any) -> Json:
    """The normalized map; every refusal names the stone, edge, next step or log entry."""
    if not isinstance(data, dict):
        raise Rejected("invalid_input", "map must be an object with " + ", ".join(sorted(MAP_FIELDS)))
    fields(data, MAP_FIELDS)
    stones = [_stone(value, i) for i, value in enumerate(_items(data, "stones"))]
    ids = [stone["id"] for stone in stones]
    for stone_id, count in _count(ids).items():
        if count > 1:
            raise Rejected("invalid_input", f"stone {stone_id}: id appears {count} times")
    known = set(ids)
    edges = []
    for i, value in enumerate(_items(data, "edges")):
        ends = value if isinstance(value, dict) else {}
        where = f"edge {ends.get('from')}→{ends.get('to')}" if isinstance(
            ends.get("from"), str) and isinstance(ends.get("to"), str) else f"edge #{i + 1}"
        _shape(value, where, EDGE_FIELDS)
        for end in ("from", "to"):
            if not isinstance(value[end], str):
                raise Rejected("invalid_input", f"{where}: {end} must be a stone id")
            if value[end] not in known:
                raise Rejected("invalid_input", f"{where}: {value[end]} is not a stone of this map")
        if value["from"] == value["to"]:
            raise Rejected("invalid_input", f"{where}: an edge joins two different stones")
        edges.append({"from": value["from"], "to": value["to"], "note": _text(value["note"], where, "note")})
    for pair, count in _count((e["from"], e["to"]) for e in edges).items():
        if count > 1:
            raise Rejected("invalid_input", f"edge {pair[0]}→{pair[1]}: appears {count} times")
    steps = []
    for i, value in enumerate(_items(data, "next_steps")):
        target = value.get("stone") if isinstance(value, dict) else None
        where = f"next step for {target}" if isinstance(target, str) else f"next step #{i + 1}"
        _shape(value, where, STEP_FIELDS)
        if not isinstance(target, str):
            raise Rejected("invalid_input", f"{where}: stone must be a stone id")
        if target not in known:
            raise Rejected("invalid_input", f"{where}: {target} is not a stone of this map")
        steps.append({"stone": target, "text": _text(value["text"], where, "text")})
    for target, count in _count(s["stone"] for s in steps).items():
        if count > 1:
            raise Rejected("invalid_input", f"next step for {target}: a stone has one next step")
    log = []
    for i, value in enumerate(_items(data, "log")):
        where = f"log entry #{i + 1}"
        _shape(value, where, LOG_FIELDS)
        log.append({"round": _round(value["round"], where),
                    "text": _text(value["text"], where, "text", LONG_LIMIT)})
    clean = {"stones": stones, "edges": edges, "next_steps": steps, "log": log}
    if len(encoded(clean)) > SIZE_LIMIT:
        raise Rejected("invalid_input", f"A goal map is at most {SIZE_LIMIT} bytes encoded")
    return clean


def versions(state: Json) -> list[Json]:
    return list((state.get("exploratory") or {}).get(KEY) or [])


def decide(state: Json, data: Json, context: HostContext, operation: str, at: str,
           authorized: bool, started: bool) -> Decision:
    """write_goal_map {based_on, map}: the holder of started exploratory work writes a new version."""
    if state["profile"] != "exploratory":
        raise Rejected("domain_conflict", "Only exploratory work has a goal map")
    if state["status"] != "active" or not started:
        raise Rejected("domain_conflict", "Write the goal map on started, active exploratory work")
    if not authorized:
        raise Rejected("authority_denied",
                       "Only the session holding this exploratory WI writes its goal map")
    fields(data, *guide.shape(INTENT))
    latest = len(versions(state))
    based_on = data["based_on"]
    if type(based_on) is not int or based_on < 0:
        raise Rejected("invalid_input", "based_on is the version you read: 0 before the first map")
    if based_on != latest:
        raise Rejected(
            "domain_conflict",
            f"The goal map is at version {latest}, not {based_on}: read the latest version "
            "(result.current_observation.exploratory.goal_maps) and write on it",
        )
    clean = validate(data["map"])
    kept = {stone["id"] for stone in clean["stones"]}
    for decision in (state.get("exploratory") or {}).get("decisions") or []:
        if decision["stone"] not in kept:
            raise Rejected("invalid_input", f"stone {decision['stone']}: has a recorded decision and stays on the map")
    from . import launch

    # Launched projects keep their stones; the ended ones this version writes back.
    written_back = launch.check_map(state, clean, data.get(launch.WRITE_BACK, []))
    previous = versions(state)[-1]["map"] if latest else None
    version = latest + 1
    return Decision(
        [{"kind": EVENT, "payload": {
            "version": version, "map": clean, "author": context.actor, "written_at": at,
            "record_id": operation,
            **({launch.WRITE_BACK: written_back} if written_back else {}),
        }}],
        {"version": version, "changes": diff(previous, clean)},
    )


def apply_event(result: Json, payload: Json) -> None:
    if result.get("profile") != "exploratory" or "exploratory" not in result:
        raise ValueError("Only exploratory work has a goal map")
    maps = result["exploratory"].setdefault(KEY, [])
    if payload["version"] != len(maps) + 1:
        raise ValueError("Goal map versions are consecutive")
    maps.append(dict(payload))


def _show(value: object) -> str:
    if value is None:
        return "（无）"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, list):
        return "、".join(str(v) for v in value) or "（无）"
    return str(value)


def _order(label: str, before: list[Any], after: list[Any], changed: bool) -> list[str]:
    """Whether the items both versions keep changed their relative order: reordering only
    when nothing else in the list changed, else a reordering beside the other changes."""
    kept = set(before) & set(after)
    if [k for k in before if k in kept] == [k for k in after if k in kept]:
        return []
    return [f"{label}{'顺序调整' if changed else '仅调序'}"]


def _keyed(label: str, before: list[Json], after: list[Json], key: Any, compare: Any) -> list[str]:
    old = {key(item): item for item in before}
    new = {key(item): item for item in after}
    lines: list[str] = []
    for name in [key(item) for item in after if key(item) not in old]:
        lines.append(f"{label} {name} 新增")
    for name in [key(item) for item in before if key(item) not in new]:
        lines.append(f"{label} {name} 删除")
    for name in [key(item) for item in after if key(item) in old]:
        lines.extend(compare(name, old[name], new[name]))
    return lines + _order(label, [key(i) for i in before], [key(i) for i in after], bool(lines))


def _stone_changes(name: str, old: Json, new: Json) -> list[str]:
    lines = []
    for field, label in STONE_LABELS:
        a, b = old.get(field), new.get(field)
        if a == b:
            continue
        if field == "refs" and isinstance(a, list) and isinstance(b, list):
            added = [r for r in b if r not in a]
            removed = [r for r in a if r not in b]
            parts = (["+" + _show(added)] if added else []) + (["-" + _show(removed)] if removed else [])
            if parts:
                lines.append(f"石头 {name} {label}：" + "；".join(parts))
            lines += _order(f"石头 {name} {label}", a, b, bool(parts))
        else:
            lines.append(f"石头 {name} {label}：{_show(a)} → {_show(b)}")
    return lines


def diff(before: Json | None, after: Json) -> list[str]:
    """Every field of every stone, edge, next step and log entry that differs from `before`.

    A list whose items are unchanged but reordered is marked reordering only; a map
    equal to the one before says so.
    """
    if before is None:
        return ["首版"]
    if before == after:
        return ["与上一版原文相同"]
    lines = _keyed("石头", before["stones"], after["stones"], lambda s: s["id"], _stone_changes)
    lines += _keyed(
        "连线", before["edges"], after["edges"], lambda e: f"{e['from']}→{e['to']}",
        lambda name, a, b: [] if a["note"] == b["note"] else [f"连线 {name} 说明：{a['note']} → {b['note']}"],
    )
    lines += _keyed(
        "下一步", before["next_steps"], after["next_steps"], lambda s: s["stone"],
        lambda name, a, b: [] if a["text"] == b["text"] else [f"下一步 {name}：{a['text']} → {b['text']}"],
    )
    # Log entries are a multiset: the k-th occurrence of an entry matches its k-th occurrence.
    old, new = _occurrences(before["log"]), _occurrences(after["log"])
    added = [k for k in new if k not in old]
    removed = [k for k in old if k not in new]
    lines += [f"日志新增：第 {k[0]} 轮 · {k[1]}" for k in added]
    lines += [f"日志删除：第 {k[0]} 轮 · {k[1]}" for k in removed]
    return lines + _order("日志", old, new, bool(added or removed))


def _occurrences(log: list[Json]) -> list[tuple[int, str, int]]:
    seen: dict[tuple[int, str], int] = {}
    keys = []
    for entry in log:
        pair = (entry["round"], entry["text"])
        keys.append((*pair, seen.get(pair, 0)))
        seen[pair] = seen.get(pair, 0) + 1
    return keys
