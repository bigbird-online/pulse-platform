"""Original collaboration contracts, recipient decisions and bounded responsibility."""

from __future__ import annotations

from typing import Any

from .model import Decision, HostContext, Json, Rejected, fields, identity, deadline
from . import guide, workflow

INTENTS = frozenset(
    {
        "offer_collaboration",
        "respond_collaboration",
        "withdraw_collaboration",
        "reassign_collaboration",
    }
)
TASK_RIGHTS = [
    "claim_task",
    "record_task_result",
    "abandon_task",
    "checkpoint",
    "record_work",
]


def event(event_kind: str, **payload: Any) -> Json:
    return {"kind": event_kind, "payload": payload}


HOLDER_REQUIRED = "Current responsible owner/holder is required"
ESCALATION_HINT = (
    "; on an active WI a scheduler run of the owner Agent may only offer kind request, "
    "main_only true, to its own Agent alone ({actor}) with target_work_item_id this WI and "
    "resources within it. 进行中 WI 上，定时任务分身只能给本 Agent 主身发 request 合同："
    "main_only 写 true，接收方只写本 Agent，target_work_item_id 写本 WI，resources 不超出本 WI"
)


def holder(state: Json, context: HostContext) -> None:
    """The session that may write for this WI: on a draft, which nobody holds yet,
    any session of the owner Agent (a scheduler run included); on an active WI,
    only the holding session."""
    if state["status"] == "draft" and context.actor == state["definition"]["owner"]:
        return
    if state["status"] == "active" and context.principal() == state["holder"]:
        return
    if context.entry == UNATTENDED_ENTRY and context.actor == state["definition"]["owner"]:
        raise Rejected("authority_denied", HOLDER_REQUIRED + ESCALATION_HINT)
    raise Rejected("authority_denied", HOLDER_REQUIRED)


def escalation(state: Json, data: Json, context: HostContext, wi: str) -> bool:
    """A Relay scheduler run (host-attested `entry`, never an envelope field) of
    the Agent that owns and holds this active WI may hand what it cannot do to
    that Agent's main session: one main-only request whose only recipient is its
    own Agent, targeted at this WI. Only the session holding the WI answers it
    (`holds`) and settles it; resources are bounded by this WI as for every offer.
    A draft has no holder: there the owner's runs keep the owner's rights (`holder`)."""
    current = state.get("holder") or {}
    recipients = data.get("recipients")
    if not (
        context.entry == UNATTENDED_ENTRY
        and state["status"] == "active"
        and context.actor == state["definition"]["owner"]
        and current.get("actor") == context.actor
        and current != context.principal()
        and data.get("kind") == "request"
        and data.get("main_only") is True
        and isinstance(recipients, list)
        and len(recipients) == 1
    ):
        return False
    recipient = recipient_input(recipients[0])
    return bool(
        isinstance(recipient, dict)
        and recipient.get("principal") == {"actor": context.actor}
        and recipient.get("target_work_item_id") == wi
    )


def holds(state: Json, principal: Json) -> bool:
    """`principal` is the session holding this active WI: the one session that
    answers and settles an escalation, whoever held it when it was offered."""
    return state["status"] == "active" and state.get("holder") == principal


def answerable(state: Json, item: Json, principal: Json) -> bool:
    """`principal` may answer the contract as far as sessions go: not from its
    requesting side, and an escalation only from the holding session. Once the
    offering WI is no longer draft or active nobody holds it, so any session of
    the recipient off the requesting side may close an escalation."""
    return not requesting(state, item, principal) and (
        not item.get("escalation") or holds(state, principal)
        or state["status"] not in OPEN
    )


# Offering-WI states in which every recipient decision is open.
OPEN = frozenset({"draft", "active"})
# On any other offering-WI state (transferring, stopped, completed, terminated,
# ...) a recipient may only close what it owes: reject a pending contract,
# return or complete an accepted one.
CLOSING = {"pending": ["reject"], "accepted": ["complete", "return"]}
CLOSING_DECISIONS = frozenset(d for actions in CLOSING.values() for d in actions)


def closing_answer(state: Json, intent: str, data: Any) -> bool:
    """A recipient closing what it owes on an offering WI no longer open: allowed
    even on a closed child whose parent is not active, which accepts no execution."""
    return (
        intent == "respond_collaboration"
        and state["status"] not in OPEN
        and isinstance(data, dict)
        # Checked as a string first: any other value keeps the paused-child
        # guard's structured refusal.
        and isinstance(data.get("decision"), str)
        and data["decision"] in CLOSING_DECISIONS
    )


def closing_only(state: Json) -> str:
    return (
        f"Original WI is {state['status']}: only reject, return or complete closes "
        "this contract now"
    )


def requesting(state: Json, item: Json, principal: Json) -> bool:
    """The session that offered the contract, or the same Agent's session that
    now holds the WI it was offered from, stands on the requesting side and never
    answers that contract, even when the recipient is its own Agent. A scheduler
    run's escalation is the exception: it is offered to the holder's session."""
    offered = item["offered_by"]
    return bool(
        offered == principal
        or not item.get("escalation")
        and offered["actor"] == principal["actor"]
        and state.get("holder") == principal
    )


def answers(item: Json, recipient: Json, context: HostContext) -> bool:
    """An exact-session recipient answers only from that session; an Agent
    recipient answers from any of its sessions on any surface (AH-088)."""
    principal = recipient["principal"]
    if principal["actor"] != context.actor:
        return False
    if item.get("historical") is not None:
        return bool(principal["surface"] == context.surface)
    return "session" not in principal or principal == context.principal()


MAIN_ONLY_REQUIRED = (
    "Declare main_only. true: the recipient's main session handles it; choose it when the work "
    "uses the recipient's ongoing work (unmerged changes, authorizations it holds, a WI it is "
    "advancing) or needs write access. For an Agent recipient, target_work_item_id names the WI "
    "it handles the contract on; omitted, the one active WI that Agent holds is used. "
    "false: an unattended fork handles it; choose it only when read-only work on what main "
    "already has completes the contract. "
    "请写 main_only：要用到对方正在进行的工作（未合并改动、手上的授权、在推进的 WI）或需要写权限，"
    "写 true 交主身；接收方只写 Agent 时，target_work_item_id 写对方处理它的 WI，不写则取对方"
    "唯一持有的进行中 WI。只读、只依赖 main 上已有内容就能办完，才写 false 交分身"
)
# Candidates named in a refusal, enough to choose from without a flood.
SHOWN = 10


def untargeted(actor: str, held: list[Json]) -> str:
    """The refusal for a main-only Agent recipient without a target WI when its
    Agent holds no active WI, or more than one."""
    if not held:
        return (
            f"A main_only contract to {actor} needs the WI it is handled on, and {actor} "
            "holds no active WI. Name that WI in target_work_item_id, or address one exact "
            f"session of {actor} (actor, session, surface). "
            f"主身合同发给 {actor}，需要对方处理它的 WI，而对方现在没有持有中的进行中 WI。"
            "请在该接收方写 target_work_item_id，或指定对方的具体会话（actor、session、surface）"
        )
    listed = "; ".join(
        f"{item['work_item_id']} ({str(item['title'])[:60]})" for item in held[:SHOWN]
    ) + ("; ..." if len(held) > SHOWN else "")
    return (
        f"A main_only contract to {actor} needs the WI it is handled on, and {actor} holds "
        f"{len(held)} active WIs. Name one in target_work_item_id: {listed}. "
        f"主身合同发给 {actor}，对方持有 {len(held)} 个进行中 WI，请在该接收方写 "
        f"target_work_item_id 选其一：{listed}"
    )


def untargeted_agents(intent: str, data: Any) -> frozenset[str]:
    """Agent recipients of a main-only offer or reassignment that name no target
    WI; the kernel reads which active WIs each holds before deciding."""
    if intent not in {"offer_collaboration", "reassign_collaboration"} or not isinstance(data, dict):
        return frozenset()
    if data.get("kind") == "responsibility" or data.get("main_only") is False:
        return frozenset()
    if intent == "offer_collaboration" and data.get("main_only") is not True:
        return frozenset()
    recipients = data.get("recipients")
    if not isinstance(recipients, list) or len(recipients) > 32:
        return frozenset()
    found = set()
    for recipient in map(recipient_input, recipients):
        principal = recipient.get("principal") if isinstance(recipient, dict) else None
        if (
            isinstance(principal, dict)
            and set(principal) == {"actor"}
            and isinstance(principal["actor"], str)
            and "target_work_item_id" not in recipient
        ):
            found.add(principal["actor"])
    return frozenset(found)


def held_by(state: Json | None) -> str | None:
    """The Agent holding an active WI that is not a child; a child is held by
    its parent's session, so the parent is the address."""
    if state is None or state["status"] != "active" or state.get("parent"):
        return None
    holder = state.get("holder")
    return holder["actor"] if isinstance(holder, dict) else None


def resolve_target(actor: str, context: HostContext) -> str:
    held = (context.recipient_work or {}).get(actor) or []
    if len(held) != 1:
        raise Rejected("invalid_input", untargeted(actor, held))
    return str(held[0]["work_item_id"])


MAIN_ONLY_ACTION = "主身合同：在与人类的会话中处理"
# Relay scheduler runs: unattended sessions that never answer a main-only contract.
UNATTENDED_ENTRY = "scheduler"


def same_lineage(state: Json, item: Json) -> bool:
    """A contract stays answerable while its offering Agent still bears the WI.

    Each generation since the offer must come from that Agent's own succession
    (Host rollover or continue_here); a takeover, reopening, responsibility
    transfer or a pass through another Agent ends the offer's authority for good."""
    if item["generation"] == state["generation"]:
        return True
    actor = item["offered_by"]["actor"]
    if (state.get("holder") or {}).get("actor") != actor:
        return False
    successions = state.get("successions", {})
    return all(
        successions.get(str(g)) == actor
        for g in range(item["generation"] + 1, state["generation"] + 1)
    )


CHILD_TRANSFER_REFUSED = (
    "A child work item's execution follows its parent and cannot be transferred "
    "on its own; transfer the parent instead"
)


def child_transfer(state: Json, kind: str) -> bool:
    """Full responsibility on a child: its execution authority is its parent's
    (`children.follow`), so moving the child alone would leave an owner nobody
    follows. Such a contract is never offered nor accepted; one offered before
    this rule is only withdrawn by its requester."""
    return kind == "responsibility" and state.get("parent") is not None


def settler(state: Json, item: Json) -> str | None:
    """Who settles a contract: its requester; for an old child transfer, the
    child's current holder (its parent's), the one withdraw_collaboration admits,
    since the requester may no longer hold the WI."""
    if child_transfer(state, item["kind"]):
        return (state.get("holder") or {}).get("actor")
    return str(item["offered_by"]["actor"])


def refuse_child_transfer(state: Json, kind: str) -> None:
    if child_transfer(state, kind):
        raise Rejected("domain_conflict", CHILD_TRANSFER_REFUSED)


def main_only(item: Json) -> bool:
    """Contracts offered before the field existed may be handled unattended."""
    return bool(item.get("main_only", False))


def target_of(item: Json, actor: str) -> Json:
    """The target WI an Agent recipient was given, as an optional field."""
    for recipient in item["recipients"]:
        if recipient["principal"]["actor"] == actor and "target_work_item_id" in recipient:
            return {"target_work_item_id": recipient["target_work_item_id"]}
    return {}


def awaiting(state: Json, actor: str, viewer: Json | None = None) -> list[Json]:
    """Open contracts that the Agent still has to accept, reject or settle,
    main-only contracts first.

    With a `viewer` session, contracts it cannot answer are left out: those on
    whose requesting side it stands, and escalations unless it holds the WI.
    Without one (the Agent's inbox) an escalation is listed and routed to the
    holder through its target WI.

    On an offering WI that is no longer draft or active each entry adds
    `origin_status` and the closing `actions` still open to the recipient."""
    closed = state["status"] not in OPEN
    owed = [
        {
            "contract_id": key,
            "kind": item["kind"],
            "status": item["responses"][actor]["status"],
            "required": item["required"],
            "main_only": main_only(item),
            **({"deadline": item["deadline"]} if "deadline" in item else {}),
            **target_of(item, actor),
            **({"escalation": True} if item.get("escalation") else {}),
            **({"origin_status": state["status"],
                "actions": list(CLOSING[item["responses"][actor]["status"]])} if closed else {}),
        }
        for key, item in state.get("collaborations", {}).items()
        if not item["withdrawn"]
        and actor in item["responses"]
        and not child_transfer(state, item["kind"])
        and (viewer is None or answerable(state, item, viewer))
        and (
            item["responses"][actor]["status"] == "pending"
            or item["responses"][actor]["status"] == "accepted"
            and item["kind"] != "responsibility"
        )
    ]
    owed.sort(key=lambda entry: not entry["main_only"])
    return owed


# Answers that hand the contract back to its requesting Agent, most urgent first.
ANSWERED = ("returned", "rejected", "completed")
# Requester options per answer. resend and reassign are reassign_collaboration
# (same or new recipients); withdraw, adopt and adopt_partial are
# withdraw_collaboration whose reason names what was adopted.
SETTLEMENT = {
    "returned": ["resend", "reassign", "withdraw", "adopt_partial"],
    "rejected": ["reassign", "withdraw"],
    "completed": ["adopt"],
}
# An escalation's holder answered it itself: it cannot be sent back to itself.
ESCALATION_SETTLEMENT_EXCLUDED = frozenset({"resend"})
SETTLE_ACTION = (
    "Settle the answered contract as its requester: resend or reassign with "
    "reassign_collaboration (same or new recipients); withdraw, adopt or adopt_partial "
    "with withdraw_collaboration {contract_id, reason} whose reason names what was adopted "
    "(there is no settlement or decision field). "
    "Only the WorkItem's current holder writes either. An escalation (escalation: true) "
    "has no resend: the holder answered it itself, so reassign names another Agent."
)


def awaiting_settlement(state: Json, actor: str) -> list[Json]:
    """Contracts the Agent offered that came back answered and that it has not
    yet settled. Settled means withdrawn: the requester's withdraw_collaboration
    or reassign_collaboration is the one structured fact naming the contract."""
    if state["status"] not in {"draft", "active"}:
        return []
    owed = []
    for key, item in state.get("collaborations", {}).items():
        if item["withdrawn"] or settler(state, item) != actor:
            continue
        answered = {
            name: response["status"]
            for name, response in item["responses"].items()
            if response["status"] in ANSWERED
        }
        if child_transfer(state, item["kind"]):
            if any(r["status"] == "accepted" for r in item["responses"].values()):
                # Accepted under the old rule: settled then, and withdraw refuses it.
                continue
            # Not accepted: no answer moves it on, only a withdrawal settles it.
            status, options = "unanswerable", ["withdraw"]
        elif not answered:
            continue
        else:
            status = next(s for s in ANSWERED if s in answered.values())
            options = [
                option for option in SETTLEMENT[status]
                if not (item.get("escalation") and option in ESCALATION_SETTLEMENT_EXCLUDED)
            ]
        owed.append(
            {
                "contract_id": key,
                "kind": item["kind"],
                "status": status,
                "answered_by": sorted(answered),
                "options": options,
                **({"escalation": True} if item.get("escalation") else {}),
            }
        )
    return owed


def contract(state: Json, key: str) -> Json:
    identity(key)
    item = state.get("collaborations", {}).get(key)
    if item is None:
        raise Rejected(
            "domain_conflict",
            "Unknown original collaboration contract on this WI: answer on the offering WI "
            "(list shows it under awaiting_response) with the full contract_id",
        )
    return dict(item)


def recipient_input(recipient: Any) -> Any:
    """Accept the shape observations show, {actor, resources}, for an Agent recipient."""
    if isinstance(recipient, dict) and "actor" in recipient and "principal" not in recipient:
        return {"principal": {"actor": recipient["actor"]},
                **{k: v for k, v in recipient.items() if k != "actor"}}
    return recipient


def target(recipient: Json, principal: Json, data: Json, wi: str, escalated: bool = False) -> None:
    """The recipient's own WI on which it handles a main-only contract. Whether
    that WI exists and who holds it is read at delivery, since holders change."""
    value = recipient["target_work_item_id"]
    if not isinstance(value, str) or not value.startswith("wi_"):
        raise Rejected("invalid_input", "target_work_item_id names one WI ID")
    identity(value)
    if data["main_only"] is not True:
        raise Rejected("invalid_input", "A target WI is only for a main_only contract")
    if data["kind"] == "responsibility":
        raise Rejected("invalid_input", "Full responsibility moves this WI; it has no target")
    if len(principal) != 1:
        raise Rejected(
            "invalid_input", "An exact-session recipient answers from that session; omit the target WI"
        )
    if value == wi and not escalated:
        raise Rejected("invalid_input", "The target WI is the recipient's own work, not this WI")


def offer(state: Json, data: Json, context: HostContext, operation: str, wi: str) -> Decision:
    if isinstance(data, dict) and type(data.get("main_only")) is not bool:
        raise Rejected("invalid_input", MAIN_ONLY_REQUIRED)
    fields(data, *guide.shape("offer_collaboration"))
    if "deadline" in data:
        deadline(data["deadline"])
    escalated = escalation(state, data, context, wi)
    if not escalated:
        holder(state, context)
    workflow.nonempty(data["purpose"])
    if (
        data["kind"] not in {"request", "delegate", "responsibility"}
        or type(data["required"]) is not bool
    ):
        raise Rejected("invalid_input", "Unknown collaboration responsibility")
    # Shared by offer and reassign: a reassigned contract keeps its kind.
    refuse_child_transfer(state, data["kind"])
    recipients = data["recipients"]
    if not isinstance(recipients, list) or not 1 <= len(recipients) <= 32:
        raise Rejected("invalid_input", "Expected bounded recipients")
    recipients = [recipient_input(recipient) for recipient in recipients]
    if data["kind"] == "responsibility" and len(recipients) != 1:
        raise Rejected(
            "invalid_input", "Complete responsibility has exactly one successor"
        )
    if (
        data["kind"] == "responsibility"
        and context.actor != state["definition"]["owner"]
    ):
        raise Rejected(
            "authority_denied",
            "Only the responsible owner may transfer full responsibility",
        )
    actors = set()
    for index, recipient in enumerate(recipients):
        fields(recipient, {"principal", "resources"}, {"target_work_item_id"})
        principal = recipient["principal"]
        fields(principal, {"actor"}, {"session", "surface"})
        if len(principal) == 2:
            raise Rejected(
                "invalid_input", "A recipient is an Agent or one exact session"
            )
        for value in principal.values():
            identity(value)
        if principal["actor"] in actors or principal == context.principal():
            raise Rejected(
                "invalid_input", "Recipients must be distinct counterparties"
            )
        actors.add(principal["actor"])
        # Another session of the offering Agent may take a request or a
        # delegation; full responsibility within one Agent moves by rollover.
        if data["kind"] == "responsibility" and principal["actor"] == context.actor:
            raise Rejected(
                "invalid_input", "Responsibility within one Agent moves by rollover"
            )
        # Responsibility moves the execution holder; like rollover it stays on
        # this surface with one exact successor. Requests and delegations reach
        # any surface writing the same ledger (AH-088).
        if data["kind"] == "responsibility" and "session" not in principal:
            raise Rejected(
                "invalid_input", "Full responsibility names one exact successor session"
            )
        if data["kind"] == "responsibility" and principal["surface"] != context.surface:
            raise Rejected(
                "domain_conflict", "Cross-surface transfer requires migration"
            )
        resources = workflow.resource_paths(recipient["resources"])
        if any(not workflow.within(r, state["resources"]) for r in resources):
            raise Rejected(
                "authority_denied",
                f"Contract exceeds current resource scope: recipient resources {resources} "
                f"must lie within this WI's resources {state['resources']}",
            )
        if data["kind"] == "responsibility" and resources != state["resources"]:
            raise Rejected(
                "invalid_input", "Full responsibility must include the whole scope"
            )
        if "target_work_item_id" in recipient:
            target(recipient, principal, data, wi, escalated)
        elif data["main_only"] is True and data["kind"] != "responsibility" and len(principal) == 1:
            # Delivery reaches a main session only through the WI it holds; the
            # one active WI the recipient holds is recorded as its target.
            recipients[index] = {**recipient,
                                 "target_work_item_id": resolve_target(principal["actor"], context)}
    if context.source is None:
        raise Rejected(
            "source_unavailable", "Collaboration requires its original source"
        )
    return Decision(
        [
            event(
                "CollaborationOffered",
                contract_id=operation,
                kind=data["kind"],
                recipients=recipients,
                purpose=data["purpose"],
                required=data["required"],
                main_only=data["main_only"],
                **({"deadline": data["deadline"]} if "deadline" in data else {}),
                **({"escalation": True} if escalated else {}),
                offered_by=context.principal(),
                generation=state["generation"],
                source=context.source.sha256,
            )
        ],
        {"contract_id": operation},
    )


def decide(
    state: Json, intent: str, data: Json, context: HostContext, operation: str, wi: str
) -> Decision:
    if intent == "offer_collaboration":
        return offer(state, data, context, operation, wi)
    if intent == "reassign_collaboration":
        # The successor keeps the original main_only unless the requester restates it.
        fields(data, *guide.shape("reassign_collaboration"))
        old = contract(state, data["contract_id"])
        withdrawn = decide(
            state,
            "withdraw_collaboration",
            {"contract_id": data["contract_id"], "reason": data["reason"]},
            context,
            operation,
            wi,
        )
        new = offer(
            state,
            {
                **{
                    k: (data["recipients"] if k == "recipients" else old[k])
                    for k in ("kind", "recipients", "purpose", "required", "deadline")
                    if k in old
                },
                "main_only": data.get("main_only", main_only(old)),
            },
            context,
            operation,
            wi,
        )
        return Decision(
            withdrawn.events + new.events,
            {"contract_id": operation, "previous_contract_id": data["contract_id"]},
        )
    if intent == "withdraw_collaboration":
        fields(data, *guide.shape("withdraw_collaboration"))
        holder(state, context)
        workflow.nonempty(data["reason"])
        item = contract(state, data["contract_id"])
        if item["withdrawn"]:
            return Decision([], {"contract_id": data["contract_id"], "withdrawn": True})
        if item["kind"] == "responsibility" and any(
            r["status"] == "accepted" for r in item["responses"].values()
        ):
            raise Rejected(
                "domain_conflict",
                "Accepted responsibility needs a new successor contract",
            )
        events = [
            event(
                "CollaborationWithdrawn",
                contract_id=data["contract_id"],
                reason=data["reason"],
                actor=context.actor,
            )
        ]
        for response in item["responses"].values():
            grant = response.get("grant_id")
            if grant and state["grants"][grant]["active"]:
                events.append(
                    event("ScopeRevoked", grant_id=grant, reason=data["reason"])
                )
        return Decision(events)
    fields(data, *guide.shape("respond_collaboration"))
    workflow.nonempty(data["reason"])
    item = contract(state, data["contract_id"])
    if item["withdrawn"]:
        raise Rejected("domain_conflict", "Original collaboration is no longer open")
    closed = state["status"] not in OPEN
    if closed and data["decision"] == "accept":
        raise Rejected("domain_conflict", closing_only(state))
    recipient = next((r for r in item["recipients"] if answers(item, r, context)), None)
    if recipient is None:
        raise Rejected(
            "authority_denied", "Only the exact recipient may answer this contract"
        )
    if requesting(state, item, context.principal()):
        raise Rejected(
            "authority_denied", "The requesting session cannot answer its own contract"
        )
    if not answerable(state, item, context.principal()):
        raise Rejected(
            "authority_denied",
            "An escalation from a scheduler run is answered only by the session holding "
            "this WI. 定时任务分身的升级合同只由当前持有本 WI 的会话答复",
        )
    if main_only(item) and context.entry == UNATTENDED_ENTRY:
        raise Rejected(
            "authority_denied",
            "A main_only contract is answered only from the main session with the "
            "human, never from an unattended scheduler run. " + MAIN_ONLY_ACTION,
        )
    previous = item["responses"][context.actor]
    decision = data["decision"]
    if context.source is None:
        raise Rejected(
            "source_unavailable", "Recipient decision requires its original source"
        )
    if decision == "return" and previous["status"] == "returned":
        return Decision(
            [],
            {
                "contract_id": data["contract_id"],
                "decision": decision,
                "grant_id": None,
            },
        )
    if decision == "accept":
        refuse_child_transfer(state, item["kind"])
    if decision == "accept" and not same_lineage(state, item):
        raise Rejected(
            "authority_changed",
            "Original collaboration belongs to an earlier authority generation",
        )
    if decision not in {"accept", "reject", "return", "complete"}:
        raise Rejected("invalid_input", "Unknown recipient decision")
    if previous["status"] != "pending" and decision in {"accept", "reject"}:
        raise Rejected(
            "domain_conflict", "Recipient already answered the original offer"
        )
    if decision in {"return", "complete"} and previous["status"] != "accepted":
        raise Rejected(
            "domain_conflict",
            "Only an accepted responsibility may be returned/completed: answer accept first, "
            "then return or complete",
        )
    if item["kind"] == "responsibility" and decision in {"return", "complete"}:
        raise Rejected(
            "domain_conflict",
            "Full responsibility is transferred through a new contract",
        )
    evidence = data.get("evidence", [])
    if decision == "complete":
        from .review import validated_evidence

        validated_evidence(evidence, context)
    elif evidence:
        raise Rejected(
            "invalid_input", "Evidence belongs to the actual completion decision"
        )
    events = []
    grant_id = None
    if decision == "accept" and item["kind"] == "delegate":
        if state["status"] != "active" or state["active_candidate"] is not None:
            raise Rejected("domain_conflict", "Delegation requires active execution")
        if any(
            g["active"]
            and any(
                workflow.overlaps(r, s)
                for r in recipient["resources"]
                for s in g["resources"]
            )
            for g in state["grants"].values()
        ) or any(
            a["status"] == "running"
            and any(
                workflow.overlaps(r, s)
                for r in recipient["resources"]
                for s in a["resources"]
            )
            for a in state["attempts"].values()
        ):
            raise Rejected(
                "domain_conflict",
                "Resource is already held by a live task or delegation",
            )
        grant_id = operation + ".scope"
        events.append(
            event(
                "ScopeGranted",
                grant_id=grant_id,
                principal=context.principal(),
                resources=recipient["resources"],
                intents=TASK_RIGHTS,
                generation=state["generation"],
            )
        )
    if decision == "accept" and item["kind"] == "responsibility":
        if item["offered_by"]["actor"] != state["definition"]["owner"]:
            raise Rejected(
                "authority_changed", "Offer no longer belongs to the responsible owner"
            )
        events.append(
            event(
                "ResponsibilityTransferred",
                contract_id=data["contract_id"],
                principal=context.principal(),
                generation=state["generation"] + 1,
            )
        )
    if decision in {"return", "complete"} and previous.get("grant_id") and not (
        # A stopped or ended WI already deactivated every grant.
        closed and not state["grants"][previous["grant_id"]]["active"]
    ):
        events.append(
            event("ScopeRevoked", grant_id=previous["grant_id"], reason=data["reason"])
        )
    events.append(
        event(
            "CollaborationResponded",
            contract_id=data["contract_id"],
            actor=context.actor,
            decision=decision,
            reason=data["reason"],
            evidence=evidence,
            source=context.source.sha256,
            grant_id=grant_id or previous.get("grant_id"),
            principal=context.principal(),
        )
    )
    return Decision(
        events,
        {
            "contract_id": data["contract_id"],
            "decision": decision,
            "grant_id": grant_id,
        },
    )


def pending(state: Json) -> bool:
    return any(
        item["required"]
        and not item["withdrawn"]
        and any(
            r["status"] != "completed"
            and not (item["kind"] == "responsibility" and r["status"] == "accepted")
            for r in item["responses"].values()
        )
        for item in state.get("collaborations", {}).values()
    )


def apply_event(state: Json, kind: str, data: Json) -> bool:
    if kind == "CollaborationOffered":
        state.setdefault("collaborations", {})[data["contract_id"]] = {
            **data,
            "withdrawn": False,
            "responses": {
                r["principal"]["actor"]: {"status": "pending", "history": []}
                for r in data["recipients"]
            },
        }
    elif kind == "CollaborationWithdrawn":
        state["collaborations"][data["contract_id"]]["withdrawn"] = True
    elif kind == "CollaborationResponded":
        response = state["collaborations"][data["contract_id"]]["responses"][
            data["actor"]
        ]
        if data["decision"] == "accept" and "principal" in data:
            # The first accepting session bears the contract.
            response["principal"] = data["principal"]
        response.update(
            status={
                "accept": "accepted",
                "reject": "rejected",
                "return": "returned",
                "complete": "completed",
            }[data["decision"]],
            grant_id=data["grant_id"],
        )
        response["history"].append(
            {k: v for k, v in data.items() if k != "principal"}
        )
    elif kind == "ResponsibilityTransferred":
        workflow.invalidate_attempts(state)
        state["definition"] = {
            **state["definition"],
            "owner": data["principal"]["actor"],
        }
        state["generation"] = data["generation"]
        if state["status"] == "active":
            state["holder"] = data["principal"]
        for grant in state["grants"].values():
            grant["active"] = False
    else:
        return False
    return True


def public_contracts(state: Json) -> list[Json]:
    return [
        {
            "contract_id": key,
            "kind": item["kind"],
            "purpose": item["purpose"],
            "required": item["required"],
            "main_only": main_only(item),
            **({"deadline": item["deadline"]} if "deadline" in item else {}),
            "withdrawn": item["withdrawn"],
            "offered_by": item["offered_by"]["actor"],
            "recipients": [
                {"actor": r["principal"]["actor"], "resources": r["resources"],
                 **({"target_work_item_id": r["target_work_item_id"]}
                    if "target_work_item_id" in r else {})}
                for r in item["recipients"]
            ],
            "responses": {
                actor: {k: v for k, v in response.items() if k != "principal"}
                for actor, response in item["responses"].items()
            },
        }
        for key, item in state.get("collaborations", {}).items()
    ]
