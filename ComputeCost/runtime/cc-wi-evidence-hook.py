#!/usr/bin/env python3
"""CC PostToolUse/PostToolUseFailure hook: one `pulse_wi_evidence/v1` record per WI call.

Relay registers it for `declare_session_wi` and `pulse_work_item` in every CC
session it starts. CC gives the hook the session, the sub-agent (`agent_id`,
absent on the main thread) and the call's duration, which the MCP request
itself does not carry. A call is `ok` only when its result says so, in a
structured form: the declaration server's own ack for the declared WI, or the
outcome line Relay's CC bridge appends to every `pulse_work_item` result
(Relay/runtime/work-item-call-mark.mjs) with `call_status: ok`. A result
without that line is not ok; the brief text is never read. CC hands error
results to PostToolUseFailure, which is never ok. The record also carries the
call's `action` and, from that line, the `request_id` an execute sent to the
kernel and the WI the kernel resolved (`work_item_id`, else the argument), so
cost attribution joins each kernel write to the call that made it. The call's start is
the callback time less `duration_ms`, and `start_known` says whether CC gave a usable
`duration_ms` (0 included); without one `started_at` equals `ended_at` and `start_known`
is false, which attribution reads as "start unknown" (pulse_meter/views.sql
t_thread_writes). The hook prints nothing and always exits 0: a failed write never
touches the call.
"""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys

# The declaration server's acks (mcp_request_purpose.cc_transport).
DECLARED = ("cc_request_wi/v1", "cc_session_wi/v1")
# The last content block of a bridged pulse_work_item result: `pulse_call: {json}`.
CALL_MARK = "pulse_call: "
EVENTS = ("PostToolUse", "PostToolUseFailure")
TOOLS = {
    "mcp__pulse-request-purpose__declare_session_wi": "declare",
    "mcp__pulse__pulse_work_item": "work_item",
}


def _blocks(response):
    """The text blocks of an MCP result as CC passes it: a string, content blocks, or a result object."""
    if isinstance(response, str):
        return [response]
    blocks = response.get("content") if isinstance(response, dict) else response
    if not isinstance(blocks, list):
        return []
    return [b["text"] for b in blocks if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)]


def _call(blocks):
    """The bridge's outcome line (`pulse_call: {json}`, the last block), or None."""
    if not blocks or not blocks[-1].startswith(CALL_MARK):
        return None
    try:
        call = json.loads(blocks[-1][len(CALL_MARK):])
    except ValueError:
        return None
    return call if isinstance(call, dict) else None


def _succeeded(tool, arguments, response):
    if isinstance(response, dict) and (response.get("isError") is True or response.get("is_error") is True):
        return False
    blocks = _blocks(response)
    if not blocks:
        return False
    if tool == "declare":
        try:
            ack = json.loads("".join(blocks))
        except ValueError:
            return False
        return isinstance(ack, dict) and ack.get("schema") in DECLARED and ack.get("wi") == arguments.get("wi")
    call = _call(blocks)
    return call is not None and call.get("call_status") == "ok"


def _text(value):
    return value if isinstance(value, str) and value else None


def evidence(event, now):
    """The record for one hook input, or None when it is not a WI call."""
    from pulse_compute_cost import wi_evidence

    if not isinstance(event, dict) or event.get("hook_event_name") not in EVENTS:
        return None
    tool = TOOLS.get(event.get("tool_name"))
    if tool is None:
        return None
    arguments = event.get("tool_input")
    arguments = arguments if isinstance(arguments, dict) else {}
    if tool == "declare":
        action, wi, request_id = "declare", arguments.get("wi"), None
    else:
        call = _call(_blocks(event.get("tool_response"))) or {}
        action = _text(arguments.get("action")) or "unknown"
        wi = _text(call.get("work_item_id")) or arguments.get("work_item_id")
        request_id = _text(call.get("request_id"))
    duration = event.get("duration_ms")
    # A 0 ms call has started_at = ended_at too; only start_known tells it from a missing duration.
    start_known = type(duration) is int and duration >= 0
    started = now - timedelta(milliseconds=duration) if start_known else now
    agent = event.get("agent_id")
    return wi_evidence.record(
        runtime="cc", session_id=event.get("session_id"),
        agent_id=agent if isinstance(agent, str) else "",
        call_id=event.get("tool_use_id"), tool=tool, wi=wi,
        started_at=wi_evidence.utc_text(started), ended_at=wi_evidence.utc_text(now),
        ok=event["hook_event_name"] == "PostToolUse" and _succeeded(tool, arguments, event.get("tool_response")),
        action=action, request_id=request_id, start_known=start_known,
    )


def main(stdin=sys.stdin, root=None):
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from pulse_compute_cost import wi_evidence

        row = evidence(json.loads(stdin.read()), datetime.now(timezone.utc))
        if row is not None:
            wi_evidence.append(row, root)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
