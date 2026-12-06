"""AH-088 / A-41: Agent recipients across surfaces through the kernel."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json

import pytest

from harness_rewrite import Command, Kernel, Query, collaboration
from tests_rewrite.test_collaboration import rig as collaboration_rig, respond, rolled_over
from tests_rewrite.test_review import PROOF
from tests_rewrite.test_workflow import DEFINITION, graph, node, original, error

rig = collaboration_rig
AGENT = {"actor": "hestia"}


@pytest.fixture
def cross(rig):
    base = rig.contexts["helper"]
    rig.contexts["interactive"] = replace(
        base, actor="hestia", session="hestia-interactive", surface="ownermac"
    )
    rig.contexts["unattended"] = replace(
        base, actor="hestia", session="hestia-unattended", surface="ownermac"
    )
    rig.contexts["unattended-proof"] = replace(
        rig.contexts["unattended"], artifacts=(PROOF,)
    )
    rig.contexts["interactive-proof"] = replace(
        rig.contexts["interactive"], artifacts=(PROOF,)
    )
    return rig


def offer(r, kind="request", principal=None, resources=("repo",), main_only=False):
    return r.send(
        "offer_collaboration",
        {
            "kind": kind,
            "recipients": [
                {"principal": principal or AGENT, "resources": list(resources)}
            ],
            "purpose": "Read the living-room temperature",
            "required": True,
            "main_only": main_only,
        },
    )


def journal(r):
    with r.kernel._connection(write=False, work_item_id=r.wi) as conn:
        state, _, _, history = r.kernel._replay(conn, "team", r.wi)
    responded = [
        e["payload"]
        for entry in history
        for e in entry["events"]
        if e["kind"] == "CollaborationResponded"
    ]
    return state, responded


def contract_view(r, handle="owner"):
    return r.state(handle=handle)["result"]["current_observation"]["collaborations"]


def test_agent_recipient_on_another_surface_answers_from_any_session(cross):
    cross.adopt(graph(cross))
    c = original(offer(cross))["contract_id"]
    assert error(respond(cross, c, "accept", handle="third")) == "authority_denied"
    original(respond(cross, c, "accept", handle="unattended"))
    assert error(respond(cross, c, "accept", handle="interactive")) == "domain_conflict"
    assert (
        error(respond(cross, c, "reject", handle="interactive")) == "domain_conflict"
    )
    original(
        respond(
            cross, c, "complete", handle="interactive-proof",
            evidence=[PROOF.reference()],
        )
    )
    state, responded = journal(cross)
    response = state["collaborations"][c]["responses"]["hestia"]
    assert response["status"] == "completed"
    assert response["principal"] == cross.contexts["unattended"].principal()
    assert [(e["decision"], e["principal"]["session"]) for e in responded] == [
        ("accept", "hestia-unattended"),
        ("complete", "hestia-interactive"),
    ]
    assert responded[1]["evidence"] == [PROOF.reference()]
    public = contract_view(cross)
    assert public[0]["recipients"] == [{"actor": "hestia", "resources": ["repo"]}]
    assert "hestia-unattended" not in json.dumps(public)
    assert "hestia-interactive" not in json.dumps(public)


def test_agent_delegation_binds_the_grant_to_the_accepting_session(cross):
    cross.adopt(graph(cross, [node("work", role="collaborator")]))
    c = original(offer(cross, "delegate"))["contract_id"]
    grant = original(respond(cross, c, "accept", handle="unattended"))["grant_id"]
    state, _ = journal(cross)
    assert state["grants"][grant]["principal"] == cross.contexts["unattended"].principal()
    assert error(cross.claim("work", handle="interactive")) == "authority_denied"
    original(cross.claim("work", handle="unattended"))
    original(respond(cross, c, "return", handle="interactive"))
    state, responded = journal(cross)
    assert state["grants"][grant]["active"] is False
    assert responded[-1]["principal"] == cross.contexts["interactive"].principal()
    assert error(cross.claim("work", handle="unattended")) == "authority_denied"


def test_concurrent_acceptance_has_exactly_one_bearer(cross):
    cross.adopt(graph(cross, [node("work", role="collaborator")]))
    c = original(offer(cross, "delegate"))["contract_id"]
    with ThreadPoolExecutor(2) as pool:
        results = list(
            pool.map(
                lambda h: respond(cross, c, "accept", handle=h, request="race-" + h),
                ["interactive", "unattended"],
            )
        )
    assert sorted(r["status"] for r in results) == ["local_committed", "rejected"]
    winner = "interactive" if results[0]["status"] == "local_committed" else "unattended"
    state, responded = journal(cross)
    assert [e["principal"] for e in responded] == [cross.contexts[winner].principal()]
    assert sum(g["active"] for g in state["grants"].values()) == 1


def test_exact_principal_keeps_exact_session_and_now_crosses_surfaces(cross):
    cross.adopt(graph(cross))
    exact = cross.contexts["interactive"].principal()
    c = original(offer(cross, principal=exact))["contract_id"]
    assert error(respond(cross, c, "accept", handle="unattended")) == "authority_denied"
    original(respond(cross, c, "accept", handle="interactive"))
    assert (
        error(
            respond(
                cross, c, "complete", handle="unattended-proof",
                evidence=[PROOF.reference()],
            )
        )
        == "authority_denied"
    )
    original(
        respond(
            cross, c, "complete", handle="interactive-proof",
            evidence=[PROOF.reference()],
        )
    )


def test_full_responsibility_still_requires_one_exact_local_session(cross):
    cross.adopt(graph(cross))
    assert error(offer(cross, "responsibility")) == "invalid_input"
    remote = cross.contexts["interactive"].principal()
    assert error(offer(cross, "responsibility", principal=remote)) == "domain_conflict"
    for bad in (
        {"actor": "hestia", "session": "hestia-interactive"},
        {"actor": "hestia", "surface": "ownermac"},
        cross.contexts["owner"].principal(),
    ):
        assert error(offer(cross, principal=bad)) == "invalid_input"


def test_recipient_sessions_discover_pending_contracts_and_replay_matches(cross, tmp_path):
    cross.adopt(graph(cross))
    c = original(offer(cross))["contract_id"]
    listed = cross.kernel.inspect(Query(view="list"), "interactive")["result"]["items"]
    assert listed[0]["awaiting_response"] == [
        {"contract_id": c, "kind": "request", "status": "pending", "required": True,
         "main_only": False}
    ]
    owner_list = cross.kernel.inspect(Query(view="list"), "owner")["result"]["items"]
    assert owner_list[0]["awaiting_response"] == []
    inspected = cross.state(handle="unattended")
    assert inspected["next_action"] == {
        "intent": "respond_collaboration",
        "reason": "collaboration_pending",
        "contract_id": c,
    }
    assert cross.kernel.resume(cross.wi, "interactive")["next_action"]["contract_id"] == c
    assert cross.state()["next_action"]["intent"] != "respond_collaboration"
    original(respond(cross, c, "accept", handle="unattended"))
    listed = cross.kernel.inspect(Query(view="list"), "interactive")["result"]["items"]
    assert listed[0]["awaiting_response"][0]["status"] == "accepted"
    watch = cross.state(query=Query(cross.wi, view="watch"))["result"]["items"]["items"]
    row = next(i for i in watch if i["kind"] == "collaboration")
    assert row["recorded_status"] == "accepted" and row["executor"] is not None
    original(
        respond(
            cross, c, "complete", handle="unattended-proof",
            evidence=[PROOF.reference()],
        )
    )
    listed = cross.kernel.inspect(Query(view="list"), "interactive")["result"]["items"]
    assert listed[0]["awaiting_response"] == []
    replayed = Kernel(
        tmp_path / "journal.sqlite",
        cross.contexts.__getitem__,
        clock=lambda: "2026-10-07T00:00:00Z",
    )
    assert (
        replayed.inspect(Query(cross.wi), "owner")["result"]["current_observation"]
        == cross.state()["result"]["current_observation"]
    )


def test_requester_is_pointed_at_answers_until_it_settles(cross):
    cross.adopt(graph(cross))
    other = cross.kernel.execute(
        Command("second", "create_draft", DEFINITION), "create")["work_item"]["id"]
    # The answered WorkItem is listed first even when its ID sorts last.
    first, last = sorted([cross.wi, other])
    cross.wi = last
    if last == other:
        cross.contexts["owner"] = replace(cross.contexts["owner"], generation=0)
    c = original(offer(cross))["contract_id"]
    original(respond(cross, c, "reject", handle="unattended"))
    listed = cross.kernel.inspect(Query(view="list"), "owner")["result"]["items"]
    assert [i["id"] for i in listed] == [last, first]
    assert listed[0]["awaiting_settlement"] == [{
        "contract_id": c, "kind": "request", "status": "rejected",
        "answered_by": ["hestia"], "options": ["reassign", "withdraw"]}]
    action = cross.state()["next_action"]
    assert (action["intent"], action["reason"], action["contract_id"], action["options"]) == (
        "settle_collaboration", "collaboration_rejected", c, ["reassign", "withdraw"])
    # The recipient's Agent is not the requester.
    assert cross.state(handle="unattended")["next_action"]["intent"] != "settle_collaboration"
    original(cross.send("withdraw_collaboration", {"contract_id": c, "reason": "Done without it"}))
    assert cross.state()["next_action"]["intent"] != "settle_collaboration"
    listed = cross.kernel.inspect(Query(view="list"), "owner")["result"]["items"]
    assert all(i["awaiting_settlement"] == [] for i in listed)


def test_completed_contract_waits_for_adoption(cross):
    cross.adopt(graph(cross))
    c = original(offer(cross))["contract_id"]
    original(respond(cross, c, "accept", handle="unattended"))
    original(respond(cross, c, "complete", handle="interactive-proof", evidence=[PROOF.reference()]))
    assert cross.state()["next_action"]["options"] == ["adopt"]


def test_every_offer_declares_main_only(cross):
    cross.adopt(graph(cross))
    base = {
        "kind": "request",
        "recipients": [{"principal": AGENT, "resources": ["repo"]}],
        "purpose": "Read the living-room temperature",
        "required": True,
    }
    for data in (base, {**base, "main_only": "yes"}):
        response = cross.send("offer_collaboration", data)
        assert error(response) == "invalid_input"
        assert "main_only" in response["error"]["reason"]


def test_main_only_contract_waits_for_an_attended_session(cross):
    cross.adopt(graph(cross))
    cross.contexts["scheduled"] = replace(cross.contexts["unattended"], entry="scheduler")
    plain = original(offer(cross))["contract_id"]
    main = original(offer(cross, principal={"actor": "third"}))["contract_id"]
    main = original(
        cross.send(
            "reassign_collaboration",
            {"contract_id": main, "recipients": [{"principal": AGENT, "resources": ["repo"],
                                                    "target_work_item_id": "wi_20261001_001"}],
             "reason": "Needs the phone and the human", "main_only": True},
        )
    )["contract_id"]
    listed = cross.kernel.inspect(Query(view="list"), "interactive")["result"]["items"]
    assert [(o["contract_id"], o["main_only"]) for o in listed[0]["awaiting_response"]] == [
        (main, True), (plain, False)]
    assert cross.state(handle="interactive")["next_action"] == {
        "intent": "respond_collaboration",
        "reason": "collaboration_pending",
        "contract_id": main,
        "main_only": True,
        "agent_action": "主身合同：在与人类的会话中处理",
    }
    denied = respond(cross, main, "accept", handle="scheduled")
    assert error(denied) == "authority_denied" and "main_only" in denied["error"]["reason"]
    original(respond(cross, plain, "accept", handle="scheduled"))
    original(respond(cross, main, "accept", handle="interactive"))
    assert error(respond(cross, main, "return", handle="scheduled")) == "authority_denied"
    # A reassignment keeps main_only unless the requester restates it.
    original(respond(cross, main, "return", handle="interactive"))
    kept = original(
        cross.send(
            "reassign_collaboration",
            {"contract_id": main, "recipients": [{"principal": AGENT, "resources": ["repo"],
                                                    "target_work_item_id": "wi_20261001_001"}],
             "reason": "Resend"},
        )
    )["contract_id"]
    views = {c["contract_id"]: c["main_only"] for c in contract_view(cross)}
    assert views[kept] is True and views[plain] is False


def test_contracts_offered_before_main_only_read_as_unattended(cross):
    cross.adopt(graph(cross))
    c = original(offer(cross))["contract_id"]
    with cross.kernel._connection(write=False, work_item_id=cross.wi) as conn:
        state, _, _, _ = cross.kernel._replay(conn, "team", cross.wi)
    del state["collaborations"][c]["main_only"]
    assert collaboration.awaiting(state, "hestia")[0]["main_only"] is False
    assert collaboration.public_contracts(state)[0]["main_only"] is False


OWNER = {"actor": "producer"}


def escalate(r, *, handle="cron", recipients=None, kind="request", main_only=True):
    return r.send(
        "offer_collaboration",
        {
            "kind": kind,
            "recipients": recipients
            if recipients is not None
            else [{"principal": OWNER, "resources": ["repo"], "target_work_item_id": r.wi}],
            "purpose": "The patrol needs a decision only the main session can make",
            "required": True,
            "main_only": main_only,
        },
        handle=handle,
    )


@pytest.fixture
def scheduled(cross):
    cross.adopt(graph(cross))
    owner = cross.contexts["owner"]
    cross.contexts["cron"] = replace(owner, session="producer-cron", entry="scheduler")
    cross.contexts["owner-proof"] = replace(owner, artifacts=(PROOF,))
    return cross


def test_scheduler_run_escalates_to_its_own_main_session(scheduled):
    r = scheduled
    c = original(escalate(r))["contract_id"]
    state, _ = journal(r)
    assert state["collaborations"][c]["escalation"] is True
    # The holder, normally on the requesting side, now owes the contract.
    assert r.state()["next_action"] == {
        "intent": "respond_collaboration",
        "reason": "collaboration_pending",
        "contract_id": c,
        "main_only": True,
        "agent_action": "主身合同：在与人类的会话中处理",
    }
    listed = r.kernel.inspect(Query(view="list"), "owner")["result"]["items"]
    assert [(o["contract_id"], o["escalation"], o["target_work_item_id"])
            for o in listed[0]["awaiting_response"]] == [(c, True, r.wi)]
    # The offering run and other scheduler runs never answer it.
    assert error(respond(r, c, "accept", handle="cron")) == "authority_denied"
    r.contexts["cron-2"] = replace(r.contexts["cron"], session="producer-cron-2")
    assert error(respond(r, c, "accept", handle="cron-2")) == "authority_denied"
    original(respond(r, c, "accept", handle="owner"))
    original(respond(r, c, "complete", handle="owner-proof", evidence=[PROOF.reference()]))
    assert r.state()["next_action"]["intent"] == "settle_collaboration"
    # Only the holder settles; the scheduler run cannot withdraw.
    assert error(r.send("withdraw_collaboration", {"contract_id": c, "reason": "Adopted"},
                        handle="cron")) == "authority_denied"
    original(r.send("withdraw_collaboration", {"contract_id": c, "reason": "Adopted"}))
    state, responded = journal(r)
    assert [e["decision"] for e in responded] == ["accept", "complete"]
    assert state["collaborations"][c]["withdrawn"] is True
    assert r.state()["next_action"].get("intent") not in {
        "respond_collaboration", "settle_collaboration"}


@pytest.mark.parametrize("case", [
    "other_agent", "main_only_false", "delegate", "two_recipients",
    "exact_session", "other_target", "no_target", "beyond_resources",
])
def test_scheduler_run_escalation_is_bounded(scheduled, case):
    r = scheduled
    own = {"principal": OWNER, "resources": ["repo"], "target_work_item_id": r.wi}
    variants = {
        "other_agent": dict(recipients=[{**own, "principal": AGENT}]),
        "main_only_false": dict(main_only=False,
                                recipients=[{"principal": OWNER, "resources": ["repo"]}]),
        "delegate": dict(kind="delegate"),
        "two_recipients": dict(recipients=[own, {"principal": AGENT, "resources": ["repo"],
                                                 "target_work_item_id": "wi_20261001_001"}]),
        "exact_session": dict(recipients=[{"principal": r.contexts["owner"].principal(),
                                           "resources": ["repo"]}]),
        "other_target": dict(recipients=[{**own, "target_work_item_id": "wi_20261001_001"}]),
        "no_target": dict(recipients=[{"principal": OWNER, "resources": ["repo"]}]),
        "beyond_resources": dict(recipients=[{**own, "resources": ["other"]}]),
    }
    denied = escalate(r, **variants[case])
    assert error(denied) == "authority_denied", denied
    if case != "beyond_resources":
        assert "Current responsible owner/holder is required" in denied["error"]["reason"]
        assert "target_work_item_id this WI" in denied["error"]["reason"]
    assert contract_view(r) == []


def test_escalation_needs_a_scheduler_run_of_the_owner(scheduled):
    r = scheduled
    # Another session of the owner Agent that is not a scheduler run.
    r.contexts["idle"] = replace(r.contexts["owner"], session="producer-idle")
    denied = escalate(r, handle="idle")
    assert error(denied) == "authority_denied"
    assert denied["error"]["reason"] == "Current responsible owner/holder is required"
    # A scheduler run of an Agent that does not own the WI.
    r.contexts["helper-cron"] = replace(r.contexts["helper"], entry="scheduler")
    denied = escalate(r, handle="helper-cron", recipients=[
        {"principal": {"actor": "helper"}, "resources": ["repo"], "target_work_item_id": r.wi}])
    assert denied["error"]["reason"] == "Current responsible owner/holder is required"
    # The holder itself still cannot target the offering WI.
    assert error(escalate(r, handle="owner")) == "invalid_input"
    assert contract_view(r) == []


def listed_owed(r, handle):
    """What `list` and `inspect` show a session as owed on the WI."""
    items = r.kernel.inspect(Query(view="list"), handle)["result"]["items"]
    owed = [o["contract_id"] for i in items for o in i["awaiting_response"]]
    return owed, r.state(handle=handle)["next_action"].get("intent")


def test_only_the_session_holding_the_wi_answers_an_escalation(scheduled):
    r = scheduled
    c = original(escalate(r))["contract_id"]
    # Another attended session of the owner Agent: not shown it, and refused every decision.
    r.contexts["idle"] = replace(r.contexts["owner"], session="producer-idle")
    r.contexts["idle-proof"] = replace(r.contexts["idle"], artifacts=(PROOF,))
    owed, intent = listed_owed(r, "idle")
    assert owed == [] and intent != "respond_collaboration"
    for decision in ("accept", "reject"):
        denied = respond(r, c, decision, handle="idle")
        assert error(denied) == "authority_denied"
        assert "session holding this WI" in denied["error"]["reason"]
    # The Agent's inbox still lists it, routed to the holder through its target WI.
    state, _ = journal(r)
    assert [o["contract_id"] for o in collaboration.awaiting(state, "producer")] == [c]
    original(respond(r, c, "accept", handle="owner"))
    assert error(respond(r, c, "return", handle="idle")) == "authority_denied"
    assert error(respond(r, c, "complete", handle="idle-proof",
                         evidence=[PROOF.reference()])) == "authority_denied"
    # After a rollover the successor answers it, and the session that held it before does not.
    before = r.contexts["owner"]
    rolled_over(r)
    # It reads the current generation, so only the holder rule refuses it.
    r.contexts["before"] = replace(before, generation=r.contexts["owner"].generation)
    assert error(respond(r, c, "return", handle="before")) == "authority_denied"
    assert listed_owed(r, "before")[0] == []
    assert listed_owed(r, "owner") == ([c], "respond_collaboration")
    r.contexts["owner-proof"] = replace(r.contexts["owner"], artifacts=(PROOF,))
    original(respond(r, c, "complete", handle="owner-proof", evidence=[PROOF.reference()]))
    _, responded = journal(r)
    assert [(e["decision"], e["principal"]["session"]) for e in responded] == [
        ("accept", before.session), ("complete", "producer-successor")]


def test_a_returned_escalation_settles_without_resend(scheduled):
    r = scheduled
    c = original(escalate(r))["contract_id"]
    original(respond(r, c, "accept", handle="owner"))
    original(respond(r, c, "return", handle="owner"))
    settle = r.state()["next_action"]
    assert (settle["intent"], settle["contract_id"]) == ("settle_collaboration", c)
    assert settle["options"] == ["reassign", "withdraw", "adopt_partial"]
    state, _ = journal(r)
    assert collaboration.awaiting_settlement(state, "producer") == [{
        "contract_id": c, "kind": "request", "status": "returned", "answered_by": ["producer"],
        "options": ["reassign", "withdraw", "adopt_partial"], "escalation": True}]
    # Sending it back to the holder's own Agent on this WI is no option.
    resent = r.send("reassign_collaboration", {"contract_id": c, "reason": "Again", "recipients": [
        {"principal": OWNER, "resources": ["repo"], "target_work_item_id": r.wi}]})
    assert error(resent) == "invalid_input"
    # Each listed option is carried out by the holder.
    moved = original(r.send("reassign_collaboration", {"contract_id": c, "reason": "Hestia decides",
        "recipients": [{"principal": AGENT, "resources": ["repo"],
                        "target_work_item_id": "wi_20261001_001"}]}))
    state, _ = journal(r)
    assert state["collaborations"][c]["withdrawn"] is True
    successor = state["collaborations"][moved["contract_id"]]
    assert "escalation" not in successor and successor["offered_by"] == r.contexts["owner"].principal()
    second = original(escalate(r, handle="cron"))["contract_id"]
    original(respond(r, second, "accept", handle="owner"))
    original(respond(r, second, "return", handle="owner"))
    original(r.send("withdraw_collaboration", {"contract_id": second, "reason": "Adopted the patrol notes"}))
    assert r.state()["next_action"].get("intent") != "settle_collaboration"


@pytest.fixture
def drafted(cross):
    """A draft WI: nobody holds it yet."""
    owner = cross.contexts["owner"]
    cross.contexts["cron"] = replace(owner, session="producer-cron", entry="scheduler")
    return cross


def test_on_a_draft_a_scheduler_run_keeps_the_owner_rights_and_escalates_nothing(drafted):
    r = drafted
    assert r.state()["work_item"]["business_progress"] == "draft"
    # The owner's rights on a draft, unchanged: an ordinary offer, withdrawn again.
    plain = original(r.send("offer_collaboration", {
        "kind": "request", "recipients": [{"principal": AGENT, "resources": ["repo"]}],
        "purpose": "Read the living-room temperature", "required": False, "main_only": False},
        handle="cron"))["contract_id"]
    state, _ = journal(r)
    assert "escalation" not in state["collaborations"][plain]
    original(r.send("withdraw_collaboration", {"contract_id": plain, "reason": "Not needed"}, handle="cron"))
    # No escalation on a draft: its own Agent cannot be targeted at this WI.
    assert error(escalate(r)) == "invalid_input"
    # A scheduler run of another Agent has no owner rights here.
    r.contexts["helper-cron"] = replace(r.contexts["helper"], entry="scheduler")
    denied = escalate(r, handle="helper-cron", recipients=[{"principal": AGENT, "resources": ["repo"]}],
                      main_only=False)
    assert denied["error"]["reason"] == "Current responsible owner/holder is required"
