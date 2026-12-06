"""Projects launched from an exploratory WorkItem's goal map (N03 slice 1).

`launch_project` runs on no WorkItem: its input is a standard draft's (summary, why,
what, acceptance, resources) plus `origin {work_item_id, stone, version}`. It creates a
standard draft whose origin is that stone of that exploratory WI. This is not a child:
the project has no parent, keeps its own control, and takes the exploratory WI's OA as
its affiliation. Only the session holding the started, active exploratory WI launches,
with the human's approval of this exact launch, from an active stone of the latest map.

Neither side writes the other's journal. The project's `ProjectLaunched` names its
origin, and the kernel reads every project launched from an exploratory WI (through
their claims) inside the transaction that reads the exploratory WI, and the exploratory
WI inside every transaction on a project. So the exploratory view overlays each
project's state and outcome as its own journal records it (read-time overlay), and a
concurrent launch, reopen, project ending or map write turns into a conflict that is
decided again on the new facts.

One stone has at most one project in progress. An ended project waits for its
write-back: a map version that lists it in `written_back`, where the Agent sets the
stone's status; the outcome itself is the project's own record. While a project waits,
its stone launches nothing and no other project of the stone reopens; reopening the
waiting project itself is allowed. A stone with a project in progress stays on the map
as active; a stone with a waiting project stays on the map.
"""

from __future__ import annotations

from typing import Any

from .model import HostContext, Json, Rejected, digest, fields, identity

INTENT = "launch_project"
EVENT = "ProjectLaunched"
ENDED = frozenset({"completed", "terminated"})
DRAFT_FIELDS = {"summary", "why", "what", "acceptance", "resources"}
ORIGIN_FIELDS = {"work_item_id", "stone", "version"}
WRITE_BACK = "written_back"


def event(kind: str, **payload: Any) -> Json:
    return {"kind": kind, "payload": payload}


def origin_id(data: Any) -> str:
    """The exploratory WI a launch_project input names."""
    origin = data.get("origin") if isinstance(data, dict) else None
    value = origin.get("work_item_id") if isinstance(origin, dict) else None
    if not isinstance(value, str):
        raise Rejected("invalid_input", "launch_project requires origin {work_item_id, stone, version}")
    return identity(value)


def confirmation_code(data: Any) -> str:
    """The code the Agent shows the human with a launch: the origin (exploratory WI, stone,
    map version) and the project's definition. The human's answer to it approves that launch."""
    origin = data.get("origin") if isinstance(data, dict) else None
    project = {key: data.get(key) for key in sorted(DRAFT_FIELDS)} if isinstance(data, dict) else None
    return "launch-" + digest({"origin": origin, "project": project})[:12]


def lines(data: Any) -> list[str]:
    """The launch as the pulse-confirm block shows it: origin, then the whole definition."""
    from .human_code import one_line

    if not isinstance(data, dict):
        return []
    found = data.get("origin")
    origin: dict[str, Any] = found if isinstance(found, dict) else {}
    value = data.get("acceptance")
    acceptance: list[Any] = value if isinstance(value, list) else [value]
    value = data.get("resources")
    resources: list[Any] = value if isinstance(value, list) else [value]
    return [one_line(line) for line in (
        f"exploratory WI: {origin.get('work_item_id')}",
        f"stone: {origin.get('stone')}",
        f"goal map version: {origin.get('version')}",
        f"summary: {data.get('summary')}",
        f"why: {data.get('why')}",
        f"what: {data.get('what')}",
        *[f"acceptance {n}: {text}" for n, text in enumerate(acceptance, 1)],
        f"resources: {', '.join(str(r) for r in resources)}",
    )]


def preview(data: Any) -> str:
    from . import human_code

    return human_code.preview(confirmation_code(data), lines(data))


def confirmation(data: Any) -> str:
    """What the Agent shows the human for this launch, and what the human replies."""
    from . import human_code

    return human_code.ask(confirmation_code(data), lines(data), "launch")


def approval_needed(data: Any) -> Rejected:
    return Rejected(
        "source_invalid",
        "Launching a project needs the human's approval of this origin and definition. " + confirmation(data),
    )


def shown(reply: str, answer: str, data: Json) -> str:
    """The human approved, by its code, the pulse-confirm block of this launch that the reply
    they answered showed (human_code)."""
    from . import human_code

    return human_code.check(reply, answer, confirmation_code(data), lines(data), "launch")


def approved(context: HostContext, data: Json) -> str:
    """The human's approval of this exact launch; the digest of its source. The native Host
    has checked the reply the human answered showed this launch's confirmation code; an
    external entry's platform confirmation covers the whole command."""
    source = context.source
    if (
        source is None
        or source.kind != "native_human"
        or source.approved_intent != INTENT
        or source.approved_input_digest != digest({"intent": INTENT, "work_item_id": None, "input": data})
    ):
        raise approval_needed(data)
    return source.sha256


def row(wi: str, state: Json, history: list[Json], progress: str) -> Json:
    """What the exploratory view shows of one launched project, read from its own journal."""
    outcome = None
    if state["status"] in ENDED:
        for entry in reversed(history):
            ending = next((e for e in entry["events"]
                           if e["kind"] in {"WorkCompleted", "WorkTerminated"}), None)
            if ending is None:
                continue
            outcome = {"kind": "completed" if ending["kind"] == "WorkCompleted" else "terminated",
                       "at": entry["at"], "request_id": entry["request_id"]}
            if ending["kind"] == "WorkTerminated":
                outcome |= {"termination": ending["payload"]["termination"],
                            "reason": ending["payload"]["reason"]}
            break
    return {
        "id": wi,
        "stone": state["origin"]["stone"],
        "version": state["origin"]["version"],
        "status": state["status"],
        "business_progress": progress,
        "summary": state.get("summary", state["definition"].get("summary")),
        "round": state["execution_round"],
        "outcome": outcome,
    }


def with_pending(explored: Json, rows: list[Json]) -> list[Json]:
    """Each row marked `pending` when it ended and no map version wrote back this ending."""
    written = {
        (item["project"], item["round"])
        for version in explored.get("goal_maps") or []
        for item in version.get(WRITE_BACK) or []
    }
    return [{**r, "pending": r["status"] in ENDED and (r["id"], r["round"]) not in written}
            for r in rows]


def settled(state: Json | None) -> Json | None:
    """A decision's new state with each project's write-back read again against the map
    versions it now holds (a write-back settles its projects in its own response)."""
    explored = None if state is None else state.get("exploratory")
    if state is None or not isinstance(explored, dict) or not explored.get("projects"):
        return state
    return {**state, "exploratory": {**explored, "projects": with_pending(explored, explored["projects"])}}


def visible(view: Json, can_read: Any) -> Json:
    """The exploratory view as its reader may see it. The kernel decides with every project's
    full row; a reader who cannot read a project sees its stone, state and write-back, not its
    summary or the reason it ended."""
    explored = view.get("exploratory")
    if not isinstance(explored, dict) or not explored.get("projects"):
        return view
    rows = []
    for r in explored["projects"]:
        if can_read(r["id"]):
            rows.append({**r, "readable": True})
            continue
        outcome = r["outcome"]
        rows.append({**{k: r[k] for k in ("id", "stone", "version", "status", "business_progress", "round",
                                          "pending")},
                     "summary": None, "readable": False,
                     "outcome": None if outcome is None else {"kind": outcome["kind"], "at": outcome["at"]}})
    return {**view, "exploratory": {**explored, "projects": rows}}


def projects(state: Json) -> list[Json]:
    return list((state.get("exploratory") or {}).get("projects") or [])


def _blocking(rows: list[Json], stone: str, other_than: str | None = None) -> None:
    for r in rows:
        if r["stone"] != stone or r["id"] == other_than:
            continue
        if r["status"] not in ENDED:
            raise Rejected("domain_conflict", f"Stone {stone}: project {r['id']} is in progress")
        if r["pending"]:
            raise Rejected("domain_conflict",
                           f"Project {r['id']} of stone {stone} waits for its write-back: write it "
                           "back on the goal map (write_goal_map written_back) first")


def _latest(explored: Json) -> tuple[int, Json | None]:
    maps = (explored.get("exploratory") or {}).get("goal_maps") or []
    return len(maps), (maps[-1]["map"] if maps else None)


def create(data: Json, context: HostContext, wi: str, at: str, explored: Json | None) -> tuple[list[Json], Json]:
    """The events creating the project, after its WorkItemCreated, and its definition."""
    from . import exploratory
    from .domain import _summary
    from .workflow import nonempty, resource_paths

    if not isinstance(data, dict):
        raise Rejected("invalid_input", "launch_project takes a standard draft's fields and origin")
    fields(data, DRAFT_FIELDS | {"origin"})
    origin = data["origin"]
    fields(origin, ORIGIN_FIELDS)
    for key in ("why", "what"):
        nonempty(data[key])
    _summary(data["summary"])
    if (not isinstance(data["acceptance"], list) or not data["acceptance"]
            or any(not isinstance(v, str) or not v.strip() for v in data["acceptance"])):
        raise Rejected("invalid_input", "Acceptance criteria are required")
    resource_paths(data["resources"])
    if explored is None:
        raise Rejected("domain_conflict", "The origin work item does not exist")
    if explored.get("profile") != exploratory.PROFILE:
        raise Rejected("domain_conflict", "Only exploratory work launches projects from its goal map")
    if explored["status"] != "active" or not exploratory.started(explored):
        raise Rejected("domain_conflict", "Projects are launched from started, active exploratory work")
    if explored["holder"] != context.principal() or explored["generation"] != context.generation:
        raise Rejected("authority_denied", "Only the session holding the exploratory WI launches its projects")
    if type(origin["version"]) is not int or origin["version"] < 0:
        raise Rejected("invalid_input", "origin.version is the goal-map version you read: a whole number")
    if not isinstance(origin["stone"], str):
        raise Rejected("invalid_input", "origin.stone is a stone id")
    source = approved(context, data)
    version, latest = _latest(explored)
    if origin["version"] != version or latest is None:
        raise Rejected("domain_conflict", f"The goal map is at version {version}, not {origin['version']}: "
                       "launch from the latest version")
    stone = next((s for s in latest["stones"] if s["id"] == origin["stone"]), None)
    if stone is None:
        raise Rejected("invalid_input", f"stone {origin['stone']} is not on version {version}")
    if stone["status"] != "active":
        raise Rejected("domain_conflict",
                       f"Projects are launched from an active stone; stone {stone['id']} is {stone['status']}")
    _blocking(projects(explored), stone["id"])
    record = explored.get("affiliation") or {}
    definition = {key: data[key] for key in DRAFT_FIELDS} | {"owner": exploratory.current_owner(explored)}
    events = [
        event(EVENT, work_item_id=origin["work_item_id"], stone=stone["id"], version=version, source=source,
              confirmation_code=confirmation_code(data)),
        event("AffiliationRecorded", record={
            "schema_version": "work_item_admission/v1",
            "work_item_id": wi,
            "admission_ref_type": "operating_area",
            "admission_ref": explored[exploratory.PROFILE]["operating_area"],
            "operating_area_work_class": record.get("operating_area_work_class"),
            "decided_by": "exploratory:" + origin["work_item_id"],
            "reason": "A project launched from exploratory work keeps its operating area.",
            "decided_at": at,
            "inherited_from": origin["work_item_id"],
        }, source={"kind": "launching_work_item", "work_item_id": origin["work_item_id"]}),
    ]
    return events, definition


def apply_event(result: Json, kind: str, payload: Json) -> bool:
    if kind != EVENT:
        return False
    result["origin"] = {"work_item_id": payload["work_item_id"], "stone": payload["stone"],
                        "version": payload["version"]}
    return True


def check_map(state: Json, clean: Json, written_back: Any) -> list[Json]:
    """A new map version keeps the stones launched projects need; the write-backs it records."""
    if not isinstance(written_back, list) or any(not isinstance(v, str) for v in written_back) or len(
            set(written_back)) != len(written_back):
        raise Rejected("invalid_input", "written_back is a list of distinct project WI IDs")
    rows = {r["id"]: r for r in projects(state)}
    stones = {s["id"]: s for s in clean["stones"]}
    records = []
    for wi in written_back:
        found = rows.get(wi)
        if found is None or not found["pending"]:
            raise Rejected("invalid_input", f"project {wi}: not waiting for a write-back from this map")
        if found["stone"] not in stones:
            raise Rejected("invalid_input", f"project {wi}: its stone {found['stone']} stays on the map")
        records.append({"project": wi, "round": found["round"]})
    for r in rows.values():
        stone = stones.get(r["stone"])
        if r["status"] not in ENDED and (stone is None or stone["status"] != "active"):
            raise Rejected("invalid_input", f"stone {r['stone']}: project {r['id']} is in progress, so the "
                           "stone stays on the map as active")
        if r["pending"] and r["id"] not in written_back and stone is None:
            raise Rejected("invalid_input", f"stone {r['stone']}: project {r['id']} waits for its write-back, "
                           "so the stone stays on the map")
    return records


def check_reopen(state: Json) -> None:
    """Reopening a launched project: the exploratory WI is open and the stone is free and active."""
    view = state.get("origin_view")
    if view is None:
        raise Rejected("domain_conflict", "The exploratory WI this project was launched from is unreadable")
    origin = state["origin"]
    if view["status"] in ENDED:
        raise Rejected("domain_conflict", f"The exploratory WI {origin['work_item_id']} has ended; "
                       "its projects are not reopened")
    stone = view["stone"]
    if stone is None:
        raise Rejected("domain_conflict", f"Stone {origin['stone']} is no longer on the goal map")
    if stone["status"] != "active":
        raise Rejected("domain_conflict", f"stone {origin['stone']} is {stone['status']}: write a map version "
                       "that puts it back to active, then reopen")
    _blocking(view["projects"], origin["stone"], other_than=view["self"])


def origin_view(wi: str, state: Json, explored: Json | None) -> Json | None:
    """What a launched project's control reads of its exploratory WI."""
    if explored is None:
        return None
    _, latest = _latest(explored)
    stone = next((s for s in (latest or {}).get("stones", []) if s["id"] == state["origin"]["stone"]), None)
    return {"self": wi, "status": explored["status"], "stone": stone, "projects": projects(explored)}
