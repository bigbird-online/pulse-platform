"""A recipient sees each contract's target WI status and still closes what it
owes after the offering WI stopped or completed."""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from harness_rewrite import Command, collaboration_inbox
from harness_rewrite.domain import INTENTS
from harness_rewrite.model import Query, SourceInput, digest
from tests_rewrite.test_children import light, send
from tests_rewrite.test_lightweight import record
from tests_rewrite.test_review import PROOF
from tests_rewrite.test_workflow import BASE, error, original

HESTIA = replace(BASE, actor="hestia", session="hestia-main", surface="ownermac",
                 allowed_intents=INTENTS,
                 source=SourceInput("hestia", "native_agent", b"Recipient decision"))


def rig_with_recipient(tmp_path):
    rig = light(tmp_path)
    rig.contexts["hestia"] = HESTIA
    rig.contexts["hestia-proof"] = replace(HESTIA, artifacts=(PROOF,))
    rig.contexts["owner"] = replace(
        rig.contexts["owner"],
        source=SourceInput("offer", "native_agent", b"Offer the contract"))
    return rig


def offer(rig, wi, purpose, kind="request", target=None):
    recipient = {"principal": {"actor": "hestia"}, "resources": ["repo"],
                 **({"target_work_item_id": target} if target else {})}
    return original(send(rig, wi, "offer_collaboration", {
        "kind": kind, "recipients": [recipient], "purpose": purpose,
        "required": False, "main_only": target is not None,
    }))["contract_id"]


def respond(rig, wi, contract, decision, handle="hestia", **extra):
    return send(rig, wi, "respond_collaboration", {
        "contract_id": contract, "decision": decision, "reason": "Closing it", **extra,
    }, handle)


def facts(rig, wi):
    with rig.kernel._connection(write=False, work_item_id=wi) as conn:
        return rig.kernel._replay(conn, "team", wi)[0]


def inbox(rig, actor="hestia"):
    storage = SimpleNamespace(connection=rig.kernel._connection)
    return collaboration_inbox.inbox(storage, "team", actor, "ownermac")


def complete(rig, wi):
    assert wi == rig.wi
    work = record(rig)
    original(rig.approve("complete_lightweight", {"record_ids": [work], "acceptance_refs": ["AC-1"]}))


def stop(rig, wi):
    data = {"reason": "Pause the work"}
    rig.contexts["stopper"] = replace(BASE, allowed_intents=INTENTS, source=SourceInput(
        "s", "native_human", b"stop", "stop",
        digest({"intent": "stop", "work_item_id": wi, "input": data})))
    original(send(rig, wi, "stop", data, "stopper"))


@pytest.mark.parametrize("ending", ["stopped", "completed"])
def test_recipient_closes_contracts_after_the_offering_wi_stopped_or_completed(tmp_path, ending):
    rig = rig_with_recipient(tmp_path)
    wi = rig.wi
    pending = offer(rig, wi, "Pending request")
    returned = offer(rig, wi, "Accepted then returned")
    done = offer(rig, wi, "Accepted then completed")
    # An accepted delegation blocks completion; a stopped WI may still carry one.
    delegated = offer(rig, wi, "Accepted delegation", kind="delegate") if ending == "stopped" else None
    withdrawn = offer(rig, wi, "Withdrawn before the end")
    for contract in filter(None, (returned, done, delegated)):
        original(respond(rig, wi, contract, "accept"))
    original(send(rig, wi, "withdraw_collaboration", {"contract_id": withdrawn, "reason": "Not needed"}))
    (stop if ending == "stopped" else complete)(rig, wi)
    before = facts(rig, wi)
    assert before["status"] == ending and before["holder"] is None

    # The recipient's inbox lists every contract it still owes, with the closing answers left.
    items = {i["contract_id"]: i for i in inbox(rig)["items"]}
    assert set(items) == {pending, returned, done, delegated} - {None}
    assert (items[pending]["origin_status"], items[pending]["actions"]) == (ending, ["reject"])
    assert items[returned]["actions"] == ["complete", "return"]
    # Reading the offering WI shows the recipient the same answers it may give.
    step = rig.kernel.inspect(Query(wi), "hestia")["next_action"]
    first = items[step["contract_id"]]
    assert (step["intent"], step["origin_status"], step["actions"]) == (
        "respond_collaboration", ending, first["actions"])
    [row] = [r for r in rig.kernel.inspect(Query(view="list"), "hestia")["result"]["items"]
             if r["id"] == wi]
    assert {(o["contract_id"], o["origin_status"], tuple(o["actions"]))
            for o in row["awaiting_response"]} == {
        (key, ending, tuple(item["actions"])) for key, item in items.items()}

    refused = respond(rig, wi, pending, "accept")
    assert error(refused) == "domain_conflict"
    assert refused["error"]["reason"] == (
        f"Original WI is {ending}: only reject, return or complete closes this contract now")
    assert error(respond(rig, wi, withdrawn, "reject")) == "domain_conflict"
    original(respond(rig, wi, pending, "reject"))
    original(respond(rig, wi, returned, "return"))
    original(respond(rig, wi, done, "complete", "hestia-proof", evidence=[PROOF.reference()]))
    if delegated:
        grant = before["collaborations"][delegated]["responses"]["hestia"]["grant_id"]
        assert before["grants"][grant]["active"] is False
        original(respond(rig, wi, delegated, "return"))

    assert inbox(rig)["items"] == []
    after = facts(rig, wi)
    assert (after["status"], after["holder"], after["generation"], after["grants"]) == (
        before["status"], before["holder"], before["generation"], before["grants"])
    answers = {key: item["responses"]["hestia"]["status"]
               for key, item in after["collaborations"].items()}
    assert answers == {pending: "rejected", returned: "returned", done: "completed",
                       withdrawn: "pending", **({delegated: "returned"} if delegated else {})}
    assert after["collaborations"][withdrawn]["withdrawn"] is True


def test_open_offering_wi_keeps_every_answer_and_adds_no_closing_fields(tmp_path):
    rig = rig_with_recipient(tmp_path)
    pending = offer(rig, rig.wi, "Open request")
    [item] = inbox(rig)["items"]
    assert "origin_status" not in item and "actions" not in item
    original(respond(rig, rig.wi, pending, "accept"))


def test_target_status_is_shown_and_ended_or_unknown(tmp_path):
    rig = rig_with_recipient(tmp_path)
    ended = rig.kernel.execute(Command("second", "create_lightweight", {
        "summary": "Second fixture work.", "why": "A target that ends", "what": "Finish",
        "acceptance": ["Done"], "owner": "producer", "resources": ["repo/other"]}), "create")
    target = original(ended)["work_item_id"]
    open_contract = offer(rig, rig.wi, "Target is a draft", target=target)
    gone = offer(rig, rig.wi, "Target is not in the ledger", target="wi_20990101_001")
    items = {i["contract_id"]: i for i in inbox(rig)["items"]}
    assert items[open_contract]["target"] == {
        "work_item_id": target, "holder": "absent", "status": "draft"}
    assert items[gone]["target"] == {
        "work_item_id": "wi_20990101_001", "holder": "absent", "status": "unknown"}
    terminate = {"reason": "Not needed", "kind": "cancelled"}
    rig.contexts["ender"] = replace(BASE, allowed_intents=INTENTS, source=SourceInput(
        "t", "native_human", b"terminate", "terminate_work",
        digest({"intent": "terminate_work", "work_item_id": target, "input": terminate})))
    original(send(rig, target, "terminate_work", terminate, "ender"))
    items = {i["contract_id"]: i for i in inbox(rig)["items"]}
    assert items[open_contract]["target"] == {
        "work_item_id": target, "holder": "absent", "status": "terminated", "ended": True}
    holders = {}
    assert collaboration_inbox.target(target, "hestia", None, holders, {target}, {}) == {
        "work_item_id": target, "holder": "unavailable", "status": "unknown"}


@pytest.mark.parametrize("parent_end", ["completed", "stopped"])
def test_recipient_closes_a_closed_childs_contracts_whatever_its_parent(tmp_path, parent_end):
    from tests_rewrite.test_children import spawn
    from tests_rewrite.test_review import ARTIFACT

    rig = rig_with_recipient(tmp_path)
    child = original(spawn(rig))["work_item_id"]

    def offer_child(purpose):
        return original(send(rig, child, "offer_collaboration", {
            "kind": "request", "purpose": purpose, "required": False, "main_only": False,
            "recipients": [{"principal": {"actor": "hestia"}, "resources": ["repo/child"]}],
        }))["contract_id"]

    pending, accepted, late = (offer_child(p) for p in ("Pending", "Accepted", "Accept late"))
    original(respond(rig, child, accepted, "accept"))
    rig.contexts["work"] = replace(BASE, artifacts=(ARTIFACT,))
    work = original(send(rig, child, "record_work", {
        "summary": "Child artifact", "resources": ["repo/child"],
        "artifacts": [ARTIFACT.reference()]}, "work"))["record_id"]
    original(send(rig, child, "review_child", {"decision": "approved", "reason": "Met"}))
    (stop if parent_end == "stopped" else complete)(rig, rig.wi)
    assert facts(rig, child)["status"] == "completed"
    assert facts(rig, rig.wi)["status"] == parent_end

    items = {i["contract_id"]: i for i in inbox(rig)["items"]}
    assert {k: (i["origin_status"], i["actions"]) for k, i in items.items()} == {
        pending: ("completed", ["reject"]), late: ("completed", ["reject"]),
        accepted: ("completed", ["complete", "return"])}
    # Accepting, or any execution write on the closed child, stays refused.
    assert error(respond(rig, child, late, "accept")) in {"authority_denied", "domain_conflict"}
    rig.contexts["hestia-write"] = replace(HESTIA, artifacts=())
    assert error(send(rig, child, "checkpoint", {"summary": "x", "resources": ["repo/child"]},
                      "hestia-write")) in {"authority_denied", "domain_conflict"}
    # A decision of the wrong type is a structured refusal, never an exception.
    for bad in ([], {}, None, 1):
        refused = respond(rig, child, pending, bad)
        assert refused["status"] == "rejected" and error(refused) in {
            "authority_denied", "invalid_input"}
    original(respond(rig, child, pending, "reject"))
    original(respond(rig, child, late, "reject"))
    original(respond(rig, child, accepted, "return"))
    assert inbox(rig)["items"] == []
    assert work and facts(rig, child)["status"] == "completed"


def board_rows(rig, wi):
    with rig.kernel._connection(write=False, work_item_id=wi) as conn:
        state, _, _, history = rig.kernel._replay(conn, "team", wi)
    return {row["contract_id"]: row for row in collaboration_inbox.board(
        wi, "Plan", state, history, "2026-10-07T01:00:00Z")}


@pytest.mark.parametrize("ending", ["active", "stopped"])
def test_board_groups_recipients_by_what_each_may_answer(tmp_path, ending):
    rig = rig_with_recipient(tmp_path)
    rig.contexts["amanda"] = replace(HESTIA, actor="amanda", session="amanda-main")
    contract = original(send(rig, rig.wi, "offer_collaboration", {
        "kind": "request", "purpose": "Two recipients", "required": False, "main_only": False,
        "recipients": [{"principal": {"actor": actor}, "resources": ["repo"]}
                       for actor in ("hestia", "amanda")],
    }))["contract_id"]
    original(respond(rig, rig.wi, contract, "accept"))
    if ending == "stopped":
        stop(rig, rig.wi)
    closed = ending == "stopped"
    pending = ["reject"] if closed else ["accept", "reject"]
    # Top-level `actors` and `actions`, for readers that predate `groups`, are
    # one real group (the first), never actions offered to someone who may not
    # give them; `groups` lists every group.
    assert board_rows(rig, rig.wi)[contract]["next"] == {
        "role": "recipient", "actors": ["amanda"], "actions": pending,
        "groups": [{"actors": ["amanda"], "actions": pending},
                   {"actors": ["hestia"], "actions": ["complete", "return"]}]}
    step = board_rows(rig, rig.wi)[contract]["next"]
    allowed = {a: g["actions"] for g in step["groups"] for a in g["actors"]}
    assert all(set(step["actions"]) <= set(allowed[a]) for a in step["actors"])
    # Each recipient's own inbox entry carries the same actions as its group.
    if closed:
        assert inbox(rig)["items"][0]["actions"] == ["complete", "return"]
        assert inbox(rig, "amanda")["items"][0]["actions"] == ["reject"]
        # The accepted recipient cannot reject; it returns instead.
        assert error(respond(rig, rig.wi, contract, "reject")) == "domain_conflict"
        original(respond(rig, rig.wi, contract, "return"))
        original(respond(rig, rig.wi, contract, "reject", "amanda"))
        assert board_rows(rig, rig.wi)[contract]["next"] is None
