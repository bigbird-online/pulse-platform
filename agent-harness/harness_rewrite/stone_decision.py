"""The human's decision on a goal-map stone: `/wi decide WI vN STONE CONCLUSION`.

Only the human records a decision, by sending the command in the Agent's Relay
conversation. Relay hands every /wi message to the core's channel action, which reads
the message from Host custody and executes `record_decision` with that message as the
source; the Host refuses the intent from any other caller. The kernel parses the
message again and requires the input to be exactly what it says, so the version, the
stone and the conclusion all come from the human's own words. The message names its WI,
so every run of it, redeliveries included, decides on that WI whatever the conversation
is bound to by then. The shared record keeps the decision, the source reference and the digest
of the original; the whole message stays with the owner-only custodian. The message need
not be the latest human input: /stop or a later
message does not withdraw a sent decision; on one stone, a decision from a message Relay
received earlier never replaces one from a message it received later.

A decision binds the content the human saw: the stone's fields and the next step that
points at it, in version N. It is recorded only while that content is the same in the
latest version. A decision does not change the map. It shows as decided while the
latest map still holds the bound content, and as historical once that changes; a
decided stone stays on the map.
"""

from __future__ import annotations

import json
import re
from typing import Any

from .model import Decision, HostContext, Json, Rejected, fields, human_decision

INTENT = "record_decision"
EVENT = "StoneDecided"
KEY = "decisions"
USAGE = "Expected /wi decide WI vN STONE CONCLUSION: the map version you saw, the stone and your decision"
ARGUMENTS = re.compile(r"v([0-9]{1,6})\s+([A-Za-z0-9_-]{1,32})\s+(\S[\s\S]*)")
CONCLUSION_LIMIT = 600
CURRENT, HISTORICAL = "已拍定", "历史"


def arguments(text: str) -> Json:
    """`vN STONE CONCLUSION` after `/wi decide WI`."""
    match = ARGUMENTS.fullmatch(text.strip())
    if not match:
        raise Rejected("invalid_input", USAGE)
    conclusion = match[3].strip()
    if len(conclusion) > CONCLUSION_LIMIT or any(
            not (ch.isprintable() or ch == "\n") for ch in conclusion):
        raise Rejected("invalid_input", f"A conclusion is printable text of at most {CONCLUSION_LIMIT} characters")
    return {"version": int(match[1]), "stone": match[2], "conclusion": conclusion}


def binding(value: Json, stone: str) -> Json | None:
    """What a decision on `stone` binds in one map version, or None when the stone is absent."""
    found = next((s for s in value["stones"] if s["id"] == stone), None)
    if found is None:
        return None
    step = next((s for s in value["next_steps"] if s["stone"] == stone), None)
    return {"stone": found, "next_step": step}


def _message(context: HostContext) -> tuple[str, int]:
    """The human message that is this command's source, and when Relay observed it."""
    try:
        content = json.loads(context.source.content if context.source else b"")
        message, observed = content["source"]["message"], content["observedAtMs"]
    except (ValueError, TypeError, KeyError) as exc:
        raise Rejected("source_invalid", "A decision comes only from the human's /wi decide message") from exc
    if not isinstance(message, str) or type(observed) is not int:
        raise Rejected("source_invalid", "A decision comes only from the human's /wi decide message")
    return message, observed


def decide(state: Json, data: Json, context: HostContext, operation: str, at: str, wi: str,
           owner: str, started: bool) -> Decision:
    from . import channel
    from .goal_map import versions

    if state["profile"] != "exploratory":
        raise Rejected("domain_conflict", "Only exploratory work takes decisions on its goal map")
    if state["status"] != "active" or not started:
        raise Rejected("domain_conflict", "Decisions are recorded on started, active exploratory work")
    fields(data, {"version", "stone", "conclusion"})
    source = human_decision(context, INTENT, data, wi)
    message, observed = _message(context)
    try:
        parsed = channel.parse(message)
    except Rejected as exc:
        raise Rejected("source_invalid", "A decision comes only from the human's /wi decide message") from exc
    if (parsed.get("command") != "decide" or parsed.get("wi") != wi
            or arguments(parsed["text"]) != data):
        raise Rejected(
            "source_invalid",
            "A decision comes only from the human's /wi decide message, exactly as it was written",
        )
    if context.actor != owner:
        raise Rejected("authority_denied", f"Decisions on this goal map are recorded in {owner}'s conversation")
    maps = versions(state)
    version = data["version"]
    if not 1 <= version <= len(maps):
        raise Rejected("domain_conflict", f"The goal map has no version {version}; it is at version {len(maps)}")
    seen = binding(maps[version - 1]["map"], data["stone"])
    if seen is None:
        raise Rejected("invalid_input", f"stone {data['stone']} is not on version {version}")
    if binding(maps[-1]["map"], data["stone"]) != seen:
        raise Rejected(
            "domain_conflict",
            f"Stone {data['stone']} or its next step changed after version {version} (now version "
            f"{len(maps)}): read version {len(maps)} and decide again",
        )
    for earlier in decisions(state):
        if earlier["source"] == source:
            raise Rejected("domain_conflict",
                           f"This message is already recorded as the decision on {earlier['stone']}")
        if earlier["stone"] == data["stone"] and earlier["observed_at_ms"] > observed:
            # Relay may hand over an older message late; the newer word on a stone stands.
            raise Rejected(
                "domain_conflict",
                f"A decision on {data['stone']} from a newer message is already recorded; this older "
                "message no longer decides it",
            )
    return Decision(
        [{"kind": EVENT, "payload": {
            "decision_id": operation, "stone": data["stone"], "version": version,
            "conclusion": data["conclusion"], "bound": seen,
            # The source reference and the digest of its original (`source`); never the text.
            "human_input_ref": context.source.reference if context.source else None,
            # When Relay observed the message: decisions on one stone follow the human's order.
            "observed_at_ms": observed,
            # The latest map version when the human decided; later versions may move the stone.
            "latest_version": len(maps),
            "decided_at": at, "source": source, "recorded_by": context.actor,
        }}],
        {"decision_id": operation, "stone": data["stone"], "version": version},
    )


def decisions(state: Json) -> list[Json]:
    return list((state.get("exploratory") or {}).get(KEY) or [])


def apply_event(result: Json, payload: Json) -> None:
    if result.get("profile") != "exploratory" or "exploratory" not in result:
        raise ValueError("Only exploratory work takes stone decisions")
    result["exploratory"].setdefault(KEY, []).append(dict(payload))


def status(decision: Json, value: Json | None) -> str:
    """Decided while `value` (a map version) still holds the bound content, else historical."""
    if value is not None and binding(value, decision["stone"]) == decision["bound"]:
        return CURRENT
    return HISTORICAL


def latest(exploratory: Json) -> dict[str, Any]:
    """Each decided stone's latest decision and its status against the latest map."""
    maps = exploratory.get("goal_maps") or []
    current = maps[-1]["map"] if maps else None
    shown: dict[str, Any] = {}
    for decision in exploratory.get(KEY) or []:
        shown[decision["stone"]] = (decision, status(decision, current))
    return shown
