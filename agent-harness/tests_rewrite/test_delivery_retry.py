"""A failed delivery of the approved candidate is reopened by its owner and
retried under the same effect ID; the failed attempt no longer decides it."""

from dataclasses import replace

import pytest

from harness_rewrite.delivery import reopen_refusal
from harness_rewrite.effects import Effects
from harness_rewrite.model import Command
from tests_rewrite.test_delivery import ready as delivery_fixture
from tests_rewrite.test_native_host import native as native  # noqa: F401 (fixture)
from tests_rewrite.test_review import ARTIFACT
from tests_rewrite.test_workflow import error, original

ready = delivery_fixture


class Scripted:
    """Answers each send and readback from a script, recording what it was asked."""

    def __init__(self, sends, readbacks):
        self.sends, self.readbacks, self.calls = list(sends), list(readbacks), []

    def apply(self, effect, content):
        self.calls.append(("apply", effect["effect_id"]))
        return self.sends.pop(0)

    def readback(self, effect):
        self.calls.append(("readback", effect["attempts"][-1]["id"]))
        return self.readbacks.pop(0)


def effect(rig, effect_id):
    return next(e for e in rig.state()["effects"] if e["effect_id"] == effect_id)


def observe(rig, worker, effect_id, attempt, outcome):
    data = {"effect_id": effect_id, "attempt_id": attempt, "outcome": outcome,
            "details": {"reason": "late readback"}}
    from harness_rewrite.model import ArtifactInput, digest, encoded
    proof = ArtifactInput("observations/" + effect_id, digest(data), encoded(data))
    return rig.kernel.execute(
        Command("late." + digest(data), "observe_effect", {**data, "evidence": [proof.reference()]},
                rig.wi), worker((proof,)))


def test_failed_delivery_is_retried_under_the_same_effect_and_completes(ready):
    rig, candidate, effect_id, _, worker = ready
    adapter = Scripted(
        sends=[("failure", {"reason": "destination_conflict"}),
               ("unknown", {"reason": "send_result_unavailable"})],
        readbacks=[("success", {"reason": "exact_bytes_observed"})])
    Effects(rig.kernel, adapter, worker).drain(rig.wi)
    failed = effect(rig, effect_id)
    assert failed["status"] == "observed_failure" and len(failed["attempts"]) == 1
    first = failed["attempts"][0]["id"]
    assert error(rig.send("complete", {"candidate_id": candidate})) == "domain_conflict"

    original(rig.send("retry_effect", {"effect_id": effect_id, "reason": "Conflict removed"}))
    reopened = effect(rig, effect_id)
    assert reopened["status"] == "retry_requested"
    again = rig.send("retry_effect", {"effect_id": effect_id, "reason": "Once more"})
    assert error(again) == "domain_conflict"
    assert "already reopened and waits for its new attempt" in again["error"]["reason"]
    assert reopened["retry"]["attempts_remaining"] == 8
    # A late readback of the failed attempt is kept, and decides nothing.
    late = observe(rig, worker, effect_id, first, "failure")
    assert original(late)["status"] == "retry_requested"
    assert effect(rig, effect_id)["status"] == "retry_requested"

    Effects(rig.kernel, adapter, worker).drain(rig.wi)  # Second attempt: send unknown.
    second = effect(rig, effect_id)
    assert second["status"] == "unknown" and len(second["attempts"]) == 2
    assert second["attempts"][1]["id"] != first
    # The old attempt can no longer be observed at all.
    assert error(observe(rig, worker, effect_id, first, "success")) == "authority_denied"
    Effects(rig.kernel, adapter, worker).drain(rig.wi)  # Read back: success.
    assert effect(rig, effect_id)["status"] == "observed_success"
    # Two sends of the same effect; only the second attempt is read back.
    assert adapter.calls == [("apply", effect_id), ("apply", effect_id),
                             ("readback", second["attempts"][1]["id"])]
    original(rig.send("complete", {"candidate_id": candidate}))
    assert rig.state()["work_item"]["business_progress"] == "completed"


def test_only_the_owner_reopens_a_failed_delivery_and_only_while_it_is_governed(ready):
    rig, _, effect_id, _, worker = ready
    adapter = Scripted(sends=[("failure", {"reason": "destination_conflict"})], readbacks=[])
    Effects(rig.kernel, adapter, worker).drain(rig.wi)
    rig.contexts["other"] = replace(rig.contexts["owner"], actor="other")
    assert error(rig.send("retry_effect", {"effect_id": effect_id, "reason": "x"},
                          handle="other")) == "authority_denied"
    state = {"status": "active", "active_candidate": "c", "generation": 1, "profile": "standard",
             "candidates": {"c": {"verification": {"verdict": "accepted"}, "waiver": None,
                                  "review": {"decision": "approve"}}}}
    failed = {"effect_kind": "deliver_artifact", "status": "observed_failure",
              "candidate_id": "c", "generation": 1, "node_id": None}
    stale = "Obsolete/terminal work cannot send a new effect"
    assert reopen_refusal(state, failed) is None
    assert reopen_refusal({**state, "generation": 2}, failed) == stale
    assert reopen_refusal({**state, "active_candidate": "d"}, failed) == stale
    unapproved = {"c": {**state["candidates"]["c"], "review": {"decision": "changes_requested"}}}
    assert reopen_refusal({**state, "candidates": unapproved}, failed) == (
        "Delivery cannot precede human approval")
    # Completed work: a delivery without a graph node of the last candidate and generation.
    done = {**state, "status": "completed"}
    assert reopen_refusal(done, failed) is None
    assert reopen_refusal({**done, "generation": 2}, failed) == stale
    assert reopen_refusal({**done, "active_candidate": "d"}, failed) == stale


def test_completed_owner_retries_a_failed_terminal_delivery(ready):
    rig, candidate, _, destination, worker = ready
    from harness_rewrite.effects import FileDelivery
    Effects(rig.kernel, FileDelivery(destination), worker).drain(rig.wi)
    original(rig.send("complete", {"candidate_id": candidate}))
    (destination / "late.txt").write_text("a human file in the way")
    extra = original(rig.send("declare_delivery", {"candidate_id": candidate, "deliveries": [
        {"artifact": ARTIFACT.reference(), "target": "late.txt", "required": True,
         "node_id": None}]}))["effect_ids"][0]
    Effects(rig.kernel, FileDelivery(destination), worker).drain(rig.wi)
    assert effect(rig, extra)["status"] == "observed_failure"
    (destination / "late.txt").unlink()
    original(rig.send("retry_effect", {"effect_id": extra, "reason": "Human file moved away"}))
    Effects(rig.kernel, FileDelivery(destination), worker).drain(rig.wi)
    assert effect(rig, extra)["status"] == "observed_success"
    assert (destination / "late.txt").read_bytes() == ARTIFACT.content


def test_a_failed_delivery_from_an_older_generation_is_not_reopened(ready):
    """An optional delivery without a node fails, the execution generation
    changes and the work completes: begin_effect would refuse the old effect, so
    retry_effect refuses it before writing anything."""
    from harness_rewrite.effects import FileDelivery
    from tests_rewrite.test_workspaces import take_over

    rig, candidate, _, destination, worker = ready
    (destination / "extra.txt").write_text("a human file in the way")
    extra = original(rig.send("declare_delivery", {"candidate_id": candidate, "deliveries": [
        {"artifact": ARTIFACT.reference(), "target": "extra.txt", "required": False,
         "node_id": None}]}))["effect_ids"][0]
    Effects(rig.kernel, FileDelivery(destination), worker).drain(rig.wi)
    assert effect(rig, extra)["status"] == "observed_failure"
    from harness_rewrite.domain import INTENTS as ALL

    rig.contexts["owner"] = replace(rig.contexts["owner"], allowed_intents=ALL)
    take_over(rig)
    original(rig.send("complete", {"candidate_id": candidate}))
    (destination / "extra.txt").unlink()
    before = rig.state()["work_item"]["local_revision"]
    refused = rig.send("retry_effect", {"effect_id": extra, "reason": "Human file moved away"})
    assert error(refused) == "domain_conflict"
    assert "Obsolete/terminal work cannot send a new effect" in refused["error"]["reason"]
    assert effect(rig, extra)["status"] == "observed_failure"
    assert rig.state()["work_item"]["local_revision"] == before


def test_a_reopened_delivery_is_sent_ahead_of_failures_that_keep_failing(ready):
    """Nine deliveries fail; only the last one's conflict is cleared and reopened.
    Readbacks of the eight that still fail must not use up the default batch."""
    from harness_rewrite.effects import FileDelivery

    rig, candidate, ship, destination, worker = ready
    (destination / "result.txt").write_text("in the way")
    extras = original(rig.send("declare_delivery", {"candidate_id": candidate, "deliveries": [
        {"artifact": ARTIFACT.reference(), "target": f"extra-{n}.txt", "required": False,
         "node_id": None} for n in range(8)]}))["effect_ids"]
    for n in range(8):
        (destination / f"extra-{n}.txt").write_text("in the way")
    # One wide batch sends all nine; the default batch below is narrower.
    Effects(rig.kernel, FileDelivery(destination), worker).drain(rig.wi, budget=16)
    assert {effect(rig, e)["status"] for e in [ship, *extras]} == {"observed_failure"}
    last = extras[-1]
    (destination / "extra-7.txt").unlink()
    original(rig.send("retry_effect", {"effect_id": last, "reason": "Conflict removed"}))
    Effects(rig.kernel, FileDelivery(destination), worker).drain(rig.wi)
    assert (destination / "extra-7.txt").read_bytes() == ARTIFACT.content
    assert effect(rig, last)["status"] == "observed_success"


@pytest.mark.parametrize("mode", ["automatic", "manual"])
def test_the_producer_sends_a_reopened_delivery_after_retry_or_on_resume(
        native, tmp_path, monkeypatch, capsys, mode):
    """The account effect service never sends deliveries; the producer does:
    its automatic drain after `retry_effect`, or `resume` in manual mode."""
    import json
    from pathlib import Path

    from harness_rewrite import cli
    from harness_rewrite.model import ArtifactInput
    from harness_rewrite.native_host import NativeHost

    file, proc, _, _ = native
    data = json.loads(file.read_text())
    for name in ["delivery", "dispatch", "views"]:
        (tmp_path / name).mkdir()
    data.update(database=str(tmp_path / "facts.sqlite"), delivery_root=str(tmp_path / "delivery"),
                dispatch_root=str(tmp_path / "dispatch"), views_root=str(tmp_path / "views"),
                execution={"mode": mode, "batch_budget": 8})
    file.write_text(json.dumps(data))
    monkeypatch.setattr(cli, "NativeHost", lambda _: NativeHost(file, proc=proc, pid=101))
    monkeypatch.setattr(cli.sys, "argv", [str(Path(__file__).resolve())])
    command = tmp_path / "command.json"

    def run(args):
        code = cli.main(args)
        response = json.loads(capsys.readouterr().out)
        assert code == 0, response
        return response

    def send(intent, payload, wi=None, files=None):
        command.write_text(json.dumps({"intent": intent, "input": payload, "work_item_id": wi,
                                       "files": files or {}}))
        return run(["execute", "--input", str(command)])

    wi = send("create_lightweight", {
        "summary": "Fixture work for tests.", "why": "Reopened delivery", "what": "Deliver bytes",
        "acceptance": ["Delivered bytes"], "resources": ["repo"]})["work_item"]["id"]
    send("start_work", {}, wi)
    artifact = Path(data["profiles"][0]["artifact_roots"][0]) / "result.txt"
    artifact.write_bytes(b"Delivered bytes\n")
    ref = ArtifactInput("repo/report", "v1", artifact.read_bytes()).reference()
    send("record_work", {"summary": "Result", "resources": ["repo"], "artifacts": [{"file": "report"}]},
         wi, {"report": {"path": str(artifact), "logical": "repo/report", "version": "v1"}})
    target = tmp_path / "delivery" / "result.txt"
    target.write_bytes(b"a human file in the way\n")
    declared = send("declare_delivery", {"candidate_id": None, "deliveries": [
        {"artifact": ref, "target": "result.txt", "required": True, "node_id": None}]}, wi)
    [effect_id] = declared["result"]["original_request_result"]["effect_ids"]
    if mode == "manual":
        run(["resume", "--wi", wi])

    def status():
        observed = run(["inspect", "--wi", wi])
        return next(e["status"] for e in observed["effects"] if e["effect_id"] == effect_id)

    assert status() == "observed_failure"
    target.unlink()
    retried = send("retry_effect", {"effect_id": effect_id, "reason": "Human file moved away"}, wi)
    if mode == "manual":
        assert not target.exists() and status() == "retry_requested"
        retried = run(["resume", "--wi", wi])
    assert len(retried["effect_progress"]) == 1
    assert target.read_bytes() == b"Delivered bytes\n"
    assert status() == "observed_success"


@pytest.mark.parametrize("optional, budget", [(8, 8), (1, 1)])
def test_a_failed_required_delivery_is_still_read_back_ahead_of_unknown_optional_ones(
        ready, optional, budget):
    """The required delivery fails on a conflict; optional deliveries whose
    target is a directory stay unknown. Once the right bytes are in place, the
    required delivery's readback is not starved by the optional readbacks."""
    from harness_rewrite.effects import FileDelivery

    rig, candidate, ship, destination, worker = ready
    (destination / "result.txt").write_text("in the way")
    extras = original(rig.send("declare_delivery", {"candidate_id": candidate, "deliveries": [
        {"artifact": ARTIFACT.reference(), "target": f"dir-{n}", "required": False,
         "node_id": None} for n in range(optional)]}))["effect_ids"]
    for n in range(optional):
        (destination / f"dir-{n}").mkdir()
    # One wide batch sends everything, so every optional delivery is unknown.
    Effects(rig.kernel, FileDelivery(destination), worker).drain(rig.wi, budget=16)
    assert effect(rig, ship)["status"] == "observed_failure"
    assert {effect(rig, e)["status"] for e in extras} == {"unknown"}
    (destination / "result.txt").write_bytes(ARTIFACT.content)
    for _ in range(3):
        Effects(rig.kernel, FileDelivery(destination), worker).drain(rig.wi, budget=budget)
    assert effect(rig, ship)["status"] == "observed_success"
    original(rig.send("complete", {"candidate_id": candidate}))


@pytest.mark.parametrize("stale", [1, 8])
def test_reopened_deliveries_of_an_older_generation_never_take_the_batch(ready, stale):
    """Optional deliveries fail, are reopened, and the execution generation
    changes before the next batch; the work completes and a required delivery
    of the current generation is declared. The stale reopened deliveries can
    never begin again: they must not fill a batch of the same size, and the
    owner's human-approved cancel_effect settles them, keeping their attempts."""
    from harness_rewrite.domain import INTENTS as ALL
    from harness_rewrite.effects import FileDelivery
    from tests_rewrite.test_workspaces import take_over

    rig, candidate, ship, destination, worker = ready
    extras = original(rig.send("declare_delivery", {"candidate_id": candidate, "deliveries": [
        {"artifact": ARTIFACT.reference(), "target": f"extra-{n}.txt", "required": False,
         "node_id": None} for n in range(stale)]}))["effect_ids"]
    for n in range(stale):
        (destination / f"extra-{n}.txt").write_text("in the way")
    Effects(rig.kernel, FileDelivery(destination), worker).drain(rig.wi, budget=16)
    assert effect(rig, ship)["status"] == "observed_success"
    for n, extra in enumerate(extras):
        assert effect(rig, extra)["status"] == "observed_failure"
        (destination / f"extra-{n}.txt").unlink()
        original(rig.send("retry_effect", {"effect_id": extra, "reason": "Conflict removed"}))
    rig.contexts["owner"] = replace(rig.contexts["owner"], allowed_intents=ALL)
    take_over(rig)
    original(rig.send("complete", {"candidate_id": candidate}))
    late = original(rig.send("declare_delivery", {"candidate_id": candidate, "deliveries": [
        {"artifact": ARTIFACT.reference(), "target": "late.txt", "required": True,
         "node_id": None}]}))["effect_ids"][0]
    Effects(rig.kernel, FileDelivery(destination), worker).drain(rig.wi, budget=stale)
    assert (destination / "late.txt").read_bytes() == ARTIFACT.content
    assert effect(rig, late)["status"] == "observed_success"
    for extra in extras:
        reopened = effect(rig, extra)
        assert reopened["status"] == "retry_requested" and reopened["startable"] is False
        original(rig.approve("cancel_effect", {"effect_id": extra, "reason": "Superseded"},
                             actor=rig.contexts["owner"]))
        settled = effect(rig, extra)
        assert settled["status"] == "cancelled" and len(settled["attempts"]) == 1
        assert settled["observations"][0]["outcome"] == "failure"
    assert not any((destination / f"extra-{n}.txt").exists() for n in range(stale))
