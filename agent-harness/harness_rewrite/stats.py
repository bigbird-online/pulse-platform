"""Read-only WorkItem facts for the Stats read model.

Stats counts and ages WorkItems from these journal facts instead of scanning
legacy ledger files, and shows collaboration contracts from the same read
(`collaboration_inbox.board`). ComputeCost reads each item's `completions` as
accepted WI Outcomes and its `merged_pull_requests` as the WI's output: pull
requests the core merged itself and read back. Stats' pipeline card reads
`pull_request_pipeline`: each registered PR not yet merged (anywhere) or withdrawn, at its
current round only, with that round's journal timeline. `parent` names a child's parent
WorkItem (null otherwise); `rollovers` lists the WI's completed session
rollovers. A completion's `verification` is `independent`,
`human`, or `agent_review` (a child accepted by its parent holder's review). The export carries no Host
identity, grant or lifecycle authority and never writes the ledger.
"""

from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
from typing import Any

from . import children, collaboration_inbox, pull_requests
from .delivery import retry_policy
from .domain import advance, public_state
from .kernel import Kernel
from .model import Json, Rejected, digest

SCHEMA = "harness.stats_facts/v1"
CLOSING = {"completed": "WorkCompleted", "terminated": "WorkTerminated"}


def main_only(state: Json, created_by_human: bool | None) -> bool:
    """The owner's main-body label, recorded at creation or carried from history.

    WorkItems created before the label was recorded keep their original label;
    otherwise standard ones belong to the main body, and lightweight ones do
    when their creation source was the owner's own input.
    """
    label = state.get("main_only")
    if label is None:
        record = (state.get("production") or {}).get("record") or {}
        original = (state.get("legacy_import") or {}).get("original_metadata") or {}
        label = record.get("main_only", original.get("main_only"))
    if label is None:
        label = state["profile"] == "standard" or created_by_human
    return label is True


def created_by_human(conn: Any, namespace: str, history: list[Json]) -> bool | None:
    """Whether the creation source bytes are an owner's native input."""
    created = [e for e in history[0]["events"] if e["kind"] == "WorkItemCreated"]
    if not created:
        return None
    row = conn.execute(
        "SELECT content FROM originals WHERE namespace=? AND digest=?",
        (namespace, created[0]["payload"]["source"]),
    ).fetchone()
    if row is None:
        return None
    try:
        source = json.loads(row[0])
    except ValueError:
        return None
    return isinstance(source, dict) and "native_header" not in source and "source" in source


def completions(history: list[Json]) -> list[Json]:
    """Each accepted completion as of its own revision, as opaque digests.

    The accepted records or candidate, their artifacts and the acceptance
    decision are hashed; paths, prose and sessions do not leave the core.
    """
    if not any(e["kind"] == "WorkCompleted" for entry in history for e in entry["events"]):
        return []
    result: list[Json] = []
    state: Json | None = None
    for entry in history:
        # The replay owns its state; each decision's events are applied as a copy.
        state = advance(state, deepcopy(entry["events"]))
        for event in entry["events"]:
            if event["kind"] != "WorkCompleted" or state is None:
                continue
            data = event["payload"]
            # Exploratory work completes on the same human-accepted records.
            if data.get("profile") in {"lightweight", "exploratory"}:
                records = {r.get("record_id"): r for r in state["records"] if r["kind"] == "WorkRecorded"}
                ids = sorted(data["record_ids"])
                artifacts = [a for i in ids for a in records[i]["record"]["artifacts"]]
                candidate = digest(["records", ids])
                if data.get("review_id"):
                    # A child accepted by its parent holder's review_child, not a human.
                    acceptance = digest(["child_review", data["review_id"], sorted(data["acceptance_refs"])])
                    verification = "agent_review"
                else:
                    acceptance = digest([data["source_digest"], sorted(data["acceptance_refs"])])
                    verification = "human"
            else:
                item = state["candidates"][data["candidate_id"]]
                artifacts = item["content"]["artifacts"]
                candidate = item["content_digest"]
                acceptance = digest([data["review_id"], data.get("verification_id"), data.get("waiver_id")])
                verification = "independent" if data.get("verification_id") else "human"
            principal = (entry.get("semantics") or {}).get("principal") or {}
            result.append({
                "revision": entry["revision"],
                "at": entry["at"],
                "actor": principal.get("actor"),
                "profile": state["profile"],
                "title": public_state(state)["title"],
                "candidate": candidate,
                "artifacts": digest(artifacts),
                "acceptance": acceptance,
                "verification": verification,
            })
    return result


def merged_pull_requests(state: Json, history: list[Json]) -> list[Json]:
    """Each pull request registered on this WI that the core merged and read back.

    Only a merge effect observed as success counts; a PR merged on GitHub
    without the core's own attempt is a failure there and never appears.
    ``score`` is the review of the merged head (None when a human confirmed
    it without one); ``reviewed_rounds`` counts every reviewed round of the PR;
    ``observed_at`` is when the core committed the read-back.
    """
    observed: dict[Any, str] = {}
    for entry in history:
        for event in entry["events"]:
            data = event.get("payload") or {}
            if (event["kind"] == "EffectObserved"
                    and (data.get("observation") or {}).get("outcome") == "success"):
                observed.setdefault(data.get("effect_id"), entry["at"])
    rows: list[Json] = []
    for pr in pull_requests.records(state).values():
        if pull_requests.status(state, pr) != "merged":
            continue
        item = pr["rounds"][-1]
        details = pull_requests.last_observation(state, item) or {}
        review = item["review"]
        rows.append({
            "repository": pr["repository"],
            "number": pr["number"],
            "head_sha": item["head_sha"],
            "merge_commit": details.get("merge_commit"),
            "merged_at": details.get("merged_at"),
            "observed_at": observed.get(item["merge_effect"]),
            "score": review["score"] if review is not None else None,
            "reviewed_rounds": pull_requests.reviewed_rounds(pr),
            "decision": "human" if item["confirmation"] is not None else "review",
        })
    return sorted(rows, key=lambda r: (r["repository"], r["number"]))


PIPELINE_TIMELINE_LIMIT = 40
PIPELINE_NAMES_LIMIT = 5
# Journal events of a current round, by the effect role they act on.
EFFECT_STEPS = {"EffectRequested": "requested", "EffectAttemptStarted": "started",
                "EffectObserved": "observed", "EffectRetryRequested": "retry_requested",
                "EffectCancelled": "cancelled"}
PR_STEPS = {"PullRequestSubmitted": "registered", "PullRequestReviewReceived": "review_received",
            "PullRequestReviewed": "reviewed", "PullRequestMergeConfirmed": "confirmed"}


def _checks(value: Any) -> Json | None:
    if not isinstance(value, dict):
        return None
    names = {k: [n for n in value.get(k) or [] if isinstance(n, str)] for k in ("passed", "failed", "pending")}
    # The core keeps a bounded sample of names per group and counts the rest in `omitted`.
    raw_omitted = value.get("omitted")
    omitted = raw_omitted if isinstance(raw_omitted, dict) else {}
    extra = {k: n if isinstance(n, int) and not isinstance(n, bool) and n > 0 else 0
             for k, n in omitted.items()}
    return {
        "state": value.get("state"),
        "total": value.get("total"),
        **{k: len(v) + extra.get(k, 0) for k, v in names.items()},
        "failed_names": names["failed"][:PIPELINE_NAMES_LIMIT],
        "pending_names": names["pending"][:PIPELINE_NAMES_LIMIT],
        "overridden": value.get("overridden") is True,
    }


def pull_request_pipeline(state: Json, history: list[Json]) -> list[Json]:
    """Each registered pull request not yet merged (anywhere) or withdrawn, at its current round.

    One row per repository and number (the core keys them so); earlier rounds and
    their effects stay out. ``timeline`` lists the current round's own journal
    events with the commit time of each, so a reader can tell when the round
    entered its present phase; nothing is inferred here beyond each retry
    request's ``budget_exhausted``: whether the kernel's retry budget was spent
    (the merge stood blocked) when it was requested. A registration the core
    refused never reached the journal and so never appears.
    """
    landed = {"merged", "merged_outside_kernel", "withdrawn"}
    open_prs = {name: pr for name, pr in pull_requests.records(state).items()
                if pull_requests.status(state, pr) not in landed}
    if not open_prs:
        return []
    rounds = {pr["rounds"][-1]["candidate_id"]: name for name, pr in open_prs.items()}
    roles: dict[Any, tuple[str, str]] = {}
    for name, pr in open_prs.items():
        item = pr["rounds"][-1]
        if item.get("review_dispatch"):
            roles[item["review_dispatch"]] = (name, "dispatch")
        if item["merge_effect"]:
            roles[item["merge_effect"]] = (name, "merge")
    timelines: dict[str, list[Json]] = {name: [] for name in open_prs}
    # Each effect's attempts and retry offset as of the event being read, to tell
    # whether a retry lifted a spent budget or came while attempts remained.
    budgets: dict[Any, Json] = {effect_id: {"attempts": []} for effect_id in roles}
    for entry in history:
        for event in entry["events"]:
            data = event.get("payload") or {}
            kind = event["kind"]
            if kind in PR_STEPS and data.get("candidate_id") in rounds:
                step: Json = {"at": entry["at"], "step": PR_STEPS[kind]}
                if kind == "PullRequestReviewed":
                    review = data.get("review") or {}
                    step.update(passed=review.get("passed"), score=review.get("score"))
                timelines[rounds[data["candidate_id"]]].append(step)
            elif kind in EFFECT_STEPS and data.get("effect_id") in roles:
                name, role = roles[data["effect_id"]]
                step = {"at": entry["at"], "step": role + "_" + EFFECT_STEPS[kind]}
                budget = budgets[data["effect_id"]]
                if kind == "EffectAttemptStarted":
                    budget["attempts"].append({})
                elif kind == "EffectRetryRequested":
                    step["budget_exhausted"] = retry_policy(budget)["attempts_remaining"] == 0
                    budget["retry_request"] = {"attempt_offset": data.get("attempt_offset", 0)}
                if kind == "EffectObserved":
                    observation = data.get("observation") or {}
                    details = observation.get("details")
                    step.update(outcome=observation.get("outcome"),
                                reason=details.get("reason") if isinstance(details, dict) else None)
                timelines[name].append(step)
    rows: list[Json] = []
    for name, pr in sorted(open_prs.items()):
        item = pr["rounds"][-1]
        review = item["review"]
        dispatch = state["effects"].get(item.get("review_dispatch") or "")
        merge = state["effects"].get(item["merge_effect"]) if item["merge_effect"] else None
        observed = pull_requests.last_observation(state, item) or {}
        blocked = pull_requests.merge_block(state, item)
        received = {r["attempt_id"] for r in item.get("receipts", [])}
        confirmation = item["confirmation"]
        timeline = timelines[name]
        omitted = max(0, len(timeline) - PIPELINE_TIMELINE_LIMIT)
        if omitted:
            # The registration stays: it is the round's own start.
            timeline = timeline[:1] + timeline[-(PIPELINE_TIMELINE_LIMIT - 1):]
        rows.append({
            "repository": pr["repository"],
            "number": pr["number"],
            "status": pull_requests.status(state, pr),
            "round": len(pr["rounds"]),
            "reviewed_rounds": pull_requests.reviewed_rounds(pr),
            "head_sha": item["head_sha"],
            "author": item["author"]["actor"],
            "review_block": item.get("review_block"),
            "review_requested": item["review_request"] is not None,
            "review": None if review is None else {
                "score": review.get("score"), "passed": review.get("passed"), "round": review.get("round"),
                "at": review.get("at"), "reused": bool(review.get("reused_from"))},
            "dispatch": None if dispatch is None else {
                "status": dispatch["status"], "attempts": len(dispatch["attempts"]),
                "received": bool(dispatch["attempts"]) and dispatch["attempts"][-1]["id"] in received,
                "blocked": bool((pull_requests.dispatch_view(state, item) or {}).get("blocked"))},
            "confirmation": None if confirmation is None else {
                "at": confirmation.get("at"), "override_checks": confirmation.get("override_checks") is True,
                "standing_authority": confirmation.get("merge_authority") is not None},
            "merge": None if merge is None else {
                "status": merge["status"], "reason": observed.get("reason"),
                "attempts": len(merge["attempts"]), "blocked": (blocked or {}).get("reason")},
            "checks": _checks(observed.get("checks")) if merge is not None else None,
            "timeline": timeline,
            "timeline_omitted": omitted,
        })
    return rows


def rollovers(history: list[Json]) -> list[Json]:
    """Each completed session rollover: a successor accepted the reserved transfer.

    ``requested_by`` is ``agent`` when the holder asked for it itself
    (request_rollover), else ``host`` (the human's /wi rollover). A transfer
    still reserved is not counted until its successor accepts it.
    """
    result: list[Json] = []
    reserved: Json | None = None
    for entry in history:
        for event in entry["events"]:
            if event["kind"] == "TransferReserved":
                reserved = event.get("payload") or {}
            elif event["kind"] == "TransferAccepted" and reserved is not None:
                result.append({
                    "at": entry["at"],
                    "generation": (event.get("payload") or {}).get("generation"),
                    "requested_by": "agent" if "agent_request" in reserved else "host",
                })
                reserved = None
    return result


def session_writes(history: list[Json]) -> list[Json]:
    """Each committed change a native session made to this WorkItem, keyed opaquely.

    ``session`` is ``digest(["stats_session_write", principal.session])``: a
    one-way, domain-separated key over the existing ``native_session_ref``
    digest. A reader holding the native session ID can recompute it to learn
    which WorkItems that session wrote and when; the export itself carries no
    native ID, surface, path, prose or the core's own principal reference.
    ``request_id`` is the commit's command request_id as the caller sent it:
    ComputeCost joins it to the hook record of the call that made the write,
    which tells a CC sub-agent's write from the main thread's.
    ``submitted_via`` is ``relay_host`` when the installed Relay itself
    submitted the command (recorded by the kernel from the authenticated Host
    path, never from the request text), else null. Readers must also accept
    writes without these two fields (exports before them).
    Delivery-service and other non-session commits are not session writes.
    """
    result: list[Json] = []
    for entry in history:
        principal = (entry.get("semantics") or {}).get("principal") or {}
        session = principal.get("session")
        if not entry["events"] or not isinstance(session, str) or not session.startswith("session."):
            continue
        result.append({
            "session": digest(["stats_session_write", session]),
            "actor": principal.get("actor"),
            "at": entry["at"],
            "request_id": entry.get("request_id"),
            "submitted_via": (entry.get("semantics") or {}).get("submitted_via"),
        })
    return result


def row(
    wi: str, state: Json, revision: int, history: list[Json], human: bool | None = None,
    pages: Path | None = None,
) -> Json:
    view = public_state(state)
    closing = CLOSING.get(state["status"])
    closed = [
        entry["at"]
        for entry in history
        if closing in {event["kind"] for event in entry["events"]}
    ]
    holder = state.get("holder")
    return {
        "id": wi,
        "title": view["title"],
        "summary": view.get("summary"),
        "owner": state["definition"]["owner"],
        "status": state["status"],
        "business_progress": view["business_progress"],
        "profile": state["profile"],
        "holder": holder["actor"] if isinstance(holder, dict) else None,
        "created_at": history[0]["at"],
        "updated_at": history[-1]["at"],
        "closed_at": closed[-1] if closed else None,
        "main_only": main_only(state, human),
        # The parent WorkItem of a child (create_child), else null. ComputeCost
        # sums a parent's row with its children's.
        "parent": state.get("parent"),
        "local_revision": revision,
        "completions": completions(history),
        "merged_pull_requests": merged_pull_requests(state, history),
        "pull_request_pipeline": pull_request_pipeline(state, history),
        "session_writes": session_writes(history),
        # Completed session rollovers, oldest first; Stats reads their count per WI.
        "rollovers": rollovers(history),
        "project_page": page_path(pages, wi),
    }


def page_path(pages: Path | None, wi: str) -> str | None:
    """Where the kernel's rendered project page is; None when absent or unreadable."""
    if pages is None:
        return None
    try:
        from .project_page import located

        found = located(pages, wi)
    except Exception:  # noqa: BLE001 - a derived view never breaks the facts export.
        return None
    return None if found is None else str(found["path"])


def facts(storage: Any, namespace: str, clock: str, pages: Path | None = None) -> Json:
    """One consistent read of every WorkItem journal in the namespace."""
    items: list[Json] = []
    contracts: list[Json] = []
    unavailable: list[Json] = []
    with storage.connection(write=False, collection="list") as conn:
        heads = conn.execute(
            "SELECT wi FROM journal_heads WHERE namespace=? ORDER BY wi", (namespace,)
        ).fetchall()
        for head in heads:
            wi = head["wi"]
            try:
                state, revision, _, history = Kernel._replay(conn, namespace, wi)
                if state is None or not history:
                    raise Rejected("journal_invalid", "Collection entry has no original facts")
                # A child's holder is its parent's current holder.
                state = children.followed(state, lambda other: Kernel._replay(conn, namespace, other)[0])
                human = None
                if state.get("main_only") is None and state["profile"] != "standard":
                    human = created_by_human(conn, namespace, history)
                items.append(row(wi, state, revision, history, human, pages))
                contracts.extend(
                    collaboration_inbox.board(wi, items[-1]["title"], state, history, clock)
                )
            except Rejected as exc:
                unavailable.append({"wi": wi, "code": exc.code})
    return {
        "schema": SCHEMA,
        "generated_at": clock,
        "namespace": namespace,
        "items": items,
        "collaborations": contracts,
        "unavailable_items": unavailable,
        "coverage": "partial" if unavailable else "complete",
        "source": "journal",
        "read_only": True,
    }


def main(entry: Path) -> int:
    from datetime import datetime, timezone

    from .policy import load
    from .production_install import require_active_program
    from .production_ledger import ProductionLedger

    try:
        policy = load(entry.parent / "host-policy.json")
        if "production_ledger" not in policy:
            raise Rejected("authority_denied", "Stats facts require the production ledger")
        require_active_program(entry, policy)
        ledger = ProductionLedger(policy["production_ledger"], policy["namespace"])
        pages = Path(policy["views_root"]) if policy.get("views_root") else None
        response = facts(ledger, policy["namespace"], datetime.now(timezone.utc).isoformat(), pages)
    except Rejected as exc:
        print(json.dumps({"schema": SCHEMA, "status": "rejected", "error": {"code": exc.code}}))
        return 2
    print(json.dumps(response, ensure_ascii=False, sort_keys=True))
    return 0
