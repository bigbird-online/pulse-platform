"""Read-only collaboration inbox of one Agent across every open WI.

The kernel does not deliver an offered contract to its recipient Agent; the
recipient's sessions find it by reading. An unattended gate (a Relay cron job)
has no native session, so the protected active installation is the reader, as
for the effect service and the record receipt. The inbox names two roles. As
`recipient`, each contract the Agent still has to accept or settle; as
`requester`, each contract the Agent offered that came back answered (completed,
returned or rejected) and that it has not yet settled, with the answering Agents
and the settlement options. Each item carries only its role, WI, contract ID,
kind, status, main_only, offering Agent, offer instant and optional deadline.
Purpose, resources, sessions and every other WI fact stay behind native
authentication.

Beside the contracts, `pull_requests` lists the results of pull requests whose
latest round the Agent registered on an open WI, so the gate can tell the
holding session without a human prompt: merged by the kernel, changes
requested, checks failed, merge failed or blocked, or human confirmation
required, each for 24 hours after it happened. A row carries the WI, the
round's candidate ID, repository, number, status, head, instant, the kernel's
next step and, after a review, its score and first-line summary. Older gates
ignore the separate list.

A pull request result goes only to the session that made the round's head:
the session that registered `submit_pull_request` with that head. Until the
journal shows that session ended, the row carries `author_ended: false` and, on
the surface the session registered on, `author_key`, the same one-way digest as
`holder_key` but of the registering session; the Relay delivers it there alone,
waiting while that conversation is busy, and no other surface or session
delivers it. The journal shows the session ended when, after registering,
it handed off the WI holding the round (rollover: `TransferReserved` in an
entry it committed, on the WI or, for a child, its parent), or switched away
from it (its `request_switch` entered in the target by `continue_here` with
the Host's switch proof, or followed by another session holding the WI). A
round registered before rounds recorded the entry may have come from a
scheduler run nothing can reach, so it counts as ended: its holder hears of it.
A continuation or takeover by another session does not end it, nor does a
conversation missing on some node. Then the row says `author_ended: true`, carries no
`author_key`, and the WI holder's session (`target.holder_key`) receives it.
A round registered by a scheduler run (`author_entry: scheduler`) goes to no
session: that run is a fresh native session that never enters a conversation,
and its result is not the holder's conversation to answer. Its row says
`author_unattended: true` and `author_ended: false` and carries no
`author_key`, so no gate delivers it; the result stays in the kernel's pull
request record, this inbox and Stats.

A main-only recipient contract may name the recipient's own target WI; a
requester contract is settled on the WI it was offered from, which is therefore
its target. For either the inbox reports who holds that WI: the inbox Agent on
this surface (`recipient_here`), the inbox Agent on another surface, another
Agent, nobody, or unreadable. Only for the inbox Agent on this surface it adds
`holder_key`, a one-way digest of the holding session reference that only a
reader holding that session's native ID can recompute; the Relay uses it to
deliver the contract to that one conversation. `held` lists every active WI the
inbox Agent holds, with the same holder report, so a scheduled wake can reach
the conversation holding a named WI.

`board` is the human's view for Stats (exported with `stats-facts`): each
contract with its WI title, the offering and recipient Agents, the first line
of its purpose, its status, its timeline and who acts next. Reasons appear only
as first-line summaries; sessions, evidence and resources never appear.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
import time
from pathlib import Path
from typing import Any

from . import children, collaboration, pull_requests
from .inbox_schema import validate
from .kernel import Kernel
from .model import Json, Rejected, digest, identity
from .review_dispatch import hold_lock, installation_fingerprint, recall, remember

SCHEMA = "harness.collaboration_inbox/v1"
OPEN = frozenset({"draft", "active"})


def offered_at(history: list[Json], contract_id: str) -> str | None:
    """Commit instant of the journal entry that offered the contract."""
    for entry in history:
        for event in entry["events"]:
            if (
                event["kind"] == "CollaborationOffered"
                and event["payload"].get("contract_id") == contract_id
            ):
                return str(entry["at"])
    return None


SUMMARY = 80
SETTLED_WINDOW = timedelta(hours=24)
TERMINAL = frozenset({"completed", "terminated"})
DECIDED = {"accept": "accepted", "reject": "rejected", "return": "returned", "complete": "completed"}
# One status per contract; with several recipients the most pressing answer wins.
PRESSING = ("returned", "pending", "accepted", "rejected", "completed")


def summary(text: str) -> str:
    """First non-empty line, at most SUMMARY characters."""
    line = next((part.strip() for part in text.splitlines() if part.strip()), "")
    return line if len(line) <= SUMMARY else line[: SUMMARY - 1] + "…"


def instant(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def timelines(history: list[Json]) -> dict[str, list[Json]]:
    """Every collaboration step per contract in journal order. A reassignment
    withdraws one contract and offers its successor in the same entry."""
    steps: dict[str, list[Json]] = {}
    for entry in history:
        kinds = [(e["kind"], e["payload"].get("contract_id")) for e in entry["events"]]
        withdrawn = [c for k, c in kinds if k == "CollaborationWithdrawn"]
        offered = [c for k, c in kinds if k == "CollaborationOffered"]
        moved = len(withdrawn) == 1 and len(offered) == 1
        for event in entry["events"]:
            data = event["payload"]
            if event["kind"] == "CollaborationOffered":
                step: Json = {"action": "offered", "actor": data["offered_by"]["actor"]}
                if moved:
                    step["previous_contract_id"] = withdrawn[0]
            elif event["kind"] == "CollaborationResponded":
                step = {
                    "action": DECIDED[data["decision"]],
                    "actor": data["actor"],
                    "reason": summary(data["reason"]),
                }
            elif event["kind"] == "CollaborationWithdrawn":
                step = {
                    "action": "reassigned" if moved else "withdrawn",
                    "actor": data["actor"],
                    "reason": summary(data["reason"]),
                }
                if moved:
                    step["successor_contract_id"] = offered[0]
            else:
                continue
            steps.setdefault(data["contract_id"], []).append({"at": entry["at"], **step})
    return steps


def status(item: Json) -> str:
    if item["withdrawn"]:
        return "withdrawn"
    answers = {response["status"] for response in item["responses"].values()}
    return next(s for s in PRESSING if s in answers)


def settled(item: Json) -> bool:
    """Completed, rejected or withdrawn; an accepted transfer of full
    responsibility is settled as well."""
    return item["withdrawn"] or all(
        response["status"] in {"completed", "rejected"}
        or item["kind"] == "responsibility"
        and response["status"] == "accepted"
        for response in item["responses"].values()
    )


# What a recipient may answer, by its response, on an open offering WI.
OPEN_ACTIONS = {"pending": ["accept", "reject"], "accepted": ["complete", "return"]}


def next_step(state: Json, key: str, item: Json) -> Json | None:
    """Who acts next: owing recipients first, then the requester on an open
    WorkItem. On an offering WI no longer open only closing answers remain.

    Recipients whose answers differ (one pending, one accepted) are listed as
    `groups`, each with its own actions; top-level `actors` and `actions` are
    then the first group, for readers that predate `groups`."""
    if item["withdrawn"]:
        return None
    owing = {
        actor: owed.get("actions") or OPEN_ACTIONS[owed["status"]]
        for actor in item["responses"]
        for owed in collaboration.awaiting(state, actor)
        if owed["contract_id"] == key
    }
    if owing:
        groups: dict[tuple[str, ...], list[str]] = {}
        for actor in sorted(owing):
            groups.setdefault(tuple(owing[actor]), []).append(actor)
        step: Json = {"role": "recipient", "actors": sorted(owing)}
        if len(groups) == 1:
            return {**step, "actions": list(next(iter(groups)))}
        listed = [{"actors": actors, "actions": list(actions)}
                  for actions, actors in groups.items()]
        # Readers that predate `groups` (an older Stats) read top-level
        # `actors` and `actions`: the first group, so every action shown is one
        # its recipients may give.
        return {**step, **listed[0], "groups": listed}
    if state["status"] not in OPEN:
        return None
    settler = collaboration.settler(state, item)
    settle = [
        owed
        for owed in (collaboration.awaiting_settlement(state, settler) if settler else [])
        if owed["contract_id"] == key
    ]
    if settle:
        return {
            "role": "requester",
            "actors": [settler],
            "actions": settle[0]["options"],
        }
    return None


def board(wi: str, title: str, state: Json, history: list[Json], now: str) -> list[Json]:
    """Contracts still open on a non-terminal WI, plus those settled within 24 hours."""
    steps = timelines(history)
    rows = []
    for key, item in state.get("collaborations", {}).items():
        timeline = steps.get(key, [])
        done = settled(item)
        if done:
            if not timeline or instant(now) - instant(timeline[-1]["at"]) > SETTLED_WINDOW:
                continue
        elif state["status"] in TERMINAL:
            continue
        offered = item["offered_by"]
        rows.append(
            {
                "work_item_id": wi,
                "work_item_title": title,
                "contract_id": key,
                "kind": item["kind"],
                "required": item["required"],
                "main_only": collaboration.main_only(item),
                **({"deadline": item["deadline"]} if "deadline" in item else {}),
                "offered_by": {"actor": offered["actor"], "surface": offered["surface"]},
                "recipients": [
                    {
                        "actor": r["principal"]["actor"],
                        **(
                            {"surface": r["principal"]["surface"]}
                            if "surface" in r["principal"]
                            else {}
                        ),
                    }
                    for r in item["recipients"]
                ],
                "purpose": summary(item["purpose"]),
                "status": status(item),
                "settled": done,
                "timeline": timeline,
                "next": next_step(state, key, item),
            }
        )
    return rows


# Pull request results the registering Agent should hear of, each within PR_WINDOW.
PR_RESULTS = frozenset({"merged", "changes_requested", "checks_failed", "merge_failed",
                        "merged_outside_kernel", "merge_blocked", "human_confirmation_required"})
PR_WINDOW = timedelta(hours=24)
PR_NEXT = {
    "merge_failed": ("submit_pull_request",
                     "Read the merge observation, repair its cause and register a new head"),
}


# Relay's delivery accepts at most this many check names, each one line of at most CHECK_NAME characters.
CHECKS_SHOWN = 16
CHECK_NAME = 200


def shown_checks(block: Json) -> Json:
    """The failed check names a delivery can carry, and how many it leaves out."""
    names = [" ".join(str(name).split()) for name in block["failed_checks"]]
    names = [name if len(name) <= CHECK_NAME else name[: CHECK_NAME - 1] + "…" for name in names if name]
    omitted = int(block.get("failed_checks_omitted") or 0) + max(0, len(names) - CHECKS_SHOWN)
    return {"failed_checks": names[:CHECKS_SHOWN], **({"failed_checks_omitted": omitted} if omitted else {})}


def observed_at(history: list[Json], effect_id: str | None) -> str | None:
    """Commit instant of the latest read-back of an effect."""
    found = None
    for entry in history:
        for event in entry["events"]:
            if event["kind"] == "EffectObserved" and event["payload"].get("effect_id") == effect_id:
                found = str(entry["at"])
    return found


def pull_request_results(
    wi: str, state: Json, history: list[Json], actor: str, now: str
) -> list[Json]:
    """Recent results of the pull requests whose latest round `actor` registered."""
    rows = []
    for pr in pull_requests.records(state).values():
        item = pr["rounds"][-1]
        if pr.get("withdrawn") or item["author"]["actor"] != actor:
            continue
        value = pull_requests.status(state, pr)
        low = pull_requests.closing_review(pr) if value == "changes_requested" else None
        # A PR closed for a low score answers with its closing, not a later round's merge.
        block = None if low is not None else pull_requests.merge_block(state, item)
        if value == "merge_pending" and block is not None:
            value = "merge_blocked"
        if value not in PR_RESULTS:
            continue
        review = low or item["review"]
        if item["merge_effect"] is not None and low is None and value != "human_confirmation_required":
            at = observed_at(history, item["merge_effect"])
        else:
            at = review["at"] if review is not None else item["submitted_at"]
        if at is None or instant(now) - instant(at) > PR_WINDOW:
            continue
        if block is not None:
            intent, action = block["recovery"], block["agent_action"]
        elif step := pull_requests.holder_step(pr, item, value):
            intent, action = step["intent"], step["agent_action"]
        else:
            intent, action = PR_NEXT.get(value, (None, None))
        rows.append({
            "role": "submitter",
            "work_item_id": wi,
            "candidate_id": item["candidate_id"],
            "repository": pr["repository"],
            "number": pr["number"],
            "status": value,
            "head_sha": item["head_sha"],
            "at": at,
            **({"next": {"intent": intent, "agent_action": action,
                         **(shown_checks(block) if block and block.get("failed_checks") else {})}}
               if intent else {}),
            **({"review": {"score": review["score"], "summary": summary(review["reason"])}}
               if review is not None and value != "merged" else {}),
            "target_work_item_id": wi,
            "author_session": item["author"],
            # A round registered before the kernel recorded the entry: unknown.
            "author_entry": item.get("author_entry", UNKNOWN_ENTRY),
            "submitted_at": item["submitted_at"],
        })
    return rows


HOLDER_KEY = "collab_delivery_holder"


def holder_key(session_ref: str) -> str:
    """Domain-separated from every other export of a session reference."""
    return digest([HOLDER_KEY, session_ref])


def target(work_item_id: str, actor: str, surface: str | None,
           holders: dict[str, Json | None], unreadable: set[str],
           statuses: dict[str, str] | None = None) -> Json:
    """Who holds the target WI and its status: `unknown` when the read did not
    replay it (unreadable or not in the ledger); `ended` once it is completed or
    terminated."""
    found = (statuses or {}).get(work_item_id, "unknown")
    state: Json = {"status": found, **({"ended": True} if found in TERMINAL else {})}
    if work_item_id in unreadable:
        return {"work_item_id": work_item_id, "holder": "unavailable", **state}
    holder = holders.get(work_item_id)
    if holder is None:
        return {"work_item_id": work_item_id, "holder": "absent", **state}
    if holder["actor"] != actor:
        return {"work_item_id": work_item_id, "holder": "other", **state}
    if surface is None or holder["surface"] != surface:
        return {"work_item_id": work_item_id, "holder": "recipient_elsewhere", **state}
    return {"work_item_id": work_item_id, "holder": "recipient_here",
            "holder_key": holder_key(holder["session"]), **state}


def handoffs(history: list[Json]) -> Json:
    """The few journal facts that can end a session, kept instead of the history:
    rollovers (`TransferReserved`) and Agent switches asked (`request_switch`)
    with who committed them and when, and the attested switch proofs that a
    `continue_here` entered with (`SessionContinued.source`)."""
    found: Json = {"transfers": [], "switches": [], "entered": set()}
    for entry in history:
        kinds = {e["kind"] for e in entry["events"]}
        principal = entry["semantics"].get("principal")
        if "TransferReserved" in kinds:
            found["transfers"].append((str(entry["at"]), principal))
        asked = (entry.get("result") or {}).get("switch_request")
        if isinstance(asked, dict) and isinstance(asked.get("target"), str):
            found["switches"].append(
                (str(entry["at"]), principal, entry["request_id"], asked["target"]))
        found["entered"].update(
            e["payload"]["source"] for e in entry["events"] if e["kind"] == "SessionContinued")
    return found


# The entry of a round registered before rounds recorded it.
UNKNOWN_ENTRY = "unrecorded"


def session_ended(index: dict[str, Json], lineage: list[str], session: Json, since: str,
                  entry: Any = None, holder: Json | None = None) -> bool:
    """The kernel's own record that `session` will take no more turns on this
    round's WI. A round whose entry was never recorded may be a scheduler run
    nothing can reach, so it counts as ended (the holder may hear of it once
    more, never not at all). Otherwise the session, after registering, handed
    the WI (or a child's parent) over by rollover, or switched away from it:
    its `request_switch` was entered in the target by `continue_here` with the
    Host's switch proof, or, since some entries succeed without that event, the
    WI is now held by another session (`holder`). No conversation missing on
    some node counts. Scheduler rounds never reach here (see `inbox`)."""
    if entry == UNKNOWN_ENTRY:
        return True
    start = instant(since)
    entered = set().union(*(index[wi]["entered"] for wi in index))
    for wi in lineage:
        found = index.get(wi)
        if found is None:
            continue
        if any(who == session and instant(at) >= start for at, who in found["transfers"]):
            return True
        if any(who == session and instant(at) >= start and (
                holder is not None and holder != session
                or digest({"source": session, "source_wi": wi, "request_id": request,
                           "target": target}) in entered)
               for at, who, request, target in found["switches"]):
            return True
    return False


def parent_state(conn: Any, namespace: str, wi: str) -> Json:
    state = Kernel._replay(conn, namespace, wi)[0]
    if state is None:
        raise Rejected("journal_invalid", "Parent has no original facts")
    return state


def concerned(state: Json) -> set[str]:
    """Every Agent a WI can owe an inbox row: a contract's recipients
    (`awaiting`), its settler (`awaiting_settlement`) and the registering Agent
    of each pull request's latest round (`pull_request_results`)."""
    found: set[str] = set()
    for item in state.get("collaborations", {}).values():
        found.update(item["responses"])
        settler = collaboration.settler(state, item)
        if settler:
            found.add(settler)
    found.update(pr["rounds"][-1]["author"]["actor"] for pr in pull_requests.records(state).values())
    return found


def read(storage: Any, namespace: str, actors: list[str] | None, surface: str | None,
         now: str) -> Json:
    """One consistent read: for each named Agent (with None, every Agent the
    ledger names), the contracts awaiting it on every Draft or active WI, as
    recipient and as requester, its recent pull request results there and the
    WIs it holds. `select` turns it into one Agent's inbox."""
    for actor in actors or []:
        identity(actor)
    lanes: dict[str, Json] = {actor: {"items": [], "pull_requests": []} for actor in actors or []}
    holders: dict[str, Json | None] = {}
    statuses: dict[str, str] = {}
    index: dict[str, Json] = {}
    parents: dict[str, str | None] = {}
    unavailable: list[Json] = []
    with storage.connection(write=False, collection="list") as conn:
        # A parent first seen through a child keeps its replay until its main
        # turn. Processed WIs retain only the authority fields children.follow
        # needs; no completed main turn keeps a history or full state alive.
        replays: dict[str, tuple[Json | None, int, str, list[Json]]] = {}
        parent_states: dict[str, Json | None] = {}
        errors: dict[str, tuple[str, str]] = {}

        def replay(wi: str) -> tuple[Json | None, int, str, list[Json]]:
            if wi in errors:
                raise Rejected(*errors[wi])
            if wi not in replays:
                try:
                    replays[wi] = Kernel._replay(conn, namespace, wi)
                except Rejected as exc:
                    # Exception tracebacks would retain the replay's full locals.
                    errors[wi] = (exc.code, exc.reason)
                    raise
            return replays[wi]

        def parent(wi: str) -> Json:
            state = parent_states[wi] if wi in parent_states else replay(wi)[0]
            if state is None:
                raise Rejected("journal_invalid", "Parent has no original facts")
            return state

        def process(wi: str) -> None:
            try:
                state, _, _, history = replay(wi)
                if state is None:
                    parent_states[wi] = None
                    raise Rejected("journal_invalid", "Collection entry has no original facts")
                parent_states[wi] = {key: state[key] for key in
                                     ("status", "holder", "generation", "successions")
                                     if key in state}
                statuses[wi] = str(state["status"])
                # A child follows its parent's current holder, when active.
                state = children.followed(state, parent)
                holders[wi] = state.get("holder") if state["status"] == "active" else None
                index[wi], parents[wi] = handoffs(history), state.get("parent")
                if state["status"] not in OPEN:
                    # Recipients may still close what they owe on a WI no longer open.
                    for actor in actors if actors is not None else sorted(
                            {a for item in state.get("collaborations", {}).values()
                             for a in item["responses"]}):
                        owed = owed_items(wi, state, history, actor)
                        if owed:
                            lanes.setdefault(actor, {"items": [], "pull_requests": []})[
                                "items"] += owed
                    return
                for actor in actors if actors is not None else sorted(concerned(state)):
                    lane = lanes.setdefault(actor, {"items": [], "pull_requests": []})
                    lane["pull_requests"] += pull_request_results(wi, state, history, actor, now)
                    lane["items"] += owed_items(wi, state, history, actor)
            finally:
                replays.pop(wi, None)

        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='collection_errors'"
        ).fetchone():
            unavailable = [
                {"wi": row["wi"], "code": row["code"]}
                for row in conn.execute("SELECT wi, code FROM collection_errors ORDER BY wi")
            ]
        heads = conn.execute(
            "SELECT wi FROM journal_heads WHERE namespace=? ORDER BY wi", (namespace,)
        ).fetchall()
        for head in heads:
            wi = head["wi"]
            try:
                process(wi)
            except Rejected as exc:
                unavailable.append({"wi": wi, "code": exc.code})
    unreadable = {row["wi"] for row in unavailable}
    for actor in actors if actors is not None else sorted(
            set(lanes) | {h["actor"] for h in holders.values() if h is not None}):
        lane = lanes.setdefault(actor, {"items": [], "pull_requests": []})
        for item in lane["items"] + lane["pull_requests"]:
            if "target_work_item_id" in item:
                item["target"] = target(item.pop("target_work_item_id"), actor, surface,
                                        holders, unreadable, statuses)
        for row in lane["pull_requests"]:
            # The round's registering session made its head: it alone receives the
            # result until the journal shows it ended; then the WI holder does. A
            # scheduler run's result goes to no session.
            author, since = row.pop("author_session"), row.pop("submitted_at")
            entry = row.pop("author_entry")
            if entry == collaboration.UNATTENDED_ENTRY:
                row["author_unattended"], row["author_ended"] = True, False
                continue
            lineage = [row["work_item_id"], *([parents[row["work_item_id"]]]
                                             if parents.get(row["work_item_id"]) else [])]
            row["author_ended"] = session_ended(index, lineage, author, since, entry,
                                                holders.get(row["work_item_id"]))
            if not row["author_ended"] and surface is not None and author.get("surface") == surface:
                row["author_key"] = holder_key(author["session"])
        # The WIs this Agent's sessions hold, for scheduled wakes of a held session.
        lane["held"] = [target(wi, actor, surface, holders, unreadable, statuses)
                        for wi, holder in sorted(holders.items())
                        if holder is not None and holder["actor"] == actor]
    found = {
        "inboxes": lanes,
        "unavailable_items": unavailable,
        "coverage": "partial" if unavailable else "complete",
        "read_at": now,
    }
    validate(found)
    return found


def owed_items(wi: str, state: Json, history: list[Json], actor: str) -> list[Json]:
    """The contracts `actor` owes on one open WI: as recipient, then as requester."""
    items = []
    for owed in collaboration.awaiting(state, actor):
        item = state["collaborations"][owed["contract_id"]]
        items.append(
            {
                "role": "recipient",
                "work_item_id": wi,
                "contract_id": owed["contract_id"],
                "kind": owed["kind"],
                "status": owed["status"],
                "main_only": owed["main_only"],
                "offered_by": item["offered_by"]["actor"],
                "offered_at": offered_at(history, owed["contract_id"]),
                **({"deadline": owed["deadline"]} if "deadline" in owed else {}),
                **({"target_work_item_id": owed["target_work_item_id"]}
                   if owed["main_only"] and "target_work_item_id" in owed else {}),
                **({key: owed[key] for key in ("origin_status", "actions")}
                   if "origin_status" in owed else {}),
            }
        )
    for owed in collaboration.awaiting_settlement(state, actor):
        item = state["collaborations"][owed["contract_id"]]
        items.append(
            {
                "role": "requester",
                "work_item_id": wi,
                "contract_id": owed["contract_id"],
                "kind": owed["kind"],
                "status": owed["status"],
                "main_only": collaboration.main_only(item),
                "offered_by": item["offered_by"]["actor"],
                "offered_at": offered_at(history, owed["contract_id"]),
                **({"deadline": item["deadline"]} if "deadline" in item else {}),
                "answered_by": owed["answered_by"],
                "options": owed["options"],
                # Only the holder of the offering WI settles (SETTLE_ACTION).
                "target_work_item_id": wi,
            }
        )
    return items


def select(found: Json, actor: str, now: str) -> Json:
    """One Agent's inbox from a `read`, at `now` (not before the read): a pull
    request result older than PR_WINDOW by now is dropped. An Agent the read
    did not name is owed nothing and holds nothing."""
    identity(actor)
    lane = found["inboxes"].get(actor, {"items": [], "pull_requests": [], "held": []})
    return {
        "schema": SCHEMA,
        "status": "read_only",
        "actor": actor,
        "items": lane["items"],
        "pull_requests": [row for row in lane["pull_requests"]
                          if instant(now) - instant(row["at"]) <= PR_WINDOW],
        "held": lane["held"],
        "unavailable_items": found["unavailable_items"],
        "coverage": found["coverage"],
        "source": "journal",
    }


def inbox(storage: Any, namespace: str, actor: str, surface: str | None = None,
          now: str | None = None) -> Json:
    """One Agent's inbox from its own read of the ledger."""
    identity(actor)
    now = now or datetime.now(timezone.utc).isoformat()
    return select(read(storage, namespace, [actor], surface, now), actor, now)


INDEX_SCHEMA = "harness.collaboration_inbox_index/v1"
# A bound on inputs outside the ledger head and installation (a transient read error).
INDEX_MAX_AGE = timedelta(minutes=10)
INDEX_LIMIT = 64 << 20
# Under the gate's 100-second inbox timeout; a gate that waits longer skips.
INDEX_WAIT_SECONDS = 75.0


def shared(storage: Any, namespace: str, actor: str, surface: str | None, root: Path,
           fingerprint: str, wait: float = INDEX_WAIT_SECONDS,
           clock: Any = lambda: datetime.now(timezone.utc)) -> Json:
    """One Agent's inbox from the installation's shared index of every Agent.

    The index is one `read` for all Agents, bound to the production head it
    read and to this installation, and used while that head is still the
    current one and it is younger than INDEX_MAX_AGE. Otherwise one reader,
    under the shared lock, reads the ledger once and writes the index; the
    others wait for it and use its index. A reader that cannot take the lock
    within `wait` is refused with `inbox_busy` and reads nothing itself."""
    identity(actor)
    path = root / ".collaboration-inbox.index.json"

    deadline = time.monotonic() + max(0.0, wait)
    held = hold_lock(root / ".collaboration-inbox.lock", max(0.0, deadline - time.monotonic()))
    if held is None:
        raise Rejected("inbox_busy", "Another reader is reading the shared inbox index")
    with held:
        remaining = deadline - time.monotonic()
        if remaining <= 0 and wait > 0:
            raise Rejected("inbox_busy", "Inbox read budget exhausted")
        try:
            head: str | None = storage.remote_head(timeout=max(0.001, min(60.0, remaining)))
        except Rejected:
            if time.monotonic() >= deadline and wait > 0:
                raise Rejected("inbox_busy", "Inbox read budget exhausted") from None
            head = None
        if time.monotonic() >= deadline and wait > 0:
            raise Rejected("inbox_busy", "Inbox read budget exhausted")
        record = recall(path, INDEX_SCHEMA, INDEX_LIMIT)
        valid = (head is not None and record is not None and record.get("head") == head
                 and record.get("fingerprint") == fingerprint)
        if valid and record is not None:
            try:
                read_at = instant(record["read_at"])
                # Check integrity first, then the same complete schema used by read().
                valid = (record["inboxes_sha256"] == digest(record["inboxes"])
                         and read_at <= clock() < read_at + INDEX_MAX_AGE)
                if valid:
                    validate({key: record[key] for key in
                              ("inboxes", "unavailable_items", "coverage", "read_at")})
            except (KeyError, TypeError, ValueError, AttributeError, Rejected):
                valid = False
        if not valid:
            record = read(storage, namespace, None, surface, clock().isoformat())
            validate(record)
            record.update(schema=INDEX_SCHEMA, fingerprint=fingerprint, head=storage.last_revision,
                          inboxes_sha256=digest(record["inboxes"]))
            remember(path, record)
        assert record is not None
    return select(record, actor, clock().isoformat())


def main(entry: Path, argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="List the original collaboration contracts awaiting one Agent"
    )
    parser.add_argument("--actor", required=True)
    args = parser.parse_args(argv)
    try:
        from .effect_service import ServiceHost
        from .production_ledger import ProductionLedger

        host = ServiceHost(entry)
        ledger = ProductionLedger(host.policy["production_ledger"], host.policy["namespace"])
        response = shared(ledger, host.policy["namespace"], args.actor, host.policy["surface"],
                          Path(host.policy["views_root"]),
                          installation_fingerprint(entry, host.policy),
                          wait=min(INDEX_WAIT_SECONDS, max(0.001,
                              float(os.environ.get("PULSE_INBOX_BUDGET", INDEX_WAIT_SECONDS)))))
        # The installation that read the ledger must still be the active one.
        host.authenticate(host.handle)
        response["ledger"] = {
            "identity": host.policy["production_ledger"]["identity"],
            "ref": host.policy["production_ledger"]["ref"],
        }
        # A Relay recomputes holder_key from its own sessions' native IDs.
        response["holder_scope"] = {
            "namespace": host.policy["namespace"],
            "surface": host.policy["surface"],
        }
    except Rejected as exc:
        response = Kernel._error(exc)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        response = Kernel._error(
            Rejected("source_unavailable", "Inbox input unavailable: " + type(exc).__name__)
        )
    print(json.dumps(response, ensure_ascii=False, sort_keys=True))
    return 0 if response.get("status") == "read_only" else 2
