"""Exploratory WI slice 4: the human's decision on a goal-map stone (`/wi decide`).

Spec: agent-harness/project-specs/harness-exploratory-wi-design.md, section 13. Each test
name is the anchor a section of that spec cites.
"""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path

import pytest

from harness_rewrite import Command, Kernel, Query, SourceInput, channel, project_page
from harness_rewrite.model import Rejected, digest
from tests_rewrite.test_agent_switch import run
from tests_rewrite.test_default_affiliation import state
from tests_rewrite.test_exploratory_goal_map import MAP, changed, started, write
from tests_rewrite.test_exploratory_wi import POLICY, code, create, ledger
from tests_rewrite.test_exploratory_wi import switching as switching  # noqa: F401  (fixture)
from tests_rewrite.test_external_entry import external as external  # noqa: F401  (fixture)
from tests_rewrite.test_native_host import native as native  # noqa: F401  (fixture)
from tests_rewrite.test_production_ledger import git
from tests_rewrite.test_relay_channel import switch_request
from tests_rewrite.test_relay_session import rig as relay_rig  # noqa: F401  (fixture)
from tests_rewrite.test_workflow import DEFINITION

S2_DECISION = "选 S2：先拆一周成本，对上账单再说"


def ingress(intent, wi, data, text, observed=1000):
    """A Relay human-input record: the message and when Relay observed it."""
    record = {"source": {"channel": "telegram", "message": text},
              "poolKey": "telegram:fixture", "observedAtMs": observed}
    return SourceInput("native-confirmation", "native_human", json.dumps(record).encode(), intent,
                       digest({"intent": intent, "work_item_id": wi, "input": data}))


def decide(rig, wi, version, stone, conclusion, request="decide", message=None, data=None, observed=1000):
    """record_decision with the human's /wi decide message as its source (the ledger rig)."""
    text = message or f"/wi decide {wi} v{version} {stone} {conclusion}"
    data = data or {"version": version, "stone": stone, "conclusion": conclusion}
    rig.context = replace(rig.context, source=ingress("record_decision", wi, data, text, observed))
    return rig.kernel.execute(Command(request, "record_decision", data, wi), "native")


def relay_message(rig, text, event, observed):
    """One Relay ingress in Host custody with the receipt time Relay recorded for it."""
    entry, ref, request = switch_request(rig, text, event)
    policy = json.loads((entry.parent / "host-policy.json").read_bytes())
    record = Path(policy["human_inputs"]) / (ref + ".json")
    saved = json.loads(record.read_bytes())
    record.write_text(json.dumps({**saved, "observedAtMs": observed}))
    return entry, ref, request


def in_ledger(rig, needle):
    """Whether any file on the production ledger's main holds `needle`."""
    import subprocess

    found = subprocess.run(["git", "-C", str(rig.remote), "grep", "-F", "-q", needle, "main", "--"],
                           capture_output=True)
    assert found.returncode in (0, 1), found.stderr
    return found.returncode == 0


def decisions(rig, wi):
    return state(rig, wi)[0]["exploratory"].get("decisions", [])


def mapped(tmp_path):
    rig, wi = started(tmp_path)
    assert write(rig, wi, {"based_on": 0, "map": MAP}, "map-1")["status"] == "local_committed"
    return rig, wi


def shown(rig, wi):
    response = rig.kernel.inspect(Query(wi), "native")
    return project_page.render(response, as_of="2026-12-06T00:00:00Z", baseline=None)


@pytest.fixture
def decidable(switching):  # noqa: F811  (the imported fixture)
    """The Relay rig's exploratory WI, started with the human's word, with goal map version 1."""
    rig, kernel, host, wi, proc, target = switching
    from tests_rewrite.test_exploratory_wi import message

    def with_policy(handle):
        return replace(host.authenticate(handle), admission_policy=POLICY)

    owner = Kernel(Path(host.policy["database"]), with_policy, writer_id=kernel._writer_id)
    approval = message(host, "decide-start", "可以，开工")
    host.prepare("start_work", {}, target, 1, (), approval, profile="exploratory")
    begun = owner.execute(Command("explore-start", "start_work", {}, target), host.handle)
    assert begun["status"] == "local_committed", begun["error"]
    generation = kernel.inspect(Query(target), host.handle)["work_item"]["generation"]
    data = {"based_on": 0, "map": MAP}
    host.prepare("write_goal_map", data, target, generation, (), None)
    assert owner.execute(Command("explore-map-1", "write_goal_map", data, target), host.handle)[
        "status"] == "local_committed"
    return rig, kernel, host, proc, target


def test_a_human_decide_message_records_the_decision(decidable, monkeypatch, capsys):
    rig, kernel, host, proc, target = decidable
    text = f"/wi decide {target} v1 S2 {S2_DECISION}"
    entry, ref, request = relay_message(rig, text, "decide-1", 1000)
    code_, answer = run(entry, request, proc, capsys, monkeypatch)
    assert code_ == 0 and answer["status"] == "local_committed", answer
    assert answer["request_id"] == "channel." + ref
    current = kernel.inspect(Query(target), host.handle)["result"]["current_observation"]
    [recorded] = current["exploratory"]["decisions"]
    assert (recorded["stone"], recorded["version"], recorded["conclusion"], recorded["human_input_ref"]) == (
        "S2", 1, S2_DECISION, ref)
    assert "quote" not in recorded and text not in json.dumps(current, ensure_ascii=False)
    assert recorded["bound"] == {"stone": MAP["stones"][1], "next_step": MAP["next_steps"][0]}
    # The same message delivered again answers the same request and records nothing new.
    code_, again = run(entry, request, proc, capsys, monkeypatch)
    assert code_ == 0 and again["request_id"] == answer["request_id"]
    assert again["result"]["original_request_result"] == answer["result"]["original_request_result"]
    assert len(kernel.inspect(Query(target), host.handle)["result"]["current_observation"][
        "exploratory"]["decisions"]) == 1


def test_an_agent_cannot_record_a_decision(decidable, tmp_path, monkeypatch, capsys):
    from harness_rewrite import cli
    from tests_rewrite.test_exploratory_wi import message

    rig, kernel, host, proc, target = decidable
    text = f"/wi decide {target} v1 S2 {S2_DECISION}"
    ref = message(host, "decide-agent", text)
    data = {"version": 1, "stone": "S2", "conclusion": S2_DECISION}
    with pytest.raises(Rejected) as refused:  # The MCP tool and the CLI both prepare here.
        host.prepare("record_decision", data, target, 1, (), ref)
    assert refused.value.code == "authority_denied" and "/wi decide WI vN STONE CONCLUSION" in refused.value.reason
    with pytest.raises(Rejected) as refused:
        host.prepare("record_decision", data, target, 1, (), None)
    assert refused.value.code == "authority_denied"
    envelope = tmp_path / "agent-decide.json"
    envelope.write_text(json.dumps({"request_id": "agent-decide", "intent": "record_decision",
                                    "work_item_id": target, "input": data, "human_input_ref": ref}))
    monkeypatch.setattr(cli.sys, "argv", [str(tmp_path / "harness.pyz")])
    capsys.readouterr()
    assert cli.main(["execute", "--input", str(envelope)], _host=host) != 0
    answered = json.loads(capsys.readouterr().out)
    assert answered["error"]["code"] == "authority_denied", answered
    assert "decisions" not in kernel.inspect(Query(target), host.handle)["result"][
        "current_observation"]["exploratory"]


@pytest.mark.parametrize("message,data", [
    ("好，就选 S2", None),
    ("/wi decide {wi} v1 S2 选 S3", None),
    ("/wi decide {wi} v1 S3 " + S2_DECISION, None),
    ("/wi decide wi_20990101_001 v1 S2 " + S2_DECISION, None),
])
def test_the_decision_is_taken_from_the_message_itself(tmp_path, message, data):
    rig, wi = mapped(tmp_path)
    before = git(rig.remote, "rev-parse", "main")
    refused = decide(rig, wi, 1, "S2", S2_DECISION, message=message.format(wi=wi), data=data)
    assert code(refused) == "source_invalid", refused
    assert "/wi decide" in refused["error"]["reason"]
    assert git(rig.remote, "rev-parse", "main") == before
    rig.context = replace(rig.context, source=SourceInput("agent", "native_agent", b"agent"))
    data = {"version": 1, "stone": "S2", "conclusion": S2_DECISION}
    refused = rig.kernel.execute(Command("agent", "record_decision", data, wi), "native")
    assert code(refused) == "source_invalid", refused


@pytest.mark.parametrize("edit", [
    {"stones__S2__text": "Split cost by Agent"}, {"stones__S2__purpose": "survive"},
    {"stones__S2__status": "stood"}, {"stones__S2__round": 3}, {"stones__S2__falsifies": False},
    {"stones__S2__refs": ["Stats/README.md"]}, {"stones__S2__result": "Split works"},
    {"next_steps__S2__text": "Split two weeks"},
])
def test_a_decision_turns_historical_when_its_stone_or_next_step_changes(tmp_path, edit):
    rig, wi = mapped(tmp_path)
    assert decide(rig, wi, 1, "S2", S2_DECISION)["status"] == "local_committed"
    text, page_state = shown(rig, wi)
    assert page_state["decisions"] == {"S2": "已拍定"} and "已拍定" in text
    other = write(rig, wi, {"based_on": 1, "map": changed(stones__S3__status="active")}, "map-2")
    assert other["status"] == "local_committed"
    text, kept = shown(rig, wi)
    assert kept["decisions"] == {"S2": "已拍定"}
    moved = write(rig, wi, {"based_on": 2, "map": changed(stones__S3__status="active", **edit)}, "map-3")
    assert moved["status"] == "local_committed", moved
    text, later = shown(rig, wi)
    assert later["decisions"] == {"S2": "历史"}
    assert "历史拍板" in text and S2_DECISION in text
    v3 = text.split('<details id="map-v3">')[1].split("</details>")[0]
    assert "石头 S2 的拍板（第 1 版）改作历史" in v3
    _, delta = project_page.render(rig.kernel.inspect(Query(wi), "native"),
                                   as_of="2026-12-06T00:00:00Z", baseline=kept)
    assert "拍板 S2：已拍定 → 历史" in delta["changes"]


def test_a_decided_stone_cannot_be_removed(tmp_path):
    rig, wi = mapped(tmp_path)
    assert decide(rig, wi, 1, "S3", "暂不选 S3")["status"] == "local_committed"
    removed = {**MAP, "stones": MAP["stones"][:2], "edges": MAP["edges"][:1], "next_steps": MAP["next_steps"][:1]}
    refused = write(rig, wi, {"based_on": 1, "map": removed}, "remove-s3")
    assert code(refused) == "invalid_input", refused
    assert refused["error"]["reason"] == "stone S3: has a recorded decision and stays on the map"


def test_a_decision_binds_the_version_the_human_saw(tmp_path):
    rig, wi = mapped(tmp_path)
    assert write(rig, wi, {"based_on": 1, "map": changed(next_steps__S2__text="Split two weeks")},
                 "map-2")["status"] == "local_committed"
    refused = decide(rig, wi, 1, "S2", S2_DECISION, "stale-s2")
    assert code(refused) == "domain_conflict", refused
    assert refused["error"]["reason"].startswith("Stone S2 or its next step changed after version 1")
    kept = decide(rig, wi, 1, "S3", "暂不选 S3", "seen-s3")
    assert kept["status"] == "local_committed", kept
    [recorded] = decisions(rig, wi)
    assert recorded["version"] == 1 and recorded["bound"] == {"stone": MAP["stones"][2], "next_step": MAP[
        "next_steps"][1]}
    missing = decide(rig, wi, 9, "S2", S2_DECISION, "missing-version")
    assert code(missing) == "domain_conflict" and "has no version 9" in missing["error"]["reason"]
    unknown = decide(rig, wi, 1, "S9", S2_DECISION, "unknown-stone")
    assert code(unknown) == "invalid_input" and "S9 is not on version 1" in unknown["error"]["reason"]
    for text in ("/wi decide {wi} S2 " + S2_DECISION, "/wi decide {wi} v1 S2", "/wi decide"):
        with pytest.raises(Rejected) as refused:
            channel.parse(text.format(wi=wi))
        assert refused.value.code == "invalid_input" and "vN STONE CONCLUSION" in refused.value.reason


def test_one_message_records_one_decision(tmp_path):
    rig, wi = mapped(tmp_path)
    assert decide(rig, wi, 1, "S2", S2_DECISION, "first")["status"] == "local_committed"
    again = decide(rig, wi, 1, "S2", S2_DECISION, "second")
    assert code(again) == "domain_conflict" and "already recorded" in again["error"]["reason"]
    assert len(decisions(rig, wi)) == 1


def test_decisions_need_started_exploratory_work_with_a_map(tmp_path):
    rig = ledger(tmp_path)
    draft = create(rig)["work_item"]["id"]
    refused = decide(rig, draft, 1, "S2", S2_DECISION, "draft")
    assert code(refused) == "domain_conflict" and "started" in refused["error"]["reason"]
    rig.context = replace(rig.context, source=SourceInput("std", "native_agent", b"standard"))
    light = rig.kernel.execute(Command("std", "create_lightweight", DEFINITION), "native")["work_item"]["id"]
    refused = decide(rig, light, 1, "S2", S2_DECISION, "light")
    assert code(refused) == "domain_conflict" and refused["error"]["reason"] == (
        "Only exploratory work takes decisions on its goal map")
    (tmp_path / "unmapped").mkdir()
    rig2, wi = started(tmp_path / "unmapped")
    refused = decide(rig2, wi, 1, "S2", S2_DECISION, "no-map")
    assert code(refused) == "domain_conflict" and "has no version 1" in refused["error"]["reason"]


def test_help_lists_the_decide_command():
    assert "/wi decide WI vN STONE CONCLUSION" in channel.HELP["commands"]


def test_a_decision_is_recorded_only_in_the_owners_conversation(tmp_path):
    rig, wi = mapped(tmp_path)
    rig.context = replace(rig.context, actor="emi")
    refused = decide(rig, wi, 1, "S2", S2_DECISION, "emi")
    assert code(refused) == "authority_denied" and "producer's conversation" in refused["error"]["reason"]
    assert decisions(rig, wi) == []


def test_the_message_stays_in_private_custody(tmp_path):
    """The shared ledger and the project page keep the decision, its source reference and the
    digest of its original; the whole message stays with the owner-only custodian."""
    import hashlib

    rig, wi = mapped(tmp_path)
    text = f"  /wi decide {wi} v1 S2 {S2_DECISION}  "
    assert decide(rig, wi, 1, "S2", S2_DECISION, message=text)["status"] == "local_committed"
    [recorded] = decisions(rig, wi)
    assert "quote" not in recorded and recorded["conclusion"] == S2_DECISION
    assert recorded["human_input_ref"] == "native-confirmation"
    original = rig.ledger.evidence.read(recorded["source"])
    assert hashlib.sha256(original).hexdigest() == recorded["source"]
    assert json.loads(original)["source"]["message"] == text
    needle = f"/wi decide {wi} v1 S2"
    assert not in_ledger(rig, needle) and in_ledger(rig, S2_DECISION)
    assert needle not in shown(rig, wi)[0]


def test_a_decision_message_names_its_wi(tmp_path):
    """The WI is the one the human wrote: a message without it, or naming another, records nothing."""
    rig, wi = mapped(tmp_path)
    with pytest.raises(Rejected) as refused:
        channel.parse(f"/wi decide v1 S2 {S2_DECISION}")
    assert refused.value.code == "invalid_input"
    assert refused.value.reason.startswith("Expected /wi decide WI vN STONE CONCLUSION")
    for number, text in enumerate((f"/wi decide v1 S2 {S2_DECISION}",
                                   f"/wi decide wi_20990101_001 v1 S2 {S2_DECISION}")):
        refused_ = decide(rig, wi, 1, "S2", S2_DECISION, f"unnamed-{number}", message=text)
        assert code(refused_) == "source_invalid" and "/wi decide" in refused_["error"]["reason"], refused_
    assert decisions(rig, wi) == []


def test_an_older_message_never_decides_after_a_newer_one(tmp_path):
    rig, wi = mapped(tmp_path)
    assert decide(rig, wi, 1, "S2", "选 S2", "newer", observed=2000)["status"] == "local_committed"
    older = decide(rig, wi, 1, "S2", "不选 S2", "older", observed=1000)
    assert code(older) == "domain_conflict", older
    assert older["error"]["reason"].startswith("A decision on S2 from a newer message is already recorded")
    other = decide(rig, wi, 1, "S3", "暂不选 S3", "other-stone", observed=1500)
    assert other["status"] == "local_committed", other
    assert [d["conclusion"] for d in decisions(rig, wi)] == ["选 S2", "暂不选 S3"]


def test_an_older_message_arriving_late_does_not_override_a_newer_decision(decidable, monkeypatch, capsys):
    """Relay may hand the core an older /wi decide after a newer one on the same stone."""
    rig, kernel, host, proc, target = decidable
    entry, old, old_request = relay_message(rig, f"/wi decide {target} v1 S2 不选 S2", "old", 1000)
    _, new, new_request = relay_message(rig, f"/wi decide {target} v1 S2 选 S2", "new", 2000)
    code_, answer = run(entry, new_request, proc, capsys, monkeypatch)
    assert code_ == 0 and answer["status"] == "local_committed", answer
    code_, late = run(entry, old_request, proc, capsys, monkeypatch)
    assert late["status"] == "rejected" and late["error"]["code"] == "domain_conflict", late
    assert late["error"]["reason"].startswith("A decision on S2 from a newer message is already recorded")
    current = kernel.inspect(Query(target), host.handle)["result"]["current_observation"]
    assert [d["conclusion"] for d in current["exploratory"]["decisions"]] == ["选 S2"]


def test_a_decision_sent_before_stop_is_still_recorded(decidable, monkeypatch, capsys):
    """/stop only stops the Agent's turn: a /wi decide the human already sent still records,
    whatever human input arrived after it."""
    rig, kernel, host, proc, target = decidable
    entry, ref, request = relay_message(rig, f"/wi decide {target} v1 S2 {S2_DECISION}", "before-stop", 1000)
    relay_message(rig, "/stop", "stop", 2000)
    relay_message(rig, "先停一下", "after-stop", 3000)
    code_, answer = run(entry, request, proc, capsys, monkeypatch)
    assert code_ == 0 and answer["status"] == "local_committed", answer
    current = kernel.inspect(Query(target), host.handle)["result"]["current_observation"]
    assert [d["conclusion"] for d in current["exploratory"]["decisions"]] == [S2_DECISION]


def test_status_reads_back_the_goal_map_version(decidable, monkeypatch, capsys):
    rig, kernel, host, proc, target = decidable
    entry, ref, request = relay_message(rig, f"/wi status {target}", "status", 3000)
    # A status read answers from the views the Host policy names.
    policy_path = entry.parent / "host-policy.json"
    policy = json.loads(policy_path.read_bytes())
    for name in ("delivery", "views"):
        (proc.parent / name).mkdir(mode=0o700, exist_ok=True)
    policy["views_root"] = str(proc.parent / "views")
    policy_path.write_text(json.dumps(policy))
    code_, answer = run(entry, request, proc, capsys, monkeypatch)
    assert code_ == 0, answer
    assert [m["version"] for m in answer["result"]["current_observation"]["exploratory"]["goal_maps"]] == [1]


@pytest.mark.parametrize("competing", ["rewrite", "remove"])
def test_concurrent_decision_and_map_change_are_decided_again(tmp_path, competing):
    """Two ledger clients: a decision on S2 and a map change to S2 race; the later one
    first conflicts, and the same request retried is decided on the version committed first."""
    rig, wi = mapped(tmp_path)
    other = rig.client(rig.backend(rig.b))
    first_kernel = rig.kernel
    removed = {**MAP, "stones": [MAP["stones"][0], MAP["stones"][2]], "edges": MAP["edges"][1:],
               "next_steps": MAP["next_steps"][1:]}
    change = {"based_on": 1, "map": removed if competing == "remove" else changed(stones__S2__status="sank")}

    def race(stage):
        if stage == "before_push":
            rig.ledger.fault = lambda _: None
            saved, rig.kernel = rig.context, other
            assert write(rig, wi, change, "competing")["status"] == "local_committed"
            rig.kernel, rig.context = first_kernel, saved

    rig.ledger.fault = race
    raced = decide(rig, wi, 1, "S2", S2_DECISION, "original")
    assert code(raced) == "ledger_conflict", raced
    retried = decide(rig, wi, 1, "S2", S2_DECISION, "original")
    assert code(retried) == "domain_conflict", retried
    assert retried["error"]["reason"].startswith("Stone S2 or its next step changed after version 1 (now version 2)")
    assert decisions(rig, wi) == []


def test_a_map_change_racing_a_decision_is_decided_on_it(tmp_path):
    rig, wi = mapped(tmp_path)
    other = rig.client(rig.backend(rig.b))
    first_kernel = rig.kernel
    removed = {**MAP, "stones": [MAP["stones"][0], MAP["stones"][2]], "edges": MAP["edges"][1:],
               "next_steps": MAP["next_steps"][1:]}

    def race(stage):
        if stage == "before_push":
            rig.ledger.fault = lambda _: None
            saved, rig.kernel = rig.context, other
            assert decide(rig, wi, 1, "S2", S2_DECISION, "competing")["status"] == "local_committed"
            rig.kernel, rig.context = first_kernel, saved

    rig.ledger.fault = race
    raced = write(rig, wi, {"based_on": 1, "map": removed}, "original")
    assert code(raced) == "ledger_conflict", raced
    retried = write(rig, wi, {"based_on": 1, "map": removed}, "original")
    assert code(retried) == "invalid_input", retried
    assert retried["error"]["reason"] == "stone S2: has a recorded decision and stays on the map"


def test_a_redelivered_decision_reads_back_its_committed_result(decidable, monkeypatch, capsys):
    """The same message redelivered as the same request answers what was committed, even
    after the stone changed: it is not decided again."""
    rig, kernel, host, proc, target = decidable
    entry, ref, request = relay_message(rig, f"/wi decide {target} v1 S2 {S2_DECISION}", "redelivered", 1000)
    code_, answer = run(entry, request, proc, capsys, monkeypatch)
    assert code_ == 0 and answer["status"] == "local_committed", answer
    generation = kernel.inspect(Query(target), host.handle)["work_item"]["generation"]
    data = {"based_on": 1, "map": changed(stones__S2__status="sank")}
    host.prepare("write_goal_map", data, target, generation, (), None)
    assert kernel.execute(Command("explore-map-2", "write_goal_map", data, target), host.handle)[
        "status"] == "local_committed"
    code_, again = run(entry, request, proc, capsys, monkeypatch)
    assert code_ == 0 and again["status"] == answer["status"], again
    assert again["result"]["original_request_result"] == answer["result"]["original_request_result"]
    current = kernel.inspect(Query(target), host.handle)["result"]["current_observation"]
    assert len(current["exploratory"]["decisions"]) == 1


def second_exploration(kernel, host):
    """Another started exploratory WI of the same Agent (on OA-OTHER) with the same version 1."""
    from tests_rewrite.test_exploratory_wi import EXPLORE, message

    def with_policy(handle):
        return replace(host.authenticate(handle), admission_policy=POLICY)

    owner = Kernel(Path(host.policy["database"]), with_policy, writer_id=kernel._writer_id)
    other = {**EXPLORE, "operating_area": "OA-OTHER"}
    host.prepare("create_draft", other, None, 0, (), None)
    created = owner.execute(Command("explore-b", "create_draft", other), host.handle)
    assert created["status"] == "local_committed", created
    b = created["work_item"]["id"]
    approval = message(host, "decide-start-b", "可以，开工")
    host.prepare("start_work", {}, b, 1, (), approval, profile="exploratory")
    assert owner.execute(Command("explore-b-start", "start_work", {}, b), host.handle)[
        "status"] == "local_committed"
    generation = kernel.inspect(Query(b), host.handle)["work_item"]["generation"]
    data = {"based_on": 0, "map": MAP}
    host.prepare("write_goal_map", data, b, generation, (), None)
    assert owner.execute(Command("explore-b-map-1", "write_goal_map", data, b), host.handle)[
        "status"] == "local_committed"
    return b


def test_a_decision_stays_on_the_wi_its_message_names(decidable, monkeypatch, capsys):
    """#2008 R1 P1 1: a /wi decide naming A records on A even when the conversation is bound to
    B by the time the core runs it, and so does its redelivery."""
    from harness_rewrite import cli

    rig, kernel, host, proc, a = decidable
    b = second_exploration(kernel, host)
    entry, ref, request = relay_message(rig, f"/wi decide {a} v1 S2 {S2_DECISION}", "named-a", 1000)
    monkeypatch.setattr(cli, "bound_work_item", lambda *_args, **_kw: b)
    for _ in range(2):
        code_, answer = run(entry, request, proc, capsys, monkeypatch)
        assert code_ == 0 and answer["status"] == "local_committed", answer
        assert answer["work_item"]["id"] == a
    assert [d["conclusion"] for d in decisions_of(kernel, host, a)] == [S2_DECISION]
    assert decisions_of(kernel, host, b) == []


def decisions_of(kernel, host, wi):
    current = kernel.inspect(Query(wi), host.handle)["result"]["current_observation"]
    return current["exploratory"].get("decisions", [])


def test_a_decision_without_a_wi_is_refused_with_its_usage_on_every_delivery(decidable, monkeypatch, capsys):
    """#2008 R2 P1 1: refused for lacking a WI, the same message stays refused when redelivered
    after the conversation is bound to a WI; nothing is recorded."""
    from harness_rewrite import cli

    rig, kernel, host, proc, target = decidable
    entry, ref, request = relay_message(rig, f"/wi decide v1 S2 {S2_DECISION}", "unnamed", 1000)
    for delivery in range(2):
        if delivery:
            monkeypatch.setattr(cli, "bound_work_item", lambda *_args, **_kw: target)
        # The relay-channel action reads the message first and answers this refusal as its result.
        with pytest.raises(Rejected) as refused:
            run(entry, request, proc, capsys, monkeypatch)
        assert refused.value.code == "invalid_input"
        assert refused.value.reason.startswith("Expected /wi decide WI vN STONE CONCLUSION")
    assert decisions_of(kernel, host, target) == []


def test_a_malformed_decision_keeps_the_kernels_code_and_usage(decidable, monkeypatch, capsys):
    """#2008 R2 P1 2: a /wi decide missing its conclusion answers invalid_input with the usage."""
    rig, kernel, host, proc, target = decidable
    entry, ref, request = relay_message(rig, f"/wi decide {target} v1 S2", "malformed", 1000)
    with pytest.raises(Rejected) as refused:
        run(entry, request, proc, capsys, monkeypatch)
    assert refused.value.code == "invalid_input"
    assert refused.value.reason.startswith("Expected /wi decide WI vN STONE CONCLUSION")
    # There is no separate phase that reads a target for /wi decide.
    entry, ref, request = relay_message(rig, f"/wi decide {target} v1 S2 {S2_DECISION}", "no-pin", 1000)
    with pytest.raises(Rejected, match="Expected switch phase"):
        run(entry, {**request, "phase": "pin"}, proc, capsys, monkeypatch)
    assert decisions_of(kernel, host, target) == []


def test_the_goal_map_guide_says_a_decided_stone_stays():
    from harness_rewrite.guide import GUIDES

    rejections = {r["reason"]: r["fix"] for r in GUIDES["write_goal_map"]["rejections"]}
    fix = rejections["stone <id>: has a recorded decision and stays on the map"]
    assert "/wi decide" in fix and "status" in fix
    # An Agent asking the human for a decision hands over the whole command to send.
    assert "/wi decide <WI> v<N> <STONE> <CONCLUSION>" in GUIDES["write_goal_map"]["purpose"]


def test_a_decision_naming_a_malformed_wi_answers_the_usage_on_every_delivery(decidable, monkeypatch, capsys):
    """#2008 R3 P1: an invalid WI in /wi decide answers the decide usage, first and redelivered;
    other commands keep their own refusal."""
    rig, kernel, host, proc, target = decidable
    entry, ref, request = relay_message(rig, f"/wi decide wi_invalid-id v1 S2 {S2_DECISION}", "bad-wi", 1000)
    for _delivery in range(2):
        with pytest.raises(Rejected) as refused:
            run(entry, request, proc, capsys, monkeypatch)
        assert refused.value.code == "invalid_input"
        assert refused.value.reason.startswith("Expected /wi decide WI vN STONE CONCLUSION")
    assert decisions_of(kernel, host, target) == []
    with pytest.raises(Rejected) as other:
        channel.parse("/wi status wi_invalid-id")
    assert other.value.reason == "Invalid work item identity"
