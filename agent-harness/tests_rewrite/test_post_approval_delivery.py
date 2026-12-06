"""A delivery drawn after verification: verified first, delivered after approval,
and bound to the outputs frozen with the candidate."""

from dataclasses import replace
from pathlib import Path

import pytest

from harness_rewrite.delivery import WORKER_INTENTS
from harness_rewrite.domain import INTENTS
from harness_rewrite.effects import Effects, FileDelivery
from harness_rewrite.model import ArtifactInput
from harness_rewrite.pi_dispatch import PiDispatch
from tests_rewrite.test_review import (
    ARTIFACT, VERIFIER, approve, assign, candidate_id, control, verify,
)
from tests_rewrite.test_workflow import Rig, edge, error, graph, node, original

OTHER = ArtifactInput("repo/other", "version-1", b"another frozen output")
SHAPES = {
    # WI318's shape: the lookback is written by the last node, after verification.
    "verification-delivery": [edge("work", "v"), edge("v", "ship", "accepted")],
    "verification-review-delivery": [
        edge("work", "v"), edge("v", "review", "accepted"), edge("review", "ship", "approve")],
}


def frozen(tmp_path, shape):
    rig = Rig(tmp_path)
    rig.contexts["owner"] = replace(rig.contexts["owner"], allowed_intents=INTENTS)
    rig.contexts["verifier"] = VERIFIER
    nodes = [node("work", outputs=["note", "other"]),
             control("v", "verification", ["accepted"]),
             node("ship", kind="delivery", role="delivery", outputs=["note"])]
    if "review" in shape:
        nodes.append(control("review", "review", ["approve"]))
    rig.adopt(graph(rig, nodes, SHAPES[shape]))
    attempt = original(rig.claim("work"))["attempt_id"]
    original(rig.result(attempt, artifacts={"note": ARTIFACT, "other": OTHER}))
    return rig, candidate_id(rig)


def declare(rig, candidate, artifact=ARTIFACT, *, output="note", target="notes/lookback.md",
            node_id="ship", request=None):
    return rig.send("declare_delivery", {"candidate_id": candidate, "deliveries": [
        {"artifact": artifact.reference(), "target": target, "required": True,
         "node_id": node_id, **({"output": output} if node_id else {})}]}, request=request)


def deliver(rig, tmp_path):
    destination = tmp_path / "destination"
    destination.mkdir(exist_ok=True)

    def worker(artifacts):
        rig.contexts["worker"] = replace(
            rig.contexts["owner"], actor="delivery-worker", session="worker-session",
            allowed_intents=WORKER_INTENTS, effect_kinds=frozenset({"deliver_artifact"}),
            artifacts=artifacts)
        return "worker"

    Effects(rig.kernel, FileDelivery(destination), worker).drain(rig.wi)
    return destination


def content(rig, candidate):
    items = rig.state()["result"]["current_observation"]["candidates"]["items"]
    return next(i for i in items if i["id"] == candidate)["content"]


@pytest.mark.parametrize("shape", sorted(SHAPES))
def test_verification_sees_the_frozen_delivery_and_completion_waits_for_it(tmp_path, shape):
    rig, candidate = frozen(tmp_path, shape)
    # The candidate, and so the verifier's candidate.json, lists what approval
    # releases, bound to the frozen artifact; no delivery has run.
    assert content(rig, candidate)["post_approval_deliveries"] == [{
        "node_id": "ship", "required": True,
        "outputs": [{"name": "note", "artifact": ARTIFACT.reference()}]}]
    assert rig.state()["effects"] == []
    # Verification is not deferred behind the delivery, nor delivery ahead of approval.
    original(verify(rig, candidate, assign(rig, candidate)))
    assert error(declare(rig, candidate)) is None
    effect = rig.state()["effects"][0]["effect_id"]
    refused = rig.send("begin_effect", {"effect_id": effect}, handle="owner")
    assert error(refused) == "authority_denied"
    original(approve(rig, candidate))
    blocked = rig.send("complete", {"candidate_id": candidate})
    assert error(blocked) == "domain_conflict"
    assert blocked["error"]["reason"] == "Required delivery has not been observed"
    destination = deliver(rig, tmp_path)
    assert (destination / "notes/lookback.md").read_bytes() == ARTIFACT.content
    original(rig.send("complete", {"candidate_id": candidate}))
    assert rig.state()["work_item"]["business_progress"] == "completed"


def test_a_delivery_row_must_name_its_frozen_node_output_and_artifact_once(tmp_path):
    rig, candidate = frozen(tmp_path, "verification-delivery")
    wrong_artifact = declare(rig, candidate, OTHER)
    assert error(wrong_artifact) == "source_invalid"
    assert "frozen for it in post_approval_deliveries" in wrong_artifact["error"]["reason"]
    assert error(declare(rig, candidate, OTHER, output="other")) == "invalid_input"
    not_delivery = declare(rig, candidate, node_id="work")
    assert error(not_delivery) == "domain_conflict"
    original(declare(rig, candidate, request="first"))
    # One target per frozen output: another target for the same output is refused.
    again = declare(rig, candidate, target="notes/elsewhere.md")
    assert error(again) == "domain_conflict"
    assert "already has an original obligation" in again["error"]["reason"]


def test_completion_counts_only_deliveries_of_the_frozen_obligation(tmp_path):
    rig, candidate = frozen(tmp_path, "verification-delivery")
    original(verify(rig, candidate, assign(rig, candidate)))
    original(approve(rig, candidate))
    # A free-standing delivery of the same bytes does not stand in for the node's.
    original(declare(rig, candidate, node_id=None, target="copy.md"))
    deliver(rig, tmp_path)
    assert error(rig.send("complete", {"candidate_id": candidate})) == "domain_conflict"
    original(declare(rig, candidate, request="node"))
    deliver(rig, tmp_path)
    original(rig.send("complete", {"candidate_id": candidate}))


def test_completed_owner_still_adds_a_fixed_delivery_without_a_node(tmp_path):
    """The contrast: after completion the owner adds node_id:null deliveries of any
    frozen artifact under the original approval; a graph node row stays refused."""
    rig, candidate = frozen(tmp_path, "verification-delivery")
    original(verify(rig, candidate, assign(rig, candidate)))
    original(approve(rig, candidate))
    original(declare(rig, candidate))
    deliver(rig, tmp_path)
    original(rig.send("complete", {"candidate_id": candidate}))
    original(declare(rig, candidate, OTHER, node_id=None, target="after/other.md"))
    destination = deliver(rig, tmp_path)
    assert (destination / "after/other.md").read_bytes() == OTHER.content
    assert error(declare(rig, candidate, target="after/node.md")) == "domain_conflict"


def test_the_verifier_is_told_to_judge_frozen_deliveries_on_their_artifact():
    from harness_rewrite.pi_dispatch import DELIVERY_SENTENCE

    adapter = PiDispatch(None, {"python": "/python", "delivery_root": "/delivery"}, None, "wi_x", Path("/bundle.pyz"))
    owed = [{"node_id": "ship", "required": True, "outputs": [{"name": None, "artifact": None}]}]
    text = adapter.instructions({"post_approval_deliveries": owed}).decode()
    assert "content.post_approval_deliveries" in text
    assert "do not fail it because the delivery has not run yet" in text
    # Without deliveries (or for a candidate frozen before the list) the bytes
    # are the earlier ones: a legacy dispatch's journal digest still matches.
    earlier = adapter.instructions({})
    assert adapter.instructions({"post_approval_deliveries": []}) == earlier
    assert text.encode().replace(DELIVERY_SENTENCE.encode(), b"") == earlier
    assert b"post_approval_deliveries" not in earlier


def test_a_candidate_frozen_before_the_list_keeps_the_previous_rules():
    from harness_rewrite.delivery import frozen_obligations, obligations_unmet
    state = {"profile": "standard", "effects": {},
             "candidates": {"c": {"content": {"artifacts": []}}}}
    assert frozen_obligations(state, "c") is None and obligations_unmet(state, "c") == []


def worker_for(rig):
    rig.contexts["worker"] = replace(
        rig.contexts["owner"], actor="delivery-worker", session="worker-session",
        allowed_intents=WORKER_INTENTS, effect_kinds=frozenset({"deliver_artifact"}),
        artifacts=())
    return "worker"


def test_an_admitted_delivery_worker_cannot_send_before_approval(tmp_path):
    rig, candidate = frozen(tmp_path, "verification-delivery")
    original(verify(rig, candidate, assign(rig, candidate)))
    original(declare(rig, candidate))
    effect = rig.state()["effects"][0]["effect_id"]
    refused = rig.send("begin_effect", {"effect_id": effect}, handle=worker_for(rig))
    assert error(refused) == "domain_conflict"
    assert refused["error"]["reason"] == "Delivery cannot precede human approval"


def branch_rig(tmp_path):
    rig = Rig(tmp_path)
    rig.contexts["owner"] = replace(rig.contexts["owner"], allowed_intents=INTENTS)
    rig.contexts["verifier"] = VERIFIER
    rig.adopt(graph(rig, [
        node("work", outputs=["note"]),
        control("v", "verification", ["accepted", "rejected"]),
        node("ship", kind="delivery", role="delivery", outputs=["note"]),
    ], [edge("work", "v"), edge("v", "ship", "rejected")]))
    attempt = original(rig.claim("work"))["attempt_id"]
    original(rig.result(attempt, artifacts={"note": ARTIFACT}))
    return rig, candidate_id(rig)


def test_a_delivery_branch_not_taken_is_not_owed_at_completion(tmp_path):
    """verification -> delivery[rejected]: the candidate lists the delivery as
    possible; once verification accepts, the branch is skipped and completion
    owes nothing for it."""
    rig, candidate = branch_rig(tmp_path)
    assert [o["node_id"] for o in content(rig, candidate)["post_approval_deliveries"]] == ["ship"]
    original(verify(rig, candidate, assign(rig, candidate)))
    original(approve(rig, candidate))
    original(rig.send("complete", {"candidate_id": candidate}))
    assert rig.state()["work_item"]["business_progress"] == "completed"


def test_same_bytes_under_different_references_keep_the_binding(tmp_path):
    """Two upstream nodes produce `note` with the same bytes under different
    references: the obligation stays bound to those bytes, and an unrelated
    artifact cannot be delivered as `note`."""
    copy = ArtifactInput("repo/note-copy", "version-2", ARTIFACT.content)
    rig = Rig(tmp_path)
    rig.contexts["owner"] = replace(rig.contexts["owner"], allowed_intents=INTENTS)
    rig.contexts["verifier"] = VERIFIER
    rig.adopt(graph(rig, [
        node("work", outputs=["note", "other"]), node("again", outputs=["note"]),
        control("v", "verification", ["accepted"]),
        node("ship", kind="delivery", role="delivery", outputs=["note"]),
    ], [edge("work", "again"), edge("again", "v"), edge("v", "ship", "accepted")]))
    attempt = original(rig.claim("work"))["attempt_id"]
    original(rig.result(attempt, artifacts={"note": ARTIFACT, "other": OTHER}))
    attempt = original(rig.claim("again"))["attempt_id"]
    original(rig.result(attempt, artifacts={"note": copy}))
    candidate = candidate_id(rig)
    [owed] = content(rig, candidate)["post_approval_deliveries"]
    # The first in node order (`work` before `again`), not in node ID order.
    assert owed["outputs"][0]["artifact"] == ARTIFACT.reference()
    assert error(declare(rig, candidate, OTHER)) == "source_invalid"
    original(declare(rig, candidate, copy))


@pytest.mark.parametrize("bad", [{}, None, [], "row"])
def test_a_malformed_row_after_a_valid_one_is_invalid_input(tmp_path, bad):
    rig, candidate = frozen(tmp_path, "verification-delivery")
    valid = {"artifact": ARTIFACT.reference(), "target": "notes/lookback.md", "required": True,
             "node_id": "ship", "output": "note"}
    refused = rig.send("declare_delivery", {"candidate_id": candidate, "deliveries": [valid, bad]})
    assert error(refused) == "invalid_input"
    assert rig.state()["effects"] == []


def test_a_delivery_declared_on_a_branch_later_skipped_is_settled_not_owed(tmp_path):
    """The required delivery of `ship` is declared before verification; the
    verdict skips that branch. Completion and progress no longer wait for the
    effect, and the delivery worker cancels it without sending."""
    rig, candidate = branch_rig(tmp_path)
    original(declare(rig, candidate))
    [effect] = rig.state()["effects"]
    original(verify(rig, candidate, assign(rig, candidate)))
    original(approve(rig, candidate))
    destination = deliver(rig, tmp_path)
    settled = next(e for e in rig.state()["effects"] if e["effect_id"] == effect["effect_id"])
    assert settled["status"] == "cancelled" and settled["attempts"] == []
    assert not (destination / "notes/lookback.md").exists()
    original(rig.send("complete", {"candidate_id": candidate}))
    assert rig.state()["work_item"]["business_progress"] == "completed"


def test_completion_does_not_wait_for_the_skipped_branch_s_worker(tmp_path):
    """complete before any worker ran: the skipped, never-begun delivery is
    cancelled in the same decision, so nothing is left unsettled for the worker
    or for workspace retirement."""
    rig, candidate = branch_rig(tmp_path)
    original(declare(rig, candidate))
    [effect] = rig.state()["effects"]
    original(verify(rig, candidate, assign(rig, candidate)))
    original(approve(rig, candidate))
    original(rig.send("complete", {"candidate_id": candidate}))
    settled = next(e for e in rig.state()["effects"] if e["effect_id"] == effect["effect_id"])
    assert settled["status"] == "cancelled" and settled["attempts"] == []
    deliver(rig, tmp_path)  # The worker finds nothing to do.
    observed = rig.state()
    assert observed["work_item"]["business_progress"] == "completed"
    from harness_rewrite import delivery
    with rig.kernel._connection(write=False, work_item_id=rig.wi) as conn:
        facts = rig.kernel._replay(conn, "team", rig.wi)[0]
    assert delivery.public_obligations(facts)["unsettled"] == 0
    assert (observed["next_action"] or {}).get("reason") != "completed_work_delivery_pending"


def test_a_skipped_delivery_is_settled_only_after_the_approval_a_send_needs(tmp_path):
    """begin_effect keeps its order: approval is checked before a skipped,
    never-begun delivery is cancelled, and the node's readiness after that."""
    rig, candidate = branch_rig(tmp_path)
    original(declare(rig, candidate))
    [effect] = rig.state()["effects"]
    original(verify(rig, candidate, assign(rig, candidate)))
    refused = rig.send("begin_effect", {"effect_id": effect["effect_id"]}, handle=worker_for(rig))
    assert refused["error"]["reason"] == "Delivery cannot precede human approval"
    assert rig.state()["effects"][0]["status"] == "requested"
    original(approve(rig, candidate))
    settled = rig.send("begin_effect", {"effect_id": effect["effect_id"]}, handle=worker_for(rig))
    assert original(settled)["suppressed"] is True
    assert rig.state()["effects"][0]["status"] == "cancelled"
