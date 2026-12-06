"""Kernel-only schema for the generated inbox and its disposable shared index.

Generation and cache reads use this single contract. Exact object shapes make
new export fields an explicit schema change, rather than an unchecked route.
The standalone Relay gate retains its own backwards-compatible output parser.
"""

from __future__ import annotations

from datetime import datetime
import re
from typing import Any, Callable

Rule = Callable[[Any], bool]


def text(pattern: str) -> Rule:
    compiled = re.compile(pattern)
    return lambda value: isinstance(value, str) and compiled.fullmatch(value) is not None


ID = text(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,191}")
KEY = text(r"[0-9a-f]{64}")
SHA = text(r"[0-9a-f]{40}")
REPOSITORY = text(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")


def boolean(value: Any) -> bool:
    return type(value) is bool


def one_of(*values: str) -> Rule:
    return lambda value: isinstance(value, str) and value in values


def bounded_text(limit: int) -> Rule:
    return lambda value: isinstance(value, str) and 0 < len(value) <= limit


def integer(low: int, high: int | None = None) -> Rule:
    return lambda value: type(value) is int and value >= low and (high is None or value <= high)


def array(rule: Rule, low: int = 0, high: int | None = None) -> Rule:
    return lambda value: (isinstance(value, list) and len(value) >= low
                          and (high is None or len(value) <= high) and all(rule(v) for v in value))


def obj(required: dict[str, Rule], optional: dict[str, Rule] | None = None) -> Rule:
    """Exact fields, with the same rules at generation and cache consumption."""
    fields = {**required, **(optional or {})}
    return lambda value: (isinstance(value, dict) and required.keys() <= value.keys()
                          and value.keys() <= fields.keys()
                          and all(fields[k](v) for k, v in value.items()))


def instant(value: Any) -> bool:
    if not bounded_text(64)(value):
        return False
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).utcoffset() is not None
    except ValueError:
        return False


def route(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    # target() emits holder_key exactly when the holder is on this surface, and
    # `ended` exactly when the target WI is completed or terminated.
    if ("ended" in value) != (value.get("status") in ENDED):
        return False
    # The target status is optional: indexes written before it still validate.
    state = {"status": text(r"[a-z_]{1,32}"), "ended": lambda v: v is True}
    if value.get("holder") == "recipient_here":
        return obj({"work_item_id": ID, "holder": one_of("recipient_here"), "holder_key": KEY},
                   state)(value)
    return obj({"work_item_id": ID, "holder": one_of(
        "unavailable", "absent", "other", "recipient_elsewhere")}, state)(value)


ENDED = frozenset({"completed", "terminated"})


ITEM = {
    "role": one_of("recipient", "requester"), "work_item_id": ID, "contract_id": ID,
    "kind": one_of("request", "delegate", "responsibility"),
    "status": ID, "main_only": boolean, "offered_by": ID,
    "offered_at": lambda value: value is None or instant(value),
}


def item(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    if value.get("role") == "requester":
        return (obj({**ITEM, "status": one_of("returned", "rejected", "completed", "unanswerable"),
                     "answered_by": array(ID, high=16),
                     "options": array(text(r"[a-z_]{1,32}"), low=1, high=16), "target": route},
                    {"deadline": instant})(value)
                and value["target"]["work_item_id"] == value["work_item_id"]
                # An unaccepted child transfer has no answering Agent yet.
                and (bool(value["answered_by"]) or value["status"] == "unanswerable"))
    # On an offering WI no longer draft or active, the closing answers left.
    closing = {"origin_status": text(r"[a-z_]{1,32}"),
               "actions": array(one_of("reject", "complete", "return"), low=1, high=2)}
    return obj({**ITEM, "role": one_of("recipient"), "status": one_of("pending", "accepted"),
                **(closing if "origin_status" in value else {})},
               {"deadline": instant, **({"target": route} if value.get("main_only") else {})})(value)


NEXT = obj({"intent": bounded_text(64), "agent_action": bounded_text(600)}, {
    "failed_checks": array(text(r"[^\n]{1,200}"), low=1, high=16),
    "failed_checks_omitted": integer(1),
})
REVIEW = obj({"score": integer(0, 100), "summary": bounded_text(200)})
PR = obj({
    "role": one_of("submitter"), "work_item_id": ID, "candidate_id": ID,
    "repository": REPOSITORY, "number": integer(1), "head_sha": SHA, "at": instant,
    "status": one_of("merged", "changes_requested", "checks_failed", "merge_failed",
                     "merged_outside_kernel", "merge_blocked", "human_confirmation_required"),
    "target": route, "author_ended": boolean,
}, {"next": NEXT, "review": REVIEW, "author_key": KEY})


def pr_result(value: Any) -> bool:
    # The scheduler flag is absent for conversations. Check the remaining shape
    # with PR so author flags and keys cannot accidentally enable another route.
    if not isinstance(value, dict):
        return False
    unattended = value.get("author_unattended", False)
    if "author_unattended" in value and unattended is not True:
        return False
    row = {k: v for k, v in value.items() if k != "author_unattended"}
    return (PR(row) and row["target"]["work_item_id"] == row["work_item_id"]
            and not (unattended and row["author_ended"])
            and not ("author_key" in row and (row["author_ended"] or unattended)))


def held_route(value: Any) -> bool:
    # read() only puts this actor's actively held WIs in this list.
    return route(value) and value["holder"] in ("recipient_here", "recipient_elsewhere")


LANE = obj({"items": array(item), "pull_requests": array(pr_result), "held": array(held_route)})
UNAVAILABLE = array(obj({"wi": ID, "code": ID}))


def lane_error(lane: Any) -> str | None:
    return None if LANE(lane) else "inbox lane is malformed"


def validate(found: dict[str, Any]) -> None:
    """Validate the exact read() export, before writing or using an index."""
    if not (obj({"inboxes": lambda lanes: isinstance(lanes, dict)
                 and all(ID(actor) and LANE(lane) for actor, lane in lanes.items()),
                 "unavailable_items": UNAVAILABLE, "coverage": one_of("complete", "partial"),
                 "read_at": instant})(found)
            and (found["coverage"] == "partial") == bool(found["unavailable_items"])):
        raise ValueError("inbox read is malformed")
