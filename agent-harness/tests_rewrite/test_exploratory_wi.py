"""Exploratory WI slice 1: a draft on one operating area, and its human-confirmed start.

Spec: agent-harness/project-specs/harness-exploratory-wi-design.md. Each test name is
the anchor a section of that spec cites.
"""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys

import pytest

from harness_rewrite import Command, Kernel, Query, SourceInput, domain, exploratory
from harness_rewrite.model import Rejected, digest
from harness_rewrite.native_host import NativeHost
from tests_rewrite.released_kernels import released_kernel
from tests_rewrite.test_agent_switch import ask, frontier, run, session
from tests_rewrite.test_default_affiliation import DEFAULT_POLICY, publish_policy, state
from tests_rewrite.test_kernel import CREATOR, INPUT, Host
from tests_rewrite.test_native_host import native as native  # noqa: F401  (fixture)
from tests_rewrite.test_external_entry import external as external  # noqa: F401  (fixture)
from tests_rewrite.test_production_ledger import Rig, git
from tests_rewrite.test_relay_channel import switch_request
from tests_rewrite.test_relay_session import rig as relay_rig  # noqa: F401  (fixture)
from tests_rewrite.test_workflow import DEFINITION

POLICY = {
    **DEFAULT_POLICY,
    "registered_operating_area_refs": ["OA-PULSE", "OA-OTHER", "OA-EMI", "OA-UNOWNED"],
    "registered_operating_area_work_classes": ["improvement"],
    "operating_area_owners": {"OA-PULSE": "producer", "OA-OTHER": "producer", "OA-EMI": "emi"},
}
EXPLORE = {**DEFINITION, "acceptance": [], "profile": "exploratory",
           "operating_area": "OA-PULSE", "work_class": "improvement"}
BASELINE = Path(__file__).with_name("exploratory_baseline.json")


def ledger(tmp_path, policy=POLICY):
    rig = Rig(tmp_path)
    publish_policy(rig, policy)
    return rig


def create(rig, data=None, request="explore", actor="producer"):
    rig.context = replace(rig.context, actor=actor, source=SourceInput(
        "native-request", "native_agent", b"Bounded native request"))
    data = data or EXPLORE
    if actor != "producer" and data.get("owner") == "producer":
        data = {**data, "owner": actor}
    return rig.kernel.execute(Command(request, "create_draft", data), "native")


def human(intent, wi, data, message):
    content = json.dumps({"source": {"channel": "telegram", "message": message}}).encode()
    return SourceInput("native-confirmation", "native_human", content, intent,
                       digest({"intent": intent, "work_item_id": wi, "input": data}))


def start(rig, wi, request="start", actor="producer", message="可以，开工"):
    rig.context = replace(rig.context, actor=actor, source=human("start_work", wi, {}, message))
    return rig.kernel.execute(Command(request, "start_work", {}, wi), "native")


def terminate(rig, wi, request="terminate", actor="producer"):
    data = {"kind": "cancelled", "reason": "Human cancelled this exploration"}
    rig.context = replace(rig.context, actor=actor, source=human("terminate_work", wi, data, "取消"))
    return rig.kernel.execute(Command(request, "terminate_work", data, wi), "native")


def code(result):
    return result["error"]["code"] if result["error"] else result["status"]


def test_draft_without_acceptance_on_its_owners_area_is_created(tmp_path):
    rig = ledger(tmp_path)
    created = create(rig)
    assert created["status"] == "local_committed", created
    result = created["result"]["original_request_result"]
    assert (result["created"], result["profile"], result["operating_area"]) == (True, "exploratory", "OA-PULSE")
    wi = created["work_item"]["id"]
    current, _ = state(rig, wi)
    assert current["status"] == "draft" and current["profile"] == "exploratory"
    assert current["definition"]["acceptance"] == []
    assert not INPUT_KEYS & current["definition"].keys()
    assert current["exploratory"] == {"operating_area": "OA-PULSE"}
    view = rig.kernel.inspect(Query(wi), "native")["result"]["current_observation"]
    assert view["exploratory"] == {"operating_area": "OA-PULSE"} and view["acceptance"] == []
    assert view["affiliation"]["reference"] == {"type": "operating_area", "ref": "OA-PULSE"}
    assert view["affiliation"]["state"] == "admitted"


INPUT_KEYS = {"profile", "operating_area", "work_class"}


@pytest.mark.parametrize("store", ["sqlite", "ledger"])
def test_an_independent_read_shows_what_creation_answered(tmp_path, store):
    if store == "ledger":
        rig = ledger(tmp_path)
        created = create(rig)
        kernel, handle = rig.kernel, "native"
    else:
        host = Host()
        host.contexts = {k: replace(v, admission_policy=POLICY) for k, v in host.contexts.items()}
        kernel, handle = Kernel(tmp_path / "facts.sqlite", host.authenticate), "create"
        created = kernel.execute(Command("explore", "create_draft", EXPLORE), handle)
    assert created["status"] == "local_committed", created
    inspected = kernel.inspect(Query(created["work_item"]["id"]), handle)
    answered = created["result"]["current_observation"]["affiliation"]
    assert answered["state"] == "admitted"
    assert inspected["result"]["current_observation"]["affiliation"] == answered
    assert inspected["next_action"] == created["next_action"]
    assert (inspected["next_action"] or {}).get("intent") != "resolve_business_affiliation"


@pytest.mark.parametrize("change,expected,text", [
    ({"operating_area": None}, "invalid_input", "Required business input is missing: operating_area"),
    ({"operating_area": "OA-EMI"}, "authority_denied", "OA-EMI belongs to emi"),
    ({"operating_area": "OA-NONE"}, "invalid_input", "OA-NONE is not a registered operating area"),
    ({"operating_area": "OA-UNOWNED"}, "policy_unavailable", "registers no owner for OA-UNOWNED"),
    ({"work_class": "guess"}, "invalid_input", "guess is not a registered work class"),
    ({"owner": "emi"}, "authority_denied", "created by its owner for itself"),
    ({"acceptance": [" "]}, "invalid_input", "may leave it empty"),
    ({"why": "CR-ONE matters here"}, "affiliation_source_invalid", "conflicts with the recorded OA-PULSE"),
    ({"extra": "x"}, "invalid_input", "Unsupported business input field: extra"),
])
def test_creation_refuses_without_an_owned_registered_area(tmp_path, change, expected, text):
    rig = ledger(tmp_path)
    data = {k: v for k, v in {**EXPLORE, **change}.items() if v is not None}
    before = git(rig.remote, "rev-parse", "main")
    refused = create(rig, data)
    assert code(refused) == expected and text in refused["error"]["reason"], refused
    assert git(rig.remote, "rev-parse", "main") == before


def test_creation_refuses_without_owners_in_the_platform_policy(tmp_path):
    rig = ledger(tmp_path, DEFAULT_POLICY | {"registered_operating_area_refs": ["OA-PULSE"],
                                             "registered_operating_area_work_classes": ["improvement"]})
    refused = create(rig)
    assert code(refused) == "policy_unavailable" and "OA-PULSE" in refused["error"]["reason"]
    host = Host()  # A fact store without any platform policy.
    kernel = Kernel(tmp_path / "facts.sqlite", host.authenticate)
    refused = kernel.execute(Command("explore", "create_draft", EXPLORE), "create")
    assert code(refused) == "policy_unavailable"


@pytest.mark.parametrize("field,value", [
    ("registered_operating_area_refs", None), ("registered_operating_area_work_classes", None),
    ("registered_operating_area_refs", "OA-PULSE"), ("operating_area_owners", ["producer"]),
    ("operating_area_owners", {"OA-PULSE": 7}), ("policy", None), ("policy", ["OA-PULSE"])])
def test_a_malformed_policy_refuses_creation_as_invalid(tmp_path, field, value):
    rig = Rig(tmp_path)
    publish_policy(rig, POLICY)
    publish_policy(rig, value if field == "policy" else {**POLICY, field: value})
    before = git(rig.remote, "rev-parse", "main")
    refused = create(rig)
    assert code(refused) == "policy_invalid", refused
    assert f"The platform policy field {field} is malformed" in refused["error"]["reason"]
    assert git(rig.remote, "rev-parse", "main") == before


def test_one_in_progress_exploratory_per_agent_per_area(tmp_path):
    rig = ledger(tmp_path)
    first = create(rig, request="first")["work_item"]["id"]
    second = create(rig, request="second")
    assert code(second) == "domain_conflict"
    assert f"already has exploratory work {first} in progress on OA-PULSE" in second["error"]["reason"]
    other = create(rig, {**EXPLORE, "operating_area": "OA-OTHER"}, request="other-area")
    assert other["status"] == "local_committed", other
    # Termination stays available and frees the area for a new draft.
    assert terminate(rig, first)["status"] == "local_committed"
    again = create(rig, request="after-termination")
    assert again["status"] == "local_committed", again


def test_owner_change_moves_the_area_to_the_new_owner(tmp_path):
    rig = ledger(tmp_path)
    original = create(rig, request="producer-draft")["work_item"]["id"]
    publish_policy(rig, {**POLICY, "operating_area_owners": {**POLICY["operating_area_owners"],
                                                             "OA-PULSE": "emi"}})
    refused = start(rig, original, request="former-owner-start")
    assert code(refused) == "authority_denied" and "OA-PULSE belongs to emi" in refused["error"]["reason"]
    assert state(rig, original)[0]["status"] == "draft"
    # The former owner's draft does not occupy the new owner's place on the area.
    mine = create(rig, request="emi-draft", actor="emi")
    assert mine["status"] == "local_committed", mine
    assert code(create(rig, request="emi-second", actor="emi")) == "domain_conflict"
    assert code(create(rig, request="producer-again")) == "authority_denied"
    started = start(rig, mine["work_item"]["id"], request="emi-start", actor="emi")
    assert started["status"] == "local_committed", started


def test_creation_and_start_events_reuse_the_standard_shapes_and_replay(tmp_path):
    rig = ledger(tmp_path)
    wi = create(rig)["work_item"]["id"]
    rig.context = replace(rig.context, source=SourceInput(
        "native-request", "native_agent", b"Bounded native request"))
    standard = rig.kernel.execute(Command("standard", "create_draft", DEFINITION), "native")["work_item"]["id"]
    record = {"type": "operating_area", "ref": "OA-PULSE", "work_class": "improvement",
              "reason": "Human chose the area"}
    rig.context = replace(rig.context, source=human("record_affiliation", standard, record, "OA-PULSE"))
    assert rig.kernel.execute(Command("affiliate", "record_affiliation", record, standard),
                              "native")["status"] == "local_committed"
    mine = [e for h in state(rig, wi)[1] for e in h["events"]]
    theirs = [e for h in state(rig, standard)[1] for e in h["events"]]
    assert [e["kind"] for e in mine] == ["WorkItemCreated", "ExploratoryAreaBound", "AffiliationRecorded"]
    created = mine[0]["payload"]
    assert set(created) == set(theirs[0]["payload"]) == {
        "definition", "profile", "source", "created_at", "main_only"}
    assert created["created_at"] == "2026-10-09T00:00:00Z" and created["main_only"] is True
    assert set(created["definition"]) == set(theirs[0]["payload"]["definition"])
    affiliated = mine[2]["payload"]
    recorded = next(e["payload"] for e in theirs if e["kind"] == "AffiliationRecorded")
    assert set(affiliated) == set(recorded) and set(affiliated["record"]) == set(recorded["record"])
    assert affiliated["record"]["work_item_id"] == wi
    assert affiliated["record"]["admission_ref"] == "OA-PULSE"
    # Another client replays the journal from creation and starts it.
    peer = rig.client(rig.backend(rig.b))
    rig.kernel = peer
    assert start(rig, wi)["status"] == "local_committed"
    current, history = state(rig, wi)
    replayed = None
    for entry in history:
        replayed = domain.reduce(replayed, entry["events"])
    assert replayed is not None and replayed["status"] == current["status"] == "active"
    assert replayed["holder"] == current["holder"] and replayed["affiliation"] == current["affiliation"]
    started = history[-1]["events"][-1]
    assert started["kind"] == "WorkStarted" and set(started["payload"]) == {"principal", "source"}
    assert current["exploratory"]["start_source"] == started["payload"]["source"]


def test_start_needs_the_humans_approval(tmp_path):
    """The approval binds start_work, this WI and this input, as adopt_plan's does."""
    rig = ledger(tmp_path)
    wi = create(rig)["work_item"]["id"]
    before = git(rig.remote, "rev-parse", "main")
    rig.context = replace(rig.context, source=SourceInput(
        "native-request", "native_agent", b"Agent decided to start"))
    refused = rig.kernel.execute(Command("agent-start", "start_work", {}, wi), "native")
    assert code(refused) == "source_invalid" and "needs the human's approval" in refused["error"]["reason"]
    for number, (intent, bound_wi, data) in enumerate((
            ("adopt_plan", wi, {}), ("start_work", "wi_20990101_001", {}),
            ("start_work", wi, {"graph_revision": 1}))):
        rig.context = replace(rig.context, source=human(intent, bound_wi, data, "可以"))
        other = rig.kernel.execute(Command(f"other-{number}", "start_work", {}, wi), "native")
        assert code(other) == "source_invalid", (intent, bound_wi, data, other)
    rig.context = replace(rig.context, source=human("start_work", wi, {"graph_revision": 1}, "开工"))
    planned = rig.kernel.execute(Command("plan-start", "start_work", {"graph_revision": 1}, wi), "native")
    assert code(planned) == "invalid_input" and "no plan graph" in planned["error"]["reason"]
    assert git(rig.remote, "rev-parse", "main") == before
    started = start(rig, wi)
    assert started["status"] == "local_committed", started
    assert state(rig, wi)[0]["holder"]["actor"] == "producer"


def test_start_checks_area_ownership_and_uniqueness_again():
    """The start decision itself reads the area: another in-progress draft of the caller refuses it."""
    context = replace(CREATOR, source=SourceInput("r", "native_agent", b"x"), admission_policy=POLICY,
                      observed_work_item="wi_one", allowed_intents=domain.INTENTS,
                      exploratory_area={"operating_area": "OA-PULSE", "work": []})
    data = {k: v for k, v in EXPLORE.items()}
    created = domain.decide(None, "create_draft", data, context, "op", "wi_one", "2026-12-03T00:00:00Z")
    draft = domain.reduce(None, created.events)
    assert draft is not None
    confirmed = replace(context, generation=1, source=human("start_work", "wi_one", {}, "开工"))
    for work, expected in (
        ([{"id": "wi_two", "status": "draft", "owner": "producer"}], "domain_conflict"),
        ([{"id": "wi_two", "status": "stopped", "owner": "producer"}], "domain_conflict"),
        ([{"id": "wi_two", "status": "draft", "owner": "emi"}], None),
        ([{"id": "wi_two", "status": "terminated", "owner": "producer"}], None),
        ([{"id": "wi_two", "status": "completed", "owner": "producer"}], None),
    ):
        area = replace(confirmed, exploratory_area={"operating_area": "OA-PULSE", "work": work})
        if expected is None:
            domain.decide(draft, "start_work", {}, area, "op2", "wi_one", "2026-12-03T00:00:00Z")
        else:
            with pytest.raises(Rejected) as refused:
                domain.decide(draft, "start_work", {}, area, "op2", "wi_one", "2026-12-03T00:00:00Z")
            assert refused.value.code == expected
    unread = replace(confirmed, exploratory_area=None)
    with pytest.raises(Rejected, match="did not read this operating area"):
        domain.decide(draft, "start_work", {}, unread, "op2", "wi_one", "2026-12-03T00:00:00Z")


def test_concurrent_creation_on_one_area_is_decided_again(tmp_path):
    rig = ledger(tmp_path)
    other = rig.client(rig.backend(rig.b))
    first_kernel = rig.kernel

    def race(stage):
        if stage == "before_push":
            rig.ledger.fault = lambda _: None
            rig.kernel = other
            assert create(rig, request="competing")["status"] == "local_committed"
            rig.kernel = first_kernel

    rig.ledger.fault = race
    raced = create(rig, request="original")
    assert code(raced) == "ledger_conflict", raced
    retried = create(rig, request="original")
    assert code(retried) == "domain_conflict" and "already has exploratory work" in retried[
        "error"]["reason"]


def test_concurrent_start_reads_the_area_claims_as_dependencies(tmp_path):
    """A claim on the area published after the start read it makes the start conflict."""
    rig = ledger(tmp_path)
    publish_policy(rig, {**POLICY, "operating_area_owners": {**POLICY["operating_area_owners"],
                                                             "OA-PULSE": "emi"}})
    theirs = create(rig, request="emi", actor="emi")["work_item"]["id"]
    publish_policy(rig, POLICY)
    mine = create(rig, request="producer")["work_item"]["id"]
    other = rig.client(rig.backend(rig.b))
    first_kernel = rig.kernel

    def race(stage):
        if stage == "before_push":
            rig.ledger.fault = lambda _: None
            rig.kernel = other
            assert terminate(rig, theirs, actor="emi")["status"] == "local_committed"
            rig.kernel = first_kernel

    rig.ledger.fault = race
    assert code(start(rig, mine)) == "ledger_conflict"
    assert start(rig, mine)["status"] == "local_committed"


def explored(tmp_path, *, active):
    rig = ledger(tmp_path)
    wi = create(rig)["work_item"]["id"]
    if active:
        assert start(rig, wi)["status"] == "local_committed"
    return rig, wi, state(rig, wi)[0]


@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize("intent", sorted(exploratory.CLOSED - {"create_child"}))
def test_closed_entries_refuse_exploratory_work(tmp_path, intent, active):
    rig, wi, current = explored(tmp_path, active=active)
    context = replace(rig.context, allowed_intents=domain.INTENTS, generation=current["generation"],
                      source=human(intent, wi, {}, "确认"))
    with pytest.raises(Rejected) as refused:
        domain.decide(current, intent, {}, context, "op", wi, "2026-12-03T00:00:00Z")
    assert refused.value.code == "domain_conflict"
    assert str(refused.value) == f"{intent} is not open for exploratory work; terminate_work stays available"


def test_closed_entries_refuse_through_the_kernel_and_termination_works(tmp_path):
    rig, wi, _ = explored(tmp_path, active=True)
    before = git(rig.remote, "rev-parse", "main")
    for intent, data in (("record_affiliation", {"type": "operating_area", "ref": "OA-OTHER",
                                                 "work_class": "improvement", "reason": "r"}),
                         ("adopt_plan", {"graph": {}, "plan_text": "p"}),
                         ("complete", {"candidate_id": "c"})):
        rig.context = replace(rig.context, source=human(intent, wi, data, "确认"))
        refused = rig.kernel.execute(Command("closed-" + intent, intent, data, wi), "native")
        assert code(refused) == "domain_conflict" and "not open for exploratory work" in refused[
            "error"]["reason"], refused
    rig.context = replace(rig.context, source=SourceInput("r", "native_agent", b"child"))
    child = {k: v for k, v in DEFINITION.items() if k != "owner"} | {"parent": wi}
    refused = rig.kernel.execute(Command("child", "create_child", child), "native")
    assert code(refused) == "domain_conflict" and "create_child is not open" in refused["error"]["reason"]
    assert git(rig.remote, "rev-parse", "main") == before
    assert terminate(rig, wi)["status"] == "local_committed"
    assert state(rig, wi)[0]["status"] == "terminated"


def test_released_reader_refuses_exploratory_journals(tmp_path):
    old = released_kernel("e7fec2599de6f82a9b16449cb97bf89cef0668fe", tmp_path / "released")
    (tmp_path / "rig").mkdir()
    rig = ledger(tmp_path / "rig")
    wi = create(rig)["work_item"]["id"]
    events = [e for h in state(rig, wi)[1] for e in h["events"]]
    script = ("import json,sys; sys.path.insert(0, sys.argv[1]);"
              "from harness_rewrite.domain import reduce; from harness_rewrite.model import Rejected\n"
              "try:\n reduce(None, json.load(sys.stdin)); print('read')\n"
              "except Rejected as exc: print(exc.code)")
    result = subprocess.run([sys.executable, "-I", "-c", script, str(old)],
                            input=json.dumps(events), capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "journal_reader_upgrade_required"


def transcript(root: Path) -> list:
    """Responses of calls without exploratory, on a SQLite store and a production ledger."""
    out: list = []
    host = Host()
    kernel = Kernel(root / "facts.sqlite", host.authenticate, clock=lambda: "2026-12-03T00:00:00+00:00")

    def call(name, command, who):
        response = kernel.execute(command, who)
        out.append([name, response])
        return response

    draft = call("draft", Command("create", "create_draft", INPUT), "create")["work_item"]["id"]
    light = call("light", Command("create-light", "create_lightweight", INPUT), "create")["work_item"]["id"]
    call("start-light", Command("start", "start_work", {}, light), "owner")
    call("start-draft", Command("start-d", "start_work", {}, draft), "owner")
    call("profile-standard", Command("c2", "create_draft", {**INPUT, "profile": "standard"}), "create")
    call("operating-area", Command("c3", "create_draft", {**INPUT, "operating_area": "OA-PULSE"}), "create")
    call("empty-acceptance", Command("c4", "create_draft", {**INPUT, "acceptance": []}), "create")
    out.append(["inspect-draft", kernel.inspect(Query(draft), "owner")])
    out.append(["inspect-light", kernel.inspect(Query(light), "owner")])
    rig = Rig(root / "rig")
    publish_policy(rig, DEFAULT_POLICY)
    rig.context = replace(rig.context, source=SourceInput(
        "native-request", "native_agent", b"Bounded native request"))
    for intent in ("create_lightweight", "create_draft"):
        response = rig.kernel.execute(Command("p-" + intent, intent, DEFINITION), "native")
        out.append([intent, response])
        wi = response["work_item"]["id"]
        if intent == "create_lightweight":
            out.append(["p-start", rig.kernel.execute(Command("p-start", "start_work", {}, wi), "native")])
        out.append(["p-inspect-" + intent, rig.kernel.inspect(Query(wi), "native")])
    return out


def test_calls_without_exploratory_answer_as_before(tmp_path):
    """The fixture holds these responses as the kernel before exploratory produced them."""
    (tmp_path / "rig").mkdir()
    observed = json.loads(json.dumps(transcript(tmp_path), sort_keys=True, ensure_ascii=False))
    assert observed == json.loads(BASELINE.read_text())


@pytest.fixture
def switching(relay_rig):  # noqa: F811  (the imported fixture)
    """The Relay rig with an exploratory draft of its Agent.

    The draft is created through a kernel whose Host also supplies the platform policy;
    the Relay entries below run the installed channel unchanged.
    """
    _, _, kernel, host, wi, proc = relay_rig

    def authenticate(handle):
        return replace(host.authenticate(handle), admission_policy=POLICY)

    host.prepare("create_draft", EXPLORE, None, 0, (), None)
    created = Kernel(Path(host.policy["database"]), authenticate, writer_id=kernel._writer_id).execute(
        Command("explore", "create_draft", EXPLORE), host.handle)
    assert created["status"] == "local_committed", created
    return relay_rig, kernel, host, wi, proc, created["work_item"]["id"]


def assert_draft(kernel, host, target):
    current = kernel.inspect(Query(target), host.handle)["result"]["current_observation"]
    assert current["business_progress"] == "draft" and "start_source" not in current["exploratory"]


def test_human_switch_enters_an_exploratory_draft_read_only(switching, monkeypatch, capsys):
    rig, kernel, host, wi, proc, target = switching
    entry, _, request = switch_request(rig, "/wi switch " + target, "switch-explore", phase="leave")
    assert run(entry, request, proc, capsys, monkeypatch)[0] == 0
    session(proc, 103, "fresh-session")
    code_, entered = run(entry, {**request, "pid": 103, "phase": "enter"}, proc, capsys, monkeypatch)
    assert code_ == 0 and entered["status"] == "read_only", entered
    assert entered["work_item"]["id"] == target and entered["work_item"]["business_progress"] == "draft"
    assert_draft(kernel, host, target)
    back = run(entry, {**request, "phase": "readback"}, proc, capsys, monkeypatch)[1]
    assert back["committed"] is False


@pytest.mark.parametrize("message", ["/wi {}", "/wi continue {}"])
def test_human_slash_continue_reads_an_exploratory_draft_only(switching, monkeypatch, capsys, message):
    rig, kernel, host, wi, proc, target = switching
    entry, _, request = switch_request(rig, message.format(target), "continue-explore")
    # A resume drains effects through the Host delivery root and answers from the views.
    policy_path = entry.parent / "host-policy.json"
    policy = json.loads(policy_path.read_bytes())
    for name in ("delivery", "views"):
        (proc.parent / name).mkdir(mode=0o700)
    policy["views_root"] = str(proc.parent / "views")
    policy_path.write_text(json.dumps(policy))
    code_, answer = run(entry, request, proc, capsys, monkeypatch)
    assert code_ == 0 and answer["status"] == "read_only", answer
    assert_draft(kernel, host, target)


def test_agent_switch_enters_an_exploratory_draft_read_only(switching, tmp_path, monkeypatch, capsys):
    rig, kernel, host, wi, proc, target = switching
    host.prepare("checkpoint", {}, wi, 1, (), None)
    frontier(kernel, host, wi)
    code_, asked = ask(host, wi, target, tmp_path, monkeypatch, capsys)
    assert code_ == 0, asked
    ref = asked["session_switch_request"]["ref"]
    entry = proc.parent / "harness.pyz"
    assert run(entry, {"ref": ref, "pid": 101, "phase": "leave"}, proc, capsys, monkeypatch)[0] == 0
    session(proc, 103, "fresh-session")
    code_, entered = run(entry, {"ref": ref, "pid": 103, "phase": "enter"}, proc, capsys, monkeypatch)
    assert code_ == 0 and entered["status"] == "read_only", entered
    assert entered["work_item"]["business_progress"] == "draft"
    assert_draft(kernel, host, target)


def message(host, event, text):
    """One authenticated Relay ingress that entered this native session (test_session_access)."""
    from tests_rewrite.test_session_access import human as ingress

    return ingress(host, event, text)


def test_a_later_human_message_withdraws_the_start_approval(switching):
    """#1964 R2 P1-1: an approval followed by any later human message no longer starts the draft."""
    rig, kernel, host, wi, proc, target = switching

    def with_policy(handle):
        return replace(host.authenticate(handle), admission_policy=POLICY)

    starter = Kernel(Path(host.policy["database"]), with_policy, writer_id=kernel._writer_id)

    def attempt(request, ref):
        try:
            host.prepare("start_work", {}, target, 1, (), ref, profile="exploratory")
        except Rejected as exc:
            return exc.code
        return code(starter.execute(Command(request, "start_work", {}, target), host.handle))

    approval = message(host, "start-approve", "可以，开工")
    message(host, "start-withdraw", "先别开工，我再想想")
    assert attempt("stale", approval) == "source_invalid"
    assert_draft(kernel, host, target)
    message(host, "start-chat", "今天的提醒看了吗")
    assert attempt("chat-agent", None) == "source_invalid"  # No approval at all.
    fresh = message(host, "start-again", "好，现在开工")
    assert attempt("fresh", fresh) == "local_committed"
    current = kernel.inspect(Query(target), host.handle)["result"]["current_observation"]
    assert current["business_progress"] == "active" and current["exploratory"]["start_source"]


def execute_start(host, wi, ref, request, tmp, monkeypatch, capsys):
    """start_work through the native execute interface, which reads back the WI's profile."""
    from harness_rewrite import cli

    envelope = tmp / (request + ".json")
    envelope.write_text(json.dumps({"request_id": request, "intent": "start_work",
                                    "work_item_id": wi, "input": {}, "human_input_ref": ref}))
    monkeypatch.setattr(cli.sys, "argv", [str(tmp / "harness.pyz")])
    try:
        cli.main(["execute", "--input", str(envelope)], _host=host)
    except Rejected as exc:
        return {"status": "rejected", "error": {"code": exc.code, "reason": exc.reason}}
    return json.loads(capsys.readouterr().out)


def test_only_an_exploratory_start_needs_the_latest_human_message(
        switching, tmp_path, monkeypatch, capsys):
    """#1987 R1 P1-3: a lightweight start keeps the original Host path for an older ref."""
    from tests_rewrite.test_agent_switch import LIGHT

    rig, kernel, host, wi, proc, target = switching
    host.prepare("create_lightweight", LIGHT, None, 0, (), None)
    light = kernel.execute(Command("light", "create_lightweight", LIGHT), host.handle)["work_item"]["id"]
    approval = message(host, "light-approve", "可以，开工")
    message(host, "light-later", "顺便看一下提醒")
    stale = execute_start(host, target, approval, "explore-stale", tmp_path, monkeypatch, capsys)
    assert code(stale) == "source_invalid" and "latest" in stale["error"]["reason"], stale
    assert_draft(kernel, host, target)
    started = execute_start(host, light, approval, "light-stale", tmp_path, monkeypatch, capsys)
    assert code(started) == "local_committed", started


def test_external_entry_starts_with_its_platform_confirmation(external, tmp_path):
    """#1964 R2 P1-2: an external entry's structured platform confirmation is the approval."""
    from harness_rewrite import external_entry
    from tests_rewrite.test_external_entry import bind, confirm, launcher

    policy, proc, inputs, data, python, entry = external
    binding_id, _ = bind(data, inputs)
    launcher(proc, python, entry, binding_id)
    host = NativeHost(policy, proc=proc, pid=101)

    def with_policy(handle):
        return replace(host.authenticate(handle), admission_policy=POLICY)

    kernel = Kernel(tmp_path / "external.sqlite", with_policy)
    draft = {**EXPLORE, "owner": "producer"}
    host.prepare("create_draft", draft, None, 0, (), None)
    created = kernel.execute(Command("external-create", "create_draft", draft), host.handle)
    assert created["status"] == "local_committed", created
    wi = created["work_item"]["id"]

    policy_data = data

    def confirmed(intent, data, event):
        request_id = external_entry.request_decision(policy_data, binding_id, "producer", "chatgpt_web",
                                                     intent, wi, data)
        request = json.loads((external_entry.directory(policy_data, "requests")
                              / (request_id + ".json")).read_text())
        return confirm(inputs, "entry:" + binding_id, {
            "schema": external_entry.CONFIRMATION, "kind": "decision", "request_id": request_id,
            "binding_id": binding_id, "intent": intent, "work_item_id": wi,
            "input_digest": request["input_digest"]}, event)

    # A confirmation of other content is no approval of this start.
    other = confirmed("start_work", {"graph_revision": 1}, "cb-other")
    with pytest.raises(Rejected, match="different content"):
        host.prepare("start_work", {}, wi, 1, (), other)
    ref = confirmed("start_work", {}, "cb-start")
    host.prepare("start_work", {}, wi, 1, (), ref)
    started = kernel.execute(Command("external-start", "start_work", {}, wi), host.handle)
    assert started["status"] == "local_committed", started
    assert started["work_item"]["business_progress"] == "active"


def test_no_slash_command_starts_exploratory_work(switching, monkeypatch, capsys):
    """#1964 R2 P1-3: Relay has no start command, so no Relay path starts it without its binding.

    The draft starts only through start_work, the path every Agent-executed start takes;
    /wi WI and /wi continue (which Relay binds for agy) only read it.
    """
    from harness_rewrite import channel

    rig, kernel, host, wi, proc, target = switching
    with pytest.raises(Rejected, match="Unsupported daily command"):
        channel.parse("/wi start " + target)
    assert not any("start" in command for command in channel.HELP["commands"])
    entry, _, request = switch_request(rig, "/wi start " + target, "slash-start")
    with pytest.raises(Rejected, match="Unsupported daily command"):
        run(entry, request, proc, capsys, monkeypatch)
    assert_draft(kernel, host, target)


def test_guide_describes_exploratory_creation_and_its_start(tmp_path):
    from harness_rewrite import guide

    draft = guide.read("create_draft")
    assert "latest message approving the start as human_input_ref" in draft["guide"]["purpose"]
    assert set(draft["guide"]["optional"]) == {"profile", "operating_area", "work_class"}
    assert "may be [] for exploratory" in draft["guide"]["required"]["acceptance"]
    assert draft["input"].startswith("input {summary, why, what, acceptance, resources, profile?, "
                                     "operating_area?, work_class?}")
    starting = guide.read("start_work")["guide"]
    assert starting["human_input_ref"] == "lightweight and standard: not used. Exploratory: " + guide.HUMAN_REF
    assert any("needs the human's approval" in r["reason"] for r in starting["rejections"])
    assert "completes by complete_lightweight once amend_definition" in draft["guide"]["purpose"]
    closing = guide.read("complete_lightweight")["guide"]
    assert closing["work_item_id"] == "required: the lightweight or exploratory WI you hold"
    assert closing["optional"]["evidence"].startswith("exploratory only, then required")
    assert "confirmation code" in closing["human_input_ref"]
    assert any("acceptance of this evidence mapping" in r["reason"] for r in closing["rejections"])
    assert any("without acceptance criteria cannot complete" in r["reason"] for r in closing["rejections"])
    # The exploratory example executes as written once its placeholders are filled.
    rig = ledger(tmp_path)
    example = json.loads(json.dumps(draft["guide"]["exploratory_example"]).replace(
        "<OA>", "OA-PULSE").replace("<WORK_CLASS>", "improvement"))
    created = create(rig, {**example["input"], "owner": "producer"})
    assert created["status"] == "local_committed", created
    assert start(rig, created["work_item"]["id"])["status"] == "local_committed"
    # A standard draft still refuses the exploratory fields the guide now lists.
    rig.context = replace(rig.context, source=SourceInput("r", "native_agent", b"standard"))
    for extra in ({"operating_area": "OA-PULSE"}, {"work_class": "improvement"}, {"profile": "standard"}):
        refused = rig.kernel.execute(Command("std-" + next(iter(extra)), "create_draft", {**DEFINITION, **extra}),
                                     "native")
        assert refused["error"]["reason"] == "Unsupported business input field: " + next(iter(extra))


def test_project_page_renders_an_exploratory_draft(tmp_path):
    from harness_rewrite import project_page

    rig = ledger(tmp_path)
    wi = create(rig)["work_item"]["id"]
    response = rig.kernel.inspect(Query(wi), "native")
    text, _ = project_page.render(response, as_of="2026-12-03T00:00:00Z", baseline=None)
    assert wi in text or "Fixture work for tests." in text
