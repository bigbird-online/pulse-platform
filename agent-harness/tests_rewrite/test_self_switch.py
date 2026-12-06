"""An Agent's own /wi switch: the holder asks, the Host-attested target session continues."""

from __future__ import annotations

from dataclasses import replace

import pytest

from harness_rewrite import Command, Kernel, Query, SourceInput
from harness_rewrite.model import digest
from tests_rewrite.test_kernel import INPUT, OTHER, OWNER, Host, checkpoint, code, start

EXTRA = {"request_switch", "continue_here", "create_child", "start_work"}


def create(kernel, request, *, draft=False, handle="create", owner="producer"):
    intent = "create_draft" if draft else "create_lightweight"
    result = kernel.execute(Command(request, intent, {**INPUT, "owner": owner}), handle)
    assert result["status"] == "local_committed", result
    return result["work_item"]["id"]


@pytest.fixture
def rig(tmp_path):
    host = Host()
    for name in ("owner", "other"):
        host.contexts[name] = replace(
            host.contexts[name], allowed_intents=host.contexts[name].allowed_intents | EXTRA
        )
    host.contexts["sibling"] = replace(host.contexts["owner"], session="private-session-sibling")
    kernel = Kernel(tmp_path / "facts.sqlite", host.authenticate)
    wi = start(kernel)
    # The same Agent's other root WI, held by its sibling session.
    other = create(kernel, "create-other")
    assert kernel.execute(Command("start-other", "start_work", {}, other), "sibling")["status"] == (
        "local_committed"
    )
    return kernel, host, wi, other


def ask(kernel, wi, target, handle="owner", request="ask"):
    data = {"target": target, "summary": "Review returned; continue the other WI"}
    return kernel.execute(Command(request, "request_switch", data, wi), handle)


def test_holder_may_request_a_switch_and_nothing_moves(rig):
    kernel, _, wi, other = rig
    assert kernel.execute(checkpoint(wi), "owner")["status"] == "local_committed"
    asked = ask(kernel, wi, other)
    assert asked["status"] == "local_committed", asked
    request = asked["result"]["original_request_result"]["switch_request"]
    assert request["source"] == OWNER.principal() and request["target"] == other
    assert kernel.inspect(Query(other), "owner")["work_item"]["generation"] == 1
    # The left WI stays held here; the request records nothing after the checkpoint.
    assert kernel.execute(checkpoint(wi, "after"), "owner")["status"] == "local_committed"


def test_request_needs_the_own_checkpoint_last_the_holder_and_the_same_agent(rig):
    kernel, _, wi, other = rig
    assert code(ask(kernel, wi, other, request="none")) == "domain_conflict"
    assert kernel.execute(checkpoint(wi, "sibling-note"), "sibling")["status"] == "local_committed"
    refused = ask(kernel, wi, other, request="sibling-frontier")
    assert code(refused) == "domain_conflict" and "request_switch" in refused["error"]["reason"]
    assert kernel.execute(checkpoint(wi), "owner")["status"] == "local_committed"
    assert code(ask(kernel, wi, other, "other", "thief")) == "authority_denied"
    assert code(ask(kernel, wi, other, "sibling", "sibling-ask")) == "authority_denied"
    assert ask(kernel, wi, other, request="ready")["status"] == "local_committed"


def test_this_wi_or_its_child_needs_no_switch_and_no_checkpoint(rig):
    kernel, host, wi, _ = rig
    host.contexts["owner"] = replace(
        host.contexts["owner"], source=SourceInput("child", "native_agent", b"Create child")
    )
    child_input = {k: v for k, v in INPUT.items() if k != "owner"} | {"parent": wi}
    created = kernel.execute(Command("child", "create_child", child_input), "owner")
    child = created["result"]["original_request_result"]["work_item_id"]
    host.contexts["owner"] = replace(host.contexts["owner"], source=None)
    for target, words in ((child, "子 WI"), (wi, "就是本会话")):
        answer = ask(kernel, wi, target, request="ask-" + target)
        assert answer["status"] == "local_committed", answer
        result = answer["result"]["original_request_result"]
        assert "switch_request" not in result and words in result["no_switch"]
    # A child names its parent's holder; the request is made on the parent.
    assert code(ask(kernel, child, wi, request="on-child")) == "domain_conflict"


def test_targets_that_cannot_take_the_conversation_are_refused(rig):
    kernel, host, wi, other = rig
    assert kernel.execute(checkpoint(wi), "owner")["status"] == "local_committed"
    assert "does not exist" in ask(kernel, wi, "wi_20990101_404", request="missing")["error"]["reason"]
    foreign = create(kernel, "own-draft", draft=True)  # The owner's draft is enterable.
    assert ask(kernel, wi, foreign, request="draft")["status"] == "local_committed"
    host.contexts["create-other"] = replace(host.contexts["create"], actor="collaborator")
    theirs = create(kernel, "theirs", handle="create-other", owner="collaborator")
    assert code(ask(kernel, wi, theirs, request="their-draft")) == "authority_denied"
    assert kernel.execute(Command("their-start", "start_work", {}, theirs), "other")["status"] == (
        "local_committed"
    )
    assert code(ask(kernel, wi, theirs, request="their-active")) == "authority_denied"
    parked = {"reason": "parked"}
    host.contexts["human"] = replace(host.contexts["sibling"], source=SourceInput(
        "human-stop", "native_human", b"/wi stop", "stop",
        digest({"intent": "stop", "work_item_id": other, "input": parked})))
    stopped = kernel.execute(Command("stop", "stop", parked, other), "human")
    assert stopped["status"] == "local_committed", stopped
    assert "only active work" in ask(kernel, wi, other, request="stopped")["error"]["reason"]


def test_continue_here_accepts_the_host_attested_switch_of_the_same_agent_only(rig):
    kernel, host, wi, other = rig
    assert kernel.execute(checkpoint(wi), "owner")["status"] == "local_committed"
    assert ask(kernel, wi, other)["status"] == "local_committed"
    proof = {"source": OWNER.principal(), "source_wi": wi, "request_id": "ask", "target": other}
    fresh = replace(host.contexts["owner"], session="private-session-fresh")
    enter = Command("enter", "continue_here", {"reason": "Agent switch"}, other)
    host.contexts["plain"] = fresh
    assert code(kernel.execute(enter, "plain")) == "source_invalid"  # No human, no attested switch.
    host.contexts["elsewhere"] = replace(fresh, session_switch={**proof, "target": wi})
    assert code(kernel.execute(Command("e2", "continue_here", {"reason": "x"}, other), "elsewhere")) == (
        "authority_denied"
    )
    host.contexts["thief"] = replace(OTHER, allowed_intents=fresh.allowed_intents, session_switch=proof)
    assert code(kernel.execute(Command("e3", "continue_here", {"reason": "x"}, other), "thief")) == (
        "authority_denied"
    )
    host.contexts["fresh"] = replace(fresh, session_switch=proof)
    entered = kernel.execute(Command("e4", "continue_here", {"reason": "Agent switch"}, other), "fresh")
    assert entered["status"] == "local_committed", entered
    assert entered["work_item"]["generation"] == 2
    # The left WI is still held by the session that asked.
    assert kernel.execute(checkpoint(wi, "back"), "owner")["status"] == "local_committed"


def test_an_entered_switch_ends_the_asking_session_for_its_pull_request_results(rig):
    # The inbox reads the same journal facts the switch writes: the asking
    # session's request on the left WI and the target's continue_here entry.
    from harness_rewrite import collaboration_inbox
    from harness_rewrite.kernel import Kernel

    kernel, host, wi, other = rig
    assert kernel.execute(checkpoint(wi), "owner")["status"] == "local_committed"

    def ended():
        with kernel._connection(write=False, collection="list") as conn:
            index = {w: collaboration_inbox.handoffs(Kernel._replay(conn, OWNER.namespace, w)[3])
                     for w in (wi, other)}
        return collaboration_inbox.session_ended(index, [wi], OWNER.principal(), "2000-01-01T00:00:00Z")

    assert ask(kernel, wi, other)["status"] == "local_committed"
    assert ended() is False  # Asked only: the Host has not moved the conversation.
    proof = {"source": OWNER.principal(), "source_wi": wi, "request_id": "ask", "target": other}
    host.contexts["fresh"] = replace(host.contexts["owner"], session="private-session-fresh",
                                     session_switch=proof)
    entered = kernel.execute(Command("e4", "continue_here", {"reason": "Agent switch"}, other), "fresh")
    assert entered["status"] == "local_committed", entered
    assert ended() is True


def test_a_switch_entered_without_an_event_ends_the_session_once_another_holds_its_wi(rig):
    # Entering a target the resumed session already holds commits no event; the
    # left WI later held by another session is the kernel's record instead.
    from harness_rewrite import collaboration_inbox
    from harness_rewrite.kernel import Kernel

    kernel, host, wi, other = rig
    assert kernel.execute(checkpoint(wi), "owner")["status"] == "local_committed"
    assert ask(kernel, wi, other)["status"] == "local_committed"
    proof = {"source": OWNER.principal(), "source_wi": wi, "request_id": "ask", "target": other}
    host.contexts["resumed"] = replace(host.contexts["sibling"], session_switch=proof)
    entered = kernel.execute(Command("e5", "continue_here", {"reason": "Agent switch"}, other), "resumed")
    assert entered["status"] == "local_committed", entered

    def ended():
        with kernel._connection(write=False, collection="list") as conn:
            index = {w: collaboration_inbox.handoffs(Kernel._replay(conn, OWNER.namespace, w)[3])
                     for w in (wi, other)}
            holder = Kernel._replay(conn, OWNER.namespace, wi)[0]["holder"]
        return collaboration_inbox.session_ended(index, [wi], OWNER.principal(),
                                                 "2000-01-01T00:00:00Z", holder=holder)

    assert ended() is False  # The left WI is still parked with the asking session.
    moved = {"reason": "continue here"}
    host.contexts["human"] = replace(host.contexts["sibling"], source=SourceInput(
        "human-continue", "native_human", b"/wi continue", "continue_here",
        digest({"intent": "continue_here", "work_item_id": wi, "input": moved})))
    taken = kernel.execute(Command("take", "continue_here", moved, wi), "human")
    assert taken["status"] == "local_committed", taken
    assert ended() is True


def test_a_target_no_session_holds_names_reinit_which_the_kernel_accepts_and_not_continue(rig):
    from harness_rewrite import control, self_switch
    from harness_rewrite.guide import GUIDES
    from harness_rewrite.model import HostContext, Rejected

    kernel, host, wi, _ = rig
    owner: HostContext = host.contexts["owner"]
    # Active work no session holds: an imported historical execution (production_history).
    found = {"status": "active", "holder": None, "parent": None, "generation": 1,
             "definition": {"owner": owner.actor}, "profile": "lightweight", "graph": None}
    refused = self_switch.refusal(found, wi, owner)
    assert refused is not None and f"/wi reinit {wi} REASON (assume_control)" in refused.reason
    assert "/wi continue" not in refused.reason
    [fix] = [r["fix"] for r in GUIDES["request_switch"]["rejections"] if r["reason"] == "No session holds"]
    assert "/wi reinit <target> REASON (assume_control)" in fix
    for intent in ("continue_here", "assume_control"):
        data = {"reason": "The human takes it here"}
        context = replace(owner, source=SourceInput("human", "native_human", b"/wi reinit", intent,
                                                    digest({"intent": intent, "work_item_id": wi, "input": data})))
        if intent == "continue_here":
            with pytest.raises(Rejected, match="Only active work held by a session can continue here"):
                control.decide(found, intent, data, context, "op", wi)
        else:
            decision = control.decide(found, intent, data, context, "op", wi)
            assert decision.events[0]["kind"] == "HumanControlAssumed"
