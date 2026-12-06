"""Exploratory WI slice 2: reopen, takeover, handover and the human's acceptance.

Spec: agent-harness/project-specs/harness-exploratory-wi-design.md, sections 8 to 10.
Each test name is the anchor a section of that spec cites.
"""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import sys

import pytest

from harness_rewrite import Command, Kernel, Query, SourceInput, exploratory, stats
from harness_rewrite.model import Rejected
from tests_rewrite.test_default_affiliation import publish_policy, state
from tests_rewrite.test_exploratory_wi import (
    POLICY, code, create, human, ledger, start, terminate,
)
from tests_rewrite.test_exploratory_wi import switching as switching  # noqa: F401  (fixture)
from tests_rewrite.test_external_entry import external as external  # noqa: F401  (fixture)
from tests_rewrite.test_native_host import native as native  # noqa: F401  (fixture)
from tests_rewrite.test_production_ledger import git
from tests_rewrite.test_relay_session import rig as relay_rig  # noqa: F401  (fixture)
from tests_rewrite.test_review import ARTIFACT

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ComputeCost"))
from pulse_meter import outcomes  # noqa: E402

EMI_OWNS = {**POLICY, "operating_area_owners": {**POLICY["operating_area_owners"], "OA-PULSE": "emi"}}


def decide(rig, intent, data, wi, request, actor="producer", message="确认", session=None):
    """One human-confirmed control intent from `actor`'s session."""
    rig.context = replace(rig.context, actor=actor, source=human(intent, wi, data, message),
                          **({"session": session} if session else {}))
    return rig.kernel.execute(Command(request, intent, data, wi), "native")


def reopen(rig, wi, request, actor="producer"):
    return decide(rig, "reopen_work", {"reason": "Human reopens it", "nodes": []}, wi, request, actor)


def take_over(rig, wi, request, actor="producer"):
    return decide(rig, "assume_control", {"reason": "Human hands it over"}, wi, request, actor)


def stop(rig, wi, request, actor):
    return decide(rig, "stop", {"reason": "Human pauses it"}, wi, request, actor)


def emis_started_work(tmp_path):
    """An exploratory WI emi started while emi owned OA-PULSE, before the OA passed to producer."""
    rig = ledger(tmp_path, EMI_OWNS)
    theirs = create(rig, request="emi-draft", actor="emi")["work_item"]["id"]
    assert start(rig, theirs, request="emi-start", actor="emi")["status"] == "local_committed"
    publish_policy(rig, POLICY)
    return rig, theirs


def test_takeover_and_reopen_refuse_a_second_in_progress_work_on_the_area(tmp_path):
    rig, theirs = emis_started_work(tmp_path)
    mine = create(rig, request="producer-draft")["work_item"]["id"]
    before = git(rig.remote, "rev-parse", "main")
    refused = take_over(rig, theirs, "take-while-holding")
    assert code(refused) == "domain_conflict", refused
    assert f"producer already has exploratory work {mine} in progress on OA-PULSE" in refused["error"]["reason"]
    assert git(rig.remote, "rev-parse", "main") == before
    assert terminate(rig, mine, request="end-mine")["status"] == "local_committed"
    taken = take_over(rig, theirs, "take-after-ending")
    assert taken["status"] == "local_committed", taken
    current, _ = state(rig, theirs)
    assert (current["definition"]["owner"], current["holder"]["actor"]) == ("producer", "producer")
    # Reopening the ended draft would make producer hold two on the area.
    refused = reopen(rig, mine, "reopen-while-holding")
    assert code(refused) == "domain_conflict" and theirs in refused["error"]["reason"], refused
    assert state(rig, mine)[0]["status"] == "terminated"


def test_concurrent_takeover_and_creation_are_decided_again(tmp_path):
    rig, theirs = emis_started_work(tmp_path)
    other = rig.client(rig.backend(rig.b))
    first_kernel = rig.kernel

    def race(stage):
        if stage == "before_push":
            rig.ledger.fault = lambda _: None
            saved, rig.kernel = rig.context, other
            assert create(rig, request="competing")["status"] == "local_committed"
            rig.kernel, rig.context = first_kernel, saved

    rig.ledger.fault = race
    assert code(take_over(rig, theirs, "take")) == "ledger_conflict"
    retried = take_over(rig, theirs, "take")
    assert code(retried) == "domain_conflict" and "already has exploratory work" in retried["error"]["reason"]
    assert state(rig, theirs)[0]["holder"]["actor"] == "emi"


def test_reopen_from_stopped_by_another_agent_checks_the_new_owner(tmp_path):
    rig, theirs = emis_started_work(tmp_path)
    assert stop(rig, theirs, "emi-stop", "emi")["status"] == "local_committed"
    # The former owner no longer owns the area.
    refused = reopen(rig, theirs, "emi-reopen", actor="emi")
    assert code(refused) == "authority_denied" and "OA-PULSE belongs to producer" in refused["error"]["reason"]
    # The new owner is checked as the owner the reopen makes.
    mine = create(rig, request="producer-draft")["work_item"]["id"]
    refused = reopen(rig, theirs, "producer-reopen-holding")
    assert code(refused) == "domain_conflict" and mine in refused["error"]["reason"], refused
    assert terminate(rig, mine, request="end-mine")["status"] == "local_committed"
    reopened = reopen(rig, theirs, "producer-reopen")
    assert reopened["status"] == "local_committed", reopened
    current, _ = state(rig, theirs)
    assert (current["status"], current["definition"]["owner"], current["holder"]["actor"]) == (
        "active", "producer", "producer")


def test_execution_moves_only_between_the_owners_sessions(tmp_path):
    rig = ledger(tmp_path)
    wi = create(rig)["work_item"]["id"]
    assert start(rig, wi)["status"] == "local_committed"
    holder = state(rig, wi)[0]["holder"]
    before = git(rig.remote, "rev-parse", "main")
    for actor in ("emi",):
        target = {**holder, "actor": actor}
        refused = decide(rig, "rollover", {"target": target, "summary": "hand over"}, wi, "to-" + actor)
        assert code(refused) == "authority_denied", refused
        assert "moves only between sessions of its owner producer" in refused["error"]["reason"]
    assert git(rig.remote, "rev-parse", "main") == before
    target = {**holder, "session": "producer-second-session"}
    reserved = decide(rig, "rollover", {"target": target, "summary": "hand over"}, wi, "to-mine")
    assert reserved["status"] == "local_committed", reserved
    transfer = state(rig, wi)[0]["transfer"]["id"]
    accepted = decide(rig, "accept_transfer", {"transfer_id": transfer}, wi, "accept",
                      session="producer-second-session")
    assert accepted["status"] == "local_committed", accepted
    current, _ = state(rig, wi)
    assert (current["status"], current["holder"]["session"]) == ("active", "producer-second-session")


def test_handover_is_refused_before_it_releases_the_holder(tmp_path):
    """#1991 R1 P1-1: a handover the OA owner change forbids leaves the holder in place."""
    rig, theirs = emis_started_work(tmp_path)
    before, _ = state(rig, theirs)
    holder = before["holder"]
    target = {**holder, "session": "emi-second-session"}
    rig.context = replace(rig.context, actor="emi", session=holder["session"])
    attempts = [("rollover", {"target": target, "summary": "hand over"}, None),
                ("request_rollover", {"summary": "hand over"}, None),
                ("prepare_rollover", {"summary": "hand over"}, {"source": holder})]
    for intent, data, proof in attempts:
        rig.context = replace(rig.context, source=human(intent, theirs, data, "换会话"),
                              session_handover=proof)
        refused = rig.kernel.execute(Command("emi-" + intent, intent, data, theirs), "native")
        assert code(refused) == "authority_denied", (intent, refused)
        assert "OA-PULSE belongs to producer" in refused["error"]["reason"]
    rig.context = replace(rig.context, session_handover=None)
    after, _ = state(rig, theirs)
    assert (after["status"], after["holder"], after["transfer"], after["generation"]) == (
        "active", holder, None, before["generation"])
    assert after["grants"] == before["grants"]


def test_a_reserved_handover_is_checked_again_on_acceptance(tmp_path):
    rig = ledger(tmp_path)
    wi = create(rig)["work_item"]["id"]
    assert start(rig, wi)["status"] == "local_committed"
    holder = state(rig, wi)[0]["holder"]
    target = {**holder, "session": "producer-second-session"}
    reserved = decide(rig, "rollover", {"target": target, "summary": "hand over"}, wi, "reserve")
    assert reserved["status"] == "local_committed", reserved
    publish_policy(rig, {**POLICY, "operating_area_owners": {**POLICY["operating_area_owners"], "OA-PULSE": "emi"}})
    transfer = state(rig, wi)[0]["transfer"]["id"]
    refused = decide(rig, "accept_transfer", {"transfer_id": transfer}, wi, "accept",
                     session="producer-second-session")
    assert code(refused) == "authority_denied" and "OA-PULSE belongs to emi" in refused["error"]["reason"]


def test_reopen_and_takeover_resume_started_work_and_keep_a_draft_a_draft(tmp_path):
    rig = ledger(tmp_path)
    draft = create(rig, request="draft")["work_item"]["id"]
    assert terminate(rig, draft, request="end-draft")["status"] == "local_committed"
    assert reopen(rig, draft, "reopen-draft")["status"] == "local_committed"
    current, _ = state(rig, draft)
    assert (current["status"], current["holder"]) == ("draft", None)
    assert terminate(rig, draft, request="end-draft-again")["status"] == "local_committed"
    started = create(rig, request="started")["work_item"]["id"]
    assert start(rig, started)["status"] == "local_committed"
    assert take_over(rig, started, "take-started")["status"] == "local_committed"
    assert state(rig, started)[0]["status"] == "active"
    assert terminate(rig, started, request="end-started")["status"] == "local_committed"
    assert reopen(rig, started, "reopen-started")["status"] == "local_committed"
    current, _ = state(rig, started)
    assert (current["status"], current["holder"]["actor"]) == ("active", "producer")


def record(rig, wi, request="record"):
    rig.context = replace(rig.context, actor="producer", artifacts=(ARTIFACT,),
                          source=SourceInput("native-record", "native_agent", b"Recorded work"))
    data = {"summary": "Mapped what was tried", "resources": ["repo"], "artifacts": [ARTIFACT.reference()]}
    recorded = rig.kernel.execute(Command(request, "record_work", data, wi), "native")
    assert recorded["status"] == "local_committed", recorded
    rig.context = replace(rig.context, artifacts=())
    return recorded["result"]["original_request_result"]["record_id"]


def test_completion_needs_human_confirmed_criteria_and_matching_evidence(tmp_path):
    rig = ledger(tmp_path)
    wi = create(rig)["work_item"]["id"]
    assert start(rig, wi)["status"] == "local_committed"
    first = record(rig, wi)
    done = {"record_ids": [first], "acceptance_refs": [], "evidence": {}}
    refused = decide(rig, "complete_lightweight", done, wi, "complete-empty", message="验收")
    assert code(refused) == "domain_conflict" and "without acceptance criteria" in refused["error"]["reason"]
    amend = {"previous_revision": 1, "reason": "The human set the criteria", "why": "w", "what": "w",
             "acceptance": ["The map names what helped", "The map names what did not"]}
    rig.context = replace(rig.context, source=SourceInput("agent", "native_agent", b"Agent wrote criteria"))
    agent = rig.kernel.execute(Command("amend-agent", "amend_definition", amend, wi), "native")
    assert code(agent) == "source_invalid", agent
    assert decide(rig, "amend_definition", amend, wi, "amend", message="验收就这两条")["status"] == "local_committed"
    second = record(rig, wi, "record-2")
    both, refs = [first, second], ["AC-1", "AC-2"]
    for request, data, expected, text in (
            ("no-records", {"record_ids": [], "acceptance_refs": refs, "evidence": {}},
             "invalid_input", "must identify work records"),
            ("other-record", {"record_ids": ["rec_other"], "acceptance_refs": refs, "evidence": {}},
             "domain_conflict", "record_ids must be exactly "),
            ("no-criteria", {"record_ids": both, "acceptance_refs": [], "evidence": {}},
             "domain_conflict", "acceptance_refs must be exactly AC-1, AC-2"),
            # #1991 R1 P1-2: two criteria and records that name no criterion.
            ("no-evidence", {"record_ids": both, "acceptance_refs": refs},
             "invalid_input", "Exploratory completion maps every criterion to its evidence"),
            ("criterion-without-evidence", {"record_ids": both, "acceptance_refs": refs,
                                            "evidence": {"AC-1": both}},
             "domain_conflict", "AC-2 has no evidence"),
            ("empty-evidence", {"record_ids": both, "acceptance_refs": refs,
                                "evidence": {"AC-1": both, "AC-2": []}},
             "domain_conflict", "AC-2 has no evidence"),
            ("unknown-criterion", {"record_ids": both, "acceptance_refs": refs,
                                   "evidence": {"AC-1": [first], "AC-2": [second], "AC-3": [first]}},
             "domain_conflict", "AC-3 is not a criterion of this WI"),
            ("foreign-record", {"record_ids": both, "acceptance_refs": refs,
                                "evidence": {"AC-1": [first], "AC-2": ["rec_other"]}},
             "domain_conflict", "rec_other is not a completed work record of this WI"),
            ("record-without-criterion", {"record_ids": both, "acceptance_refs": refs,
                                          "evidence": {"AC-1": [first], "AC-2": [first]}},
             "domain_conflict", second + " is evidence of no criterion")):
        refused = decide(rig, "complete_lightweight", data, wi, request, message="验收")
        assert code(refused) == expected and text in refused["error"]["reason"], (request, refused)
    data = {"record_ids": both, "acceptance_refs": refs, "evidence": {"AC-1": [first], "AC-2": [second]}}
    rig.context = replace(rig.context, source=SourceInput("agent", "native_agent", b"Agent says done"))
    agent = rig.kernel.execute(Command("complete-agent", "complete_lightweight", data, wi), "native")
    assert code(agent) == "source_invalid", agent
    # The kernel checks the source's binding: a source bound to another mapping is refused.
    other = {**data, "evidence": {"AC-1": [second], "AC-2": [first]}}
    rig.context = replace(rig.context, source=human("complete_lightweight", wi, other, "验收通过"))
    swapped = rig.kernel.execute(Command("complete-swapped", "complete_lightweight", data, wi), "native")
    assert code(swapped) == "source_invalid", swapped
    completed = decide(rig, "complete_lightweight", data, wi, "complete", message="验收通过")
    assert completed["status"] == "local_committed", completed
    view = rig.kernel.inspect(Query(wi), "native")["result"]["current_observation"]
    assert view["business_progress"] == "completed"
    assert view["terminal"]["profile"] == "exploratory" and view["terminal"]["record_ids"] == both
    assert view["terminal"]["evidence"] == {"AC-1": [first], "AC-2": [second]}
    # Stats counts it as a human-accepted completion of its records.
    [counted] = stats.completions(state(rig, wi)[1])
    assert (counted["profile"], counted["verification"]) == ("exploratory", "human")
    # #1991 R1 P1-3: the Stats outcome table counts the exported completion.
    exported = stats.facts(rig.ledger, rig.context.namespace, "2026-12-05T00:00:00+00:00")
    assert [(r[0], r[1]) for r in outcomes.rows(exported) if r[0] == wi] == [(wi, "wi_completed")]
    # A reopen from completed resumes active under the caller and clears the end.
    assert reopen(rig, wi, "reopen-completed")["status"] == "local_committed"
    current, _ = state(rig, wi)
    assert (current["status"], current["holder"]["actor"], current["terminal"]) == ("active", "producer", None)


def test_lightweight_completion_takes_no_evidence(tmp_path):
    from tests_rewrite.test_lightweight import light, record as light_record
    from tests_rewrite.test_workflow import error

    rig = light(tmp_path)
    work = light_record(rig)
    data = {"record_ids": [work], "acceptance_refs": ["AC-1"], "evidence": {"AC-1": [work]}}
    refused = rig.approve("complete_lightweight", data, request="light-evidence")
    assert error(refused) == "invalid_input", refused
    assert refused["error"]["reason"] == "Unsupported business input field: evidence"


def test_continue_here_moves_started_work_to_another_session_of_its_owner(tmp_path):
    rig = ledger(tmp_path)
    wi = create(rig)["work_item"]["id"]
    assert start(rig, wi)["status"] == "local_committed"
    moved = decide(rig, "continue_here", {"reason": "Human continues here"}, wi, "continue",
                   session="producer-second-session")
    assert moved["status"] == "local_committed", moved
    current, _ = state(rig, wi)
    assert (current["status"], current["holder"]["session"]) == ("active", "producer-second-session")
    refused = decide(rig, "continue_here", {"reason": "Another Agent continues"}, wi, "continue-emi",
                     actor="emi", session="emi-session")
    assert code(refused) == "authority_denied", refused


@pytest.mark.parametrize("intent,data", [
    ("request_switch", {"target": "wi_20990101_001", "summary": "go"}),
    ("request_rollover", {"summary": "hand over"}),
    ("prepare_rollover", {"summary": "hand over"}),
    ("rename_work", {"reason": "clearer", "title": "Reminder map"}),
    ("add_requirement", {"previous_revision": 1, "reason": "r", "what": "w", "acceptance": ["a"],
                         "material_refs": []}),
])
def test_other_session_and_definition_entries_take_their_usual_rules(tmp_path, intent, data):
    """Opened entries reach their own checks instead of the exploratory refusal."""
    rig = ledger(tmp_path)
    wi = create(rig)["work_item"]["id"]
    assert start(rig, wi)["status"] == "local_committed"
    answered = decide(rig, intent, data, wi, "opened-" + intent)
    reason = (answered.get("error") or {}).get("reason", "")
    assert "not open for exploratory work" not in reason, answered


CRITERIA = {"reason": "The human set the criteria", "why": "w", "what": "w",
            "acceptance": ["The map names what helped"]}


def native_execute(host, intent, data, wi, ref, request, tmp, monkeypatch, capsys):
    """One intent through the native execute interface, which reads back the WI's profile."""
    from harness_rewrite import cli

    envelope = tmp / (request + ".json")
    envelope.write_text(json.dumps({"request_id": request, "intent": intent, "work_item_id": wi,
                                    "input": data, **({"human_input_ref": ref} if ref else {})}))
    monkeypatch.setattr(cli.sys, "argv", [str(tmp / "harness.pyz")])
    try:
        cli.main(["execute", "--input", str(envelope)], _host=host)
    except Rejected as exc:
        return {"status": "rejected", "error": {"code": exc.code, "reason": exc.reason}}
    return json.loads(capsys.readouterr().out)


def ready_to_complete(host, kernel, wi, approve, criteria=1):
    """Started exploratory work with `criteria` criteria and as many records, through the NativeHost.

    `approve(intent, data, event)` returns the human_input_ref approving that command.
    """
    amend = {**CRITERIA, "previous_revision": 1,
             "acceptance": [f"The map names finding {n + 1}" for n in range(criteria)]}
    for intent, data in (("start_work", {}), ("amend_definition", amend)):
        generation = kernel.inspect(Query(wi), host.handle)["work_item"]["generation"]
        host.prepare(intent, data, wi, generation, (), approve(intent, data, "ready-" + intent),
                     profile="exploratory")
        done = kernel.execute(Command("ready-" + intent, intent, data, wi), host.handle)
        assert done["status"] == "local_committed", done
    records = []
    for n in range(criteria):
        work = {"summary": f"Mapped finding {n + 1}", "resources": ["repo"], "artifacts": [ARTIFACT.reference()]}
        host.prepare("record_work", work, wi, 1, (ARTIFACT,), profile="exploratory")
        recorded = kernel.execute(Command(f"ready-record-{n}", "record_work", work, wi), host.handle)
        assert recorded["status"] == "local_committed", recorded
        records.append(recorded["result"]["original_request_result"]["record_id"])
    refs = [f"AC-{n + 1}" for n in range(criteria)]
    return {"record_ids": records, "acceptance_refs": refs,
            "evidence": {ref: [record] for ref, record in zip(refs, records)}}


def say(host, text):
    """The Agent's reply in this native (Pi) session, as the human sees it in the channel."""
    with host.native_log().open("a") as stream:
        row = {"role": "assistant", "content": [{"type": "text", "text": text}]}
        stream.write(json.dumps({"type": "message", "message": row}) + "\n")


def test_native_completion_binds_the_mapping_the_human_was_shown(switching, tmp_path, monkeypatch, capsys):
    """#1991 R3 P1: the human's latest message answers the Agent message right before it, which
    shows the evidence mapping with its confirmation code; the Host checks that code against
    the command, independently of the input the Agent submits."""
    from tests_rewrite.test_exploratory_wi import message

    rig, kernel, host, wi, proc, target = switching

    def with_policy(handle):
        return replace(host.authenticate(handle), admission_policy=POLICY)

    owner = Kernel(Path(host.policy["database"]), with_policy, writer_id=kernel._writer_id)
    done = ready_to_complete(host, owner, target, lambda intent, data, event: message(host, event, "可以"),
                             criteria=2)
    [first, second] = done["record_ids"]
    shown = exploratory.confirmation_code(target, done["evidence"])
    swapped = {**done, "evidence": {"AC-1": [second], "AC-2": [first]}}
    other = exploratory.confirmation_code(target, swapped["evidence"])
    assert shown != other

    def attempt(request, ref, data=done):
        return native_execute(host, "complete_lightweight", data, target, ref, request, tmp_path,
                              monkeypatch, capsys)

    # The first call, without a human reference, returns the preview to show.
    asked = attempt("ask", None)
    assert asked["status"] == "needs_confirmation" and code(asked) == "needs_confirmation", asked
    start = asked["error"]["reason"].index("```pulse-confirm")
    block = asked["error"]["reason"][start:asked["error"]["reason"].index("\n```", start) + 4]
    assert block == exploratory.preview(target, done["evidence"]) and f"code: {shown}" in block
    say(host, f"验收对应关系，请确认：\n{block}")
    # Only a reply of the code alone (or 确认/同意/approve and the code) accepts.
    for request, answer in (("accept-no", f"不 {shown}"), ("accept-question", f"{shown}?"),
                            ("accept-not-yet", f"先别，{shown}"), ("accept-no-code", "验收通过"),
                            ("accept-other", f"确认 {other}")):
        refused = attempt(request, message(host, request, answer))
        assert code(refused) == "source_invalid" and shown in refused["error"]["reason"], (answer, refused)
    # The block the Agent showed differs in one line (another mapping's code and records).
    say(host, "请确认：\n" + exploratory.preview(target, swapped["evidence"]))
    changed_ = attempt("changed", message(host, "accept-changed", f"确认 {shown}"))
    assert code(changed_) == "source_invalid" and "pulse-confirm" in changed_["error"]["reason"], changed_
    say(host, "请确认：\n" + block.replace(f"AC-1: {first}", f"AC-1: {second}"))
    changed_ = attempt("changed-line", message(host, "accept-changed-line", f"确认 {shown}"))
    assert code(changed_) == "source_invalid" and "AC-1:" in changed_["error"]["reason"], changed_
    # The code without the block.
    say(host, f"可以验收吗？确认码 {shown}")
    bare = attempt("bare", message(host, "accept-bare", shown))
    assert code(bare) == "source_invalid" and "pulse-confirm" in bare["error"]["reason"], bare
    # Shown and answered, but a later human message supersedes it.
    say(host, f"验收对应关系，请确认：\n{block}")
    accepted = message(host, "accept", f"确认 {shown}")
    message(host, "accept-later", "顺便看下明天的提醒")
    stale = attempt("stale", accepted)
    assert code(stale) == "source_invalid" and "latest" in stale["error"]["reason"], stale
    assert kernel.inspect(Query(target), host.handle)["work_item"]["business_progress"] == "active"
    # Shown, then answered 确认 <code> by the human's latest message: completed.
    say(host, f"再确认一次：\n{block}")
    completed = attempt("complete", message(host, "accept-again", f"确认 {shown}"))
    assert completed["status"] == "local_committed", completed
    view = kernel.inspect(Query(target), host.handle)["result"]["current_observation"]
    assert view["business_progress"] == "completed" and view["terminal"]["evidence"] == done["evidence"]
    assert view["terminal"]["confirmation_code"] == shown
    # A lightweight completion keeps the original Host path for an older reference.
    host.prepare("complete_lightweight", {"record_ids": [], "acceptance_refs": []}, wi, 1, (), accepted,
                 profile="lightweight")


@pytest.mark.parametrize("runtime,row,text", [
    ("cc", {"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "thinking", "thinking": "hidden"}, {"type": "text", "text": "确认码 accept-0"}]}}, "确认码 accept-0"),
    ("cc", {"type": "assistant", "isSidechain": True, "message": {"role": "assistant", "content": [
        {"type": "text", "text": "sub-agent"}]}}, None),
    ("codex", {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [
        {"type": "output_text", "text": "确认码 accept-0"}]}}, "确认码 accept-0"),
    ("codex", {"type": "response_item", "payload": {"type": "reasoning", "summary": []}}, None),
    ("pi", {"type": "message", "message": {"role": "assistant", "content": [
        {"type": "text", "text": "确认码 accept-0"}]}}, "确认码 accept-0"),
    ("agy", {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "确认码 accept-0"},
     "确认码 accept-0"),
    ("agy", {"step_index": 2, "source": "MODEL", "type": "TOOL_CALL", "content": "x"}, None),
])
def test_each_runtime_reads_the_agents_visible_reply(runtime, row, text):
    from harness_rewrite.session_sources import agent_text

    assert agent_text(row, runtime) == text


def test_external_completion_binds_its_confirmed_evidence(external, tmp_path):
    """On an external entry the platform confirmation covers the command, the mapping included."""
    from harness_rewrite import external_entry
    from harness_rewrite.native_host import NativeHost
    from tests_rewrite.test_exploratory_wi import EXPLORE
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
    wi = kernel.execute(Command("external-create", "create_draft", draft), host.handle)["work_item"]["id"]

    def confirmed(intent, command, event):
        request_id = external_entry.request_decision(data, binding_id, "producer", "chatgpt_web",
                                                     intent, wi, command)
        request = json.loads((external_entry.directory(data, "requests") / (request_id + ".json")).read_text())
        return confirm(inputs, "entry:" + binding_id, {
            "schema": external_entry.CONFIRMATION, "kind": "decision", "request_id": request_id,
            "binding_id": binding_id, "intent": intent, "work_item_id": wi,
            "input_digest": request["input_digest"]}, event)

    done = ready_to_complete(host, kernel, wi, confirmed)
    other = confirmed("complete_lightweight", {**done, "evidence": {"AC-1": []}}, "cb-other-evidence")
    with pytest.raises(Rejected, match="different content"):
        host.prepare("complete_lightweight", done, wi, 1, (), other, profile="exploratory")
    ref = confirmed("complete_lightweight", done, "cb-complete")
    host.prepare("complete_lightweight", done, wi, 1, (), ref, profile="exploratory")
    completed = kernel.execute(Command("external-complete", "complete_lightweight", done, wi), host.handle)
    assert completed["status"] == "local_committed", completed
    assert completed["work_item"]["business_progress"] == "completed"
