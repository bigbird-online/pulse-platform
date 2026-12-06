"""Exploratory WorkItems: a draft on one operating area, its human-approved start, control
moves, and the human's acceptance (slices 1 and 2).

An exploratory WI carries one OA (operating area). The OA's current owner comes from
the platform policy (`operating_area_owners`, synced from the canonical registry);
only that Agent creates, starts, reopens or takes over exploratory work on it, and an Agent has at most one
exploratory WI in progress per OA. The kernel reads the OA's other exploratory WIs in
the same transaction (`HostContext.exploratory_area`); in the production ledger their
claims and journals are dependencies of the decision, so a concurrent decision on the
same OA turns into a conflict and is decided again on the new facts.

Every entry that moves execution to a session (reopen, assume control, continue here,
accept a transfer) checks the same ownership and uniqueness in its transaction, and
execution only moves to the sessions of the work's own Agent. Plan-graph, affiliation,
verification and child entries refuse exploratory WIs; terminate_work stays available.
"""

from __future__ import annotations

from typing import Any

from . import affiliation
from .model import Decision, HostContext, Json, Rejected, digest, fields, human_decision

PROFILE = "exploratory"
AREA_EVENT = "ExploratoryAreaBound"
INPUT_FIELDS = frozenset({"profile", "operating_area", "work_class"})
ENDED = frozenset({"completed", "terminated"})
# Entries that refuse exploratory work: the OA is fixed at creation, there is no plan
# graph, verification candidate or child, and completion is the human's acceptance.
CLOSED = frozenset({
    "record_affiliation", "revise_affiliation",
    "adopt_plan", "revise_plan", "promote_workflow",
    "complete", "assign_verification", "acknowledge_verification",
    "record_verification", "record_review", "waive_verification", "revise_work",
    "create_child",
})
# Entries that move execution to a session or reserve its handover: each checks OA
# ownership and uniqueness in its transaction, a reservation before it releases the holder.
MOVES = frozenset({
    "start_work", "reopen_work", "assume_control", "continue_here", "accept_transfer",
    "rollover", "prepare_rollover", "request_rollover",
})


def event(kind: str, **payload: Any) -> Json:
    return {"kind": kind, "payload": payload}


def requested(intent: str, data: object) -> bool:
    """Whether a create_draft input asks for exploratory work."""
    return intent == "create_draft" and isinstance(data, dict) and data.get("profile") == PROFILE


def area(intent: str, data: object, state: Json | None) -> str | None:
    """The OA whose exploratory work the kernel reads before this decision, if any."""
    if requested(intent, data):
        value = data.get("operating_area") if isinstance(data, dict) else None
        return value if isinstance(value, str) and value else None
    if intent in MOVES and state is not None and state.get(PROFILE):
        return str(state[PROFILE]["operating_area"])
    return None


def current_owner(state: Json) -> str:
    """The Agent the replayed journal makes responsible now: its holder, else its owner."""
    holder = state.get("holder")
    return str(holder["actor"] if holder else state["definition"]["owner"])


def peer(wi: str, state: Json) -> Json:
    """What the uniqueness rule reads of another exploratory WI on the same OA."""
    return {"id": wi, "status": state["status"], "owner": current_owner(state)}


def closed(state: Json, intent: str) -> None:
    if state.get("profile") == PROFILE and intent in CLOSED:
        raise Rejected(
            "domain_conflict",
            f"{intent} is not open for exploratory work; terminate_work stays available",
        )


def started(state: Json) -> bool:
    """Whether this exploratory WI was ever started: a reopen or takeover resumes it active."""
    return "start_source" in (state.get(PROFILE) or {})


def guard(state: Json, intent: str, data: object, context: HostContext) -> None:
    """Control moves on exploratory work stay with the OA's current owner and its sessions.

    reopen_work, assume_control, continue_here, accept_transfer and the handover
    reservations (rollover, prepare_rollover, request_rollover) check the OA owner and
    the one-in-progress rule in this transaction (the caller becomes, or stays, the
    owner), so a handover the OA no longer allows is refused while the holder keeps it. Execution never moves to another Agent: a rollover target and a transfer
    successor must be the work's current owner.
    """
    if state.get("profile") != PROFILE:
        return
    owner = current_owner(state)
    if intent == "rollover" and isinstance(data, dict) and isinstance(data.get("target"), dict):
        if data["target"].get("actor") != owner:
            raise Rejected(
                "authority_denied",
                f"Exploratory work moves only between sessions of its owner {owner}",
            )
    if intent == "accept_transfer" and context.actor != owner:
        raise Rejected(
            "authority_denied", f"Exploratory work moves only between sessions of its owner {owner}"
        )
    if intent in MOVES - {"start_work"}:
        operating_area = state[PROFILE]["operating_area"]
        _owner(context, operating_area, (state.get("affiliation") or {}).get("operating_area_work_class"))
        _unique(context, operating_area)


def completion(state: Json) -> None:
    """An exploratory WI completes only on acceptance criteria the human confirmed."""
    if not state["definition"]["acceptance"]:
        raise Rejected(
            "domain_conflict",
            "Exploratory work without acceptance criteria cannot complete: add them with "
            "amend_definition (the human confirms), or terminate it",
        )


def confirmation_code(wi: str, mapping: object) -> str:
    """The code the Agent shows the human with an evidence mapping; the human's answer to
    it is the acceptance of that mapping for this WI. Record order inside a criterion is
    not part of it."""
    if isinstance(mapping, dict) and all(isinstance(v, list) for v in mapping.values()):
        mapping = {ref: sorted({str(r) for r in records}) for ref, records in mapping.items()}
    return "accept-" + digest({"work_item_id": wi, "evidence": mapping})[:12]


def lines(wi: str, mapping: object) -> list[str]:
    """The evidence mapping as the pulse-confirm block shows it: the WI, then each criterion
    with its records (sorted)."""
    from .human_code import one_line

    shown = [f"WI: {one_line(wi)}"]
    if isinstance(mapping, dict):
        for ref in sorted(mapping, key=lambda r: (len(str(r)), str(r))):
            records = mapping[ref]
            cited = sorted({str(r) for r in records}) if isinstance(records, list) else [str(records)]
            shown.append(one_line(f"{ref}: {', '.join(cited)}"))
    return shown


def preview(wi: str, mapping: object) -> str:
    from . import human_code

    return human_code.preview(confirmation_code(wi, mapping), lines(wi, mapping))


def confirmation(wi: str, data: Json) -> str:
    """What the Agent shows the human for this completion, and what the human replies."""
    from . import human_code

    return human_code.ask(confirmation_code(wi, data.get("evidence")), lines(wi, data.get("evidence")),
                          "evidence mapping")


def acceptance_needed(wi: str, data: Json) -> Rejected:
    return Rejected(
        "source_invalid",
        "Completing exploratory work needs the human's acceptance of this evidence mapping. "
        + confirmation(wi, data),
    )


def shown(reply: str, answer: str, wi: str, data: Json) -> str:
    """The human approved, by its code, the pulse-confirm block of this completion that the
    reply they answered showed (human_code)."""
    from . import human_code

    return human_code.check(reply, answer, confirmation_code(wi, data.get("evidence")),
                            lines(wi, data.get("evidence")), "evidence mapping")


def evidence(data: Json, criteria: list[str], records: set[str]) -> Json:
    """`evidence {AC-n: [record_id]}`: every criterion cites records of this WI, every record
    a criterion. The kernel checks the mapping is complete. The human accepts it by
    answering the confirmation code the Agent showed (native Host) or by the platform
    confirmation of the whole command (external entry)."""
    mapping = data.get("evidence")
    if not isinstance(mapping, dict) or any(
        not isinstance(v, list) or any(not isinstance(r, str) for r in v) for v in mapping.values()
    ):
        raise Rejected(
            "invalid_input",
            "Exploratory completion maps every criterion to its evidence: evidence "
            "{\"AC-1\": [record_id], …} with record_ids of this WI's completed work records",
        )
    for ref in sorted(set(mapping) - set(criteria)):
        raise Rejected("domain_conflict", f"{ref} is not a criterion of this WI")
    for ref in criteria:
        if not mapping.get(ref):
            raise Rejected("domain_conflict", f"{ref} has no evidence; cite the records that meet it")
        for record in mapping[ref]:
            if record not in records:
                raise Rejected("domain_conflict", f"{record} is not a completed work record of this WI")
    cited = {record for value in mapping.values() for record in value}
    for record in sorted(records - cited):
        raise Rejected("domain_conflict", f"{record} is evidence of no criterion; cite it under the criterion it meets")
    return {ref: list(mapping[ref]) for ref in criteria}


def _owner(context: HostContext, operating_area: str, work_class: object) -> None:
    """The caller must be the current owner the platform policy registers for this OA."""
    policy = context.admission_policy
    if policy is None and not context.admission_policy_present:
        raise Rejected(
            "policy_unavailable",
            "Exploratory work needs the platform policy that registers operating-area owners",
        )
    broken = affiliation.malformed_choice(policy)
    if broken is not None or not isinstance(policy, dict):
        raise Rejected("policy_invalid", affiliation.malformed_reason(broken or "policy"))
    owners = policy.get("operating_area_owners", {})
    if not isinstance(owners, dict) or not all(
        isinstance(v, str) and v for v in owners.values()
    ):
        raise Rejected(
            "policy_invalid",
            "The platform policy field operating_area_owners is malformed: expected a mapping "
            "from operating area to owner agent; repair the production policy, then retry",
        )
    areas = policy.get("registered_operating_area_refs", [])
    if operating_area not in areas:
        raise Rejected(
            "invalid_input",
            f"{operating_area} is not a registered operating area; registered: "
            + (", ".join(areas) or "none"),
        )
    classes = policy.get("registered_operating_area_work_classes", [])
    if work_class not in classes:
        raise Rejected(
            "invalid_input",
            f"{work_class} is not a registered work class; registered: " + (", ".join(classes) or "none"),
        )
    owner = owners.get(operating_area)
    if owner is None:
        raise Rejected(
            "policy_unavailable",
            f"The platform policy registers no owner for {operating_area}",
        )
    if owner != context.actor:
        raise Rejected(
            "authority_denied",
            f"{operating_area} belongs to {owner}; only its current owner creates, starts "
            "or takes over exploratory work on it",
        )


def _unique(context: HostContext, operating_area: str) -> None:
    read = context.exploratory_area
    if not isinstance(read, dict) or read.get("operating_area") != operating_area:
        raise Rejected(
            "domain_conflict",
            "The kernel did not read this operating area's exploratory work in this transaction",
        )
    for other in read["work"]:
        if other["status"] not in ENDED and other["owner"] == context.actor:
            raise Rejected(
                "domain_conflict",
                f"{context.actor} already has exploratory work {other['id']} in progress on "
                f"{operating_area}; finish or terminate it first",
            )


def create(data: Json, context: HostContext, wi: str, at: str, required: set[str]) -> Decision:
    """create_draft {profile: exploratory, operating_area, work_class, ...}; acceptance may be empty."""
    from .domain import _summary, reduce
    from .workflow import nonempty, resource_paths

    fields(data, required | INPUT_FIELDS)
    for key in ("why", "what", "owner"):
        nonempty(data[key])
    _summary(data["summary"])
    if not isinstance(data["acceptance"], list) or any(
        not isinstance(v, str) or not v.strip() for v in data["acceptance"]
    ):
        raise Rejected(
            "invalid_input",
            "Acceptance criteria must be a list of nonempty strings; exploratory work may leave it empty",
        )
    resource_paths(data["resources"])
    nonempty(data["operating_area"])
    if context.source is None:
        raise Rejected("source_unavailable", "Creation requires original source bytes")
    operating_area = data["operating_area"]
    _owner(context, operating_area, data["work_class"])
    if data["owner"] != context.actor:
        raise Rejected("authority_denied", "Exploratory work is created by its owner for itself")
    _unique(context, operating_area)
    definition = {key: value for key, value in data.items() if key not in INPUT_FIELDS}
    events = [
        event(
            "WorkItemCreated", definition=definition, profile=PROFILE,
            source=context.source.sha256, created_at=at, main_only=True,
        ),
        event(AREA_EVENT, operating_area=operating_area),
        event("AffiliationRecorded", record={
            "schema_version": "work_item_admission/v1",
            "work_item_id": wi,
            "admission_ref_type": "operating_area",
            "admission_ref": operating_area,
            "operating_area_work_class": data["work_class"],
            "decided_by": context.actor,
            "reason": "Exploratory work is created on its operating area by the area's owner.",
            "decided_at": at,
        }, source={"kind": "exploratory_creation", "sha256": context.source.sha256}),
    ]
    created = reduce(None, events)
    assert created is not None
    admission = affiliation.observation(created, context)
    if admission is not None and admission["state"] != "admitted":
        raise Rejected(
            admission["reason"],
            (admission["detail"]["message"] + ". " if "detail" in admission else "")
            + "The WI's why and what must not name another affiliation",
        )
    return Decision(events, {"created": True, "profile": PROFILE, "operating_area": operating_area})


def start(state: Json, data: Json, context: HostContext, wi: str) -> Decision:
    """start_work {} on an exploratory draft: the owner, with the human's explicit confirmation."""
    if data:
        raise Rejected("invalid_input", "Exploratory work has no plan graph; start it with input {}")
    operating_area = state[PROFILE]["operating_area"]
    _owner(context, operating_area, (state.get("affiliation") or {}).get("operating_area_work_class"))
    _unique(context, operating_area)
    try:
        source = human_decision(context, "start_work", data, wi)
    except Rejected as exc:
        raise Rejected(
            "source_invalid",
            "Starting exploratory work needs the human's approval: pass the human's latest message "
            "approving this start as the top-level human_input_ref of start_work",
        ) from exc
    return Decision([event("WorkStarted", principal=context.principal(), source=source)])


def apply_event(result: Json, kind: str, payload: Json) -> bool:
    if kind != AREA_EVENT:
        return False
    if result.get("profile") != PROFILE:
        raise ValueError("Only exploratory work binds an operating area")
    result[PROFILE] = {"operating_area": payload["operating_area"]}
    return True
