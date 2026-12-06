"""Actual protocol against synthetic procfs and native files; no live conversation."""

import errno
import json
import os
from dataclasses import replace
from pathlib import Path

import pytest
from harness_rewrite import Command, Kernel, Query
from harness_rewrite.model import Rejected, digest, writer_identity
from harness_rewrite.native_host import NativeHost
from harness_rewrite import relay_session as handover
from tests_rewrite.test_native_host import native as native


def process(proc, pid, parent, argv, env=b""):
    root = proc / str(pid)
    root.mkdir(exist_ok=True)
    (root / "status").write_text(f"Uid:\t{os.getuid()}\nPPid:\t{parent}\n")
    (root / "cmdline").write_bytes(b"\0".join(str(a).encode() for a in argv))
    (root / "environ").write_bytes(env)
    (root / "exe").symlink_to(argv[0])


@pytest.fixture
def rig(native, tmp_path):
    original, proc, session, inputs = native
    entry = tmp_path / "harness.pyz"
    entry.write_bytes(b"explicit isolated fixture")
    node, relay = tmp_path / "node", tmp_path / "relay.js"
    node.touch()
    relay.touch()
    policy = json.loads(original.read_bytes())
    policy.update(
        producer_node=str(node), relay_entry=str(relay), database=str(tmp_path / "facts.sqlite")
    )
    path = tmp_path / "host-policy.json"
    path.write_text(json.dumps(policy))
    process(proc, 99, 1, [node, relay])
    process(proc, 55, 99, [node])
    (proc / "101/status").write_text(f"Uid:\t{os.getuid()}\nPPid:\t99\n")
    host = NativeHost(path, proc=proc, pid=101)
    import hashlib

    kernel = Kernel(
        Path(policy["database"]),
        host.authenticate,
        writer_id=writer_identity(hashlib.sha256(entry.read_bytes()).hexdigest(), policy),
    )
    payload = {
        "summary": "Fixture work for tests.",
        "why": "fixture",
        "what": "one original work",
        "acceptance": ["continued"],
        "owner": "producer",
        "resources": ["repo"],
    }
    host.prepare("create_lightweight", payload, None, 0, (), None)
    created = kernel.execute(Command("create", "create_lightweight", payload), host.handle)
    wi = created["work_item"]["id"]
    host.current = replace(host.base, generation=1)
    assert (
        kernel.execute(Command("start", "start_work", {}, wi), host.handle)["status"]
        == "local_committed"
    )
    source = {
        "channel": "telegram",
        "eventId": "original",
        "humanRef": "human",
        "message": "/wi rollover " + wi,
    }
    ref = digest(["telegram", "original", "human", "telegram:fixture"])
    human = inputs / (ref + ".json")
    human.write_text(json.dumps({"source": source, "poolKey": "telegram:fixture"}))
    human.chmod(0o600)

    def run(stage, pid=None, caller=55):
        return handover.run(
            entry,
            {"stage": stage, "ref": ref, **({"pid": pid} if pid else {})},
            proc=proc,
            caller=caller,
        )

    def target(native_id):
        target = session.parent / ("2026_" + native_id + ".jsonl")
        target.write_text(json.dumps({"type": "session", "id": native_id}) + "\n")
        process(
            proc,
            102,
            99,
            [Path(policy["pi_binary"]), "--session", target],
            b"PULSE_PI_TENANT_ID=telegram:fixture\0",
        )
        process(proc, 56, 102, [node])

    return run, target, kernel, host, wi, proc


def test_prepare_real_successor_accept_and_original_retry_after_source_disappears(rig):
    run, target, kernel, host, wi, proc = rig
    prepared = run("prepare", 101)
    assert prepared["status"] == "local_committed", prepared
    physical = prepared["session_handover"]
    assert physical["prepared"] and not physical["accepted"]
    assert run("prepare", 101)["session_handover"] == physical
    late = kernel.execute(
        Command("late", "checkpoint", {"summary": "old source", "resources": ["repo"]}, wi),
        host.handle,
    )
    assert late["status"] == "rejected"
    target(physical["target_session_id"])
    (proc / "101/cmdline").unlink()  # physical source vanished; no old Host context is revived
    accepted = run("accept", caller=56)
    assert accepted["status"] == "local_committed", accepted
    assert accepted["session_handover"]["accepted"]
    assert run("inspect")["session_handover"]["accepted"]
    original_revision = accepted["work_item"]["local_revision"]
    assert run("accept", caller=56)["work_item"]["local_revision"] == original_revision
    assert kernel.inspect(Query(wi), host.handle)["work_item"]["generation"] == 2
    # Relay's bounded answer carries the start card from the real readback.
    from harness_rewrite import cli

    card = cli.handover_answer(accepted)["start_card"]
    assert card["title"] == accepted["result"]["current_observation"]["title"]
    checkpoints = [r for r in accepted["result"]["current_observation"]["records"]
                   if r["kind"] == "CheckpointRecorded"]
    if checkpoints:
        assert card["latest_checkpoint"] == " ".join(checkpoints[-1]["record"]["summary"].split())
    assert "local_work" not in card


def test_a_native_caller_cannot_select_somebody_elses_process_or_prepare_host_command(rig):
    run, target, _, _, _, _ = rig
    prepared = run("prepare", 101)
    target(prepared["session_handover"]["target_session_id"])
    with pytest.raises(Rejected, match="another process"):
        run("accept", pid=101, caller=56)
    with pytest.raises(Rejected, match="installed Relay"):
        run("prepare", pid=101, caller=56)


def test_wrong_successor_keeps_original_transfer_and_never_replaces_allocated_identity(rig):
    run, target, _, _, _, _ = rig
    prepared = run("prepare", 101)
    target("wrong-native-session")
    with pytest.raises(Rejected, match="one Host allocation"):
        run("accept", caller=56)
    assert run("inspect")["session_handover"] == prepared["session_handover"]


def test_implicit_wi_prepare_retry_reads_its_original_binding_after_source_fencing(rig):
    run, _, _, host, _, _ = rig
    policy = host.policy
    inputs = Path(policy["human_inputs"])
    source = next(inputs.glob("*.json"))
    value = json.loads(source.read_bytes())
    value["source"]["message"] = "/wi rollover"
    source.write_text(json.dumps(value))
    first = run("prepare", 101)
    assert first["session_handover"]["prepared"]
    assert run("prepare", 101)["session_handover"] == first["session_handover"]


def test_cli_answers_relay_with_json_when_the_handover_action_fails(monkeypatch, capsys):
    import io
    import sys

    from harness_rewrite import cli

    def broken(entry, request):
        raise AttributeError("synthetic")

    monkeypatch.setattr(handover, "run", broken)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"stage": "inspect", "ref": "a" * 64})))
    assert cli.main(["relay-session", "--input", "-"]) == 2
    out, err = capsys.readouterr()
    answer = json.loads(out)
    assert answer["status"] == "rejected"
    assert answer["error"]["code"] == "source_unavailable"
    assert answer["error"]["reason"] == "Relay session action failed: AttributeError"
    assert answer["error"]["exception_type"] == "AttributeError"
    assert err == ""


def test_cli_answers_relay_with_the_handover_only_for_a_large_work_item(monkeypatch, capsys):
    import io
    import sys

    from harness_rewrite import cli

    handover_facts = {"ref": "a" * 64, "wi": "wi_large", "prepared": True, "accepted": False}

    def large(entry, request):
        return {
            "schema": "harness.response/v1",
            "status": "local_committed",
            "work_item": {"id": "wi_large", "generation": 7, "local_revision": 1712, "records": ["x" * 4096] * 1024},
            "effects": [{"detail": "y" * 4096}] * 1024,
            "result": {"current_observation": "z" * 4096},
            "session_handover": handover_facts,
        }

    monkeypatch.setattr(handover, "run", large)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"stage": "inspect", "ref": "a" * 64})))
    assert cli.main(["relay-session", "--input", "-"]) == 0
    out = capsys.readouterr().out
    assert len(out) < 4096
    assert json.loads(out) == {
        "schema": "harness.response/v1",
        "status": "local_committed",
        "work_item": {"id": "wi_large", "generation": 7, "local_revision": 1712},
        "session_handover": handover_facts,
    }


def test_cli_bounds_the_start_card_of_a_large_work_item(monkeypatch, capsys):
    import io
    import sys

    from harness_rewrite import cli

    def large(entry, request):
        records = [{"kind": "WorkRecorded", "record": {"summary": "w" * 4096}}] * 512
        records += [{"kind": "CheckpointRecorded", "record": {"summary": "下一步 " + "c" * 4096}},
                    {"kind": "WorkRecorded", "record": {"summary": "after"}}]
        return {"schema": "harness.response/v1", "status": "read_only",
                "work_item": {"id": "wi_large", "generation": 7, "local_revision": 1712},
                "capabilities": [{"name": "local_work", "state": "available", "reason": "current_grant"}],
                "result": {"current_observation": {"title": "T" * 4096, "records": records}},
                "session_handover": {"ref": "a" * 64, "wi": "wi_large", "prepared": True, "accepted": True}}

    monkeypatch.setattr(handover, "run", large)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"stage": "inspect", "ref": "a" * 64})))
    assert cli.main(["relay-session", "--input", "-"]) == 0
    out = capsys.readouterr().out
    assert len(out) < 4096
    card = json.loads(out)["start_card"]
    assert len(card["title"]) == cli.START_TITLE_LIMIT and card["title"].endswith("…")
    assert card["latest_checkpoint"].startswith("下一步 c")
    assert len(card["latest_checkpoint"]) == cli.START_CHECKPOINT_LIMIT
    assert card["latest_checkpoint_truncated"] is True
    # The rollover controller's read is not the successor's: no local_work in its card.
    assert "local_work" not in card


def test_start_card_says_the_checkpoint_was_clipped_only_when_it_was():
    from harness_rewrite import cli

    def card(summary):
        response = {"status": "read_only", "result": {"current_observation": {
            "records": [{"kind": "CheckpointRecorded", "record": {"summary": summary}}]}}}
        return [answer["start_card"] for answer in
                (cli.handover_answer(response), cli.switch_answer(response, response))]

    for whole in card("下一步 " + "c" * (cli.START_CHECKPOINT_LIMIT - 4)):
        assert "latest_checkpoint_truncated" not in whole
    # U+FEFF is no whitespace to the core: it is kept and counted, so the closing action is cut.
    for clipped in card("😀" * 700 + "\ufeff" * 900 + "仍有后续动作"):
        assert clipped["latest_checkpoint_truncated"] is True
        assert "仍有后续动作" not in clipped["latest_checkpoint"]


def test_start_card_redacts_whole_fields_before_clipping():
    from harness_rewrite import cli

    secret = "https://deploy:s3cretpassw0rd@github.com/o/r.git"
    # The limit falls inside the userinfo: clipping first would cut the "@" the redaction needs.
    cut = cli.START_CHECKPOINT_LIMIT - 1 - len("https://deploy:s3cret")
    summary = "c" * cut + " " + secret + " github_pat_ABCDEF123"
    title = "推 " + secret + " 再 ghp_ABCDEFGHIJ"
    response = {"status": "read_only", "result": {"current_observation": {
        "title": title, "records": [{"kind": "CheckpointRecorded", "record": {"summary": summary}}]}}}
    for answer in (cli.handover_answer(response), cli.switch_answer(response, response)):
        card = answer["start_card"]
        text = json.dumps(answer, ensure_ascii=False)
        assert "s3cr" not in text and "ghp_" not in text and "github_pat_" not in text
        assert card["title"].startswith("推 https://github.com/o/r.git")
        assert len(card["latest_checkpoint"]) == cli.START_CHECKPOINT_LIMIT


def test_agent_request_is_fenced_and_bound_to_a_successor_of_the_same_agent(rig):
    run, target, kernel, host, wi, proc = rig
    for name in Path(host.policy["human_inputs"]).glob("*.json"):
        name.unlink()  # No human /wi rollover: only the Agent's own committed request.
    note = Command("frontier", "checkpoint", {"summary": "done; next", "resources": ["repo"]}, wi)
    assert kernel.execute(note, host.handle)["status"] == "local_committed"
    asked = kernel.execute(
        Command("ask", "request_rollover", {"summary": "continue"}, wi), host.handle
    )
    assert asked["status"] == "local_committed", asked
    ref = handover.post_agent_request(host, wi, "ask")["ref"]

    def agent(stage, pid=None, caller=55):
        return handover.run(
            entry_of(host), {"stage": stage, "ref": ref, **({"pid": pid} if pid else {})},
            proc=proc, caller=caller,
        )

    prepared = agent("prepare", 101)
    assert prepared["status"] == "local_committed", prepared
    physical = prepared["session_handover"]
    assert physical["prepared"] and physical["wi"] == wi
    target(physical["target_session_id"])
    accepted = agent("accept", caller=56)
    assert accepted["session_handover"]["accepted"], accepted
    assert kernel.inspect(Query(wi), host.handle)["work_item"]["generation"] == 2


def test_agent_request_notice_must_name_the_attested_source_and_a_committed_request(rig):
    run, _, kernel, host, wi, proc = rig
    for name in Path(host.policy["human_inputs"]).glob("*.json"):
        name.unlink()
    note = Command("frontier", "checkpoint", {"summary": "done; next", "resources": ["repo"]}, wi)
    assert kernel.execute(note, host.handle)["status"] == "local_committed"
    # A notice for a request that was never committed is refused before any fence.
    ref = handover.post_agent_request(host, wi, "never-asked")["ref"]
    with pytest.raises(Rejected, match="not committed"):
        handover.run(entry_of(host), {"stage": "prepare", "ref": ref, "pid": 101}, proc=proc, caller=55)
    notice = handover.handover_root(host.policy) / "agent-requests" / (ref + ".json")
    value = json.loads(notice.read_bytes())
    value["source_native_id"] = "another-native-session"
    notice.write_text(json.dumps(value))
    with pytest.raises(Rejected, match="differs from this source"):
        handover.run(entry_of(host), {"stage": "prepare", "ref": ref, "pid": 101}, proc=proc, caller=55)
    assert kernel.inspect(Query(wi), host.handle)["work_item"]["generation"] == 1  # nothing fenced


def entry_of(host):
    return Path(host.policy["database"]).parent / "harness.pyz"


def commit_request_without_notice(rig, request="lost-post"):
    _, _, kernel, host, wi, _ = rig
    assert kernel.execute(Command("lost-frontier", "checkpoint", {"summary": "next", "resources": ["repo"]}, wi),
                          host.handle)["status"] == "local_committed"
    committed = kernel.execute(Command(request, "request_rollover", {"summary": "continue original"}, wi), host.handle)
    assert committed["status"] == "local_committed"
    return committed


def test_exact_resume_restores_lost_post_idempotently_without_another_revision(rig):
    _, _, kernel, host, wi, _ = rig
    committed = commit_request_without_notice(rig)
    ref = handover.agent_request_ref(host.policy["namespace"], wi, "lost-post")
    notice = handover.handover_root(host.policy) / "agent-requests" / (ref + ".json")
    assert not notice.exists()  # Process died in the real commit -> Host post gap.
    first = handover.resume_agent_request(host, kernel, wi, "lost-post")
    assert first["session_handover_request"] == {
        "ref": ref, "status": "posted", "work_item_id": wi, "request_id": "lost-post",
    }
    assert first["next_action"] == {"agent_action":
        "End this turn now and record nothing more; wait for Host handover. "
        "Posted means notice persisted, not WI continuation."}
    assert first["result"]["original_request_result"]["rollover_request"]["next"] == committed["result"]["original_request_result"]["rollover_request"]["next"]
    original_bytes = notice.read_bytes()
    assert handover.resume_agent_request(host, kernel, wi, "lost-post")["session_handover_request"] == first["session_handover_request"]
    assert notice.read_bytes() == original_bytes
    assert kernel.inspect(Query(wi), host.handle)["work_item"]["local_revision"] == committed["work_item"]["local_revision"]
    assert kernel.inspect(Query(wi), host.handle)["work_item"]["generation"] == 1
    assert not (handover.handover_root(host.policy) / (ref + ".json")).exists()


def test_cli_exact_readback_is_read_only_and_resume_does_not_drain(rig, monkeypatch, capsys):
    import sys
    from harness_rewrite import cli

    _, _, kernel, host, wi, _ = rig
    committed = commit_request_without_notice(rig)
    ref = handover.agent_request_ref(host.policy["namespace"], wi, "lost-post")
    notice = handover.handover_root(host.policy) / "agent-requests" / (ref + ".json")
    monkeypatch.setattr(sys, "argv", [str(entry_of(host))])
    monkeypatch.setattr(cli, "Effects", lambda *a, **k: pytest.fail("exact transport resume must not construct an effects drain"))
    assert cli.main(["inspect", "--wi", wi, "--view", "request", "--request-id", "lost-post"], _host=host) == 0
    answer = json.loads(capsys.readouterr().out)
    assert answer["next_action"] == {"action": "resume", "work_item_id": wi, "request_id": "lost-post"}
    assert not notice.exists()
    assert cli.main(["resume", "--wi", wi, "--request-id", "lost-post"], _host=host) == 0
    answer = json.loads(capsys.readouterr().out)
    assert answer["session_handover_request"]["status"] == "posted"
    assert kernel.inspect(Query(wi), host.handle)["work_item"]["local_revision"] == committed["work_item"]["local_revision"]


def test_notice_post_failure_keeps_original_committed_result_retryable(rig, monkeypatch):
    _, _, kernel, host, wi, _ = rig
    committed = commit_request_without_notice(rig)
    def unavailable(*args):
        raise OSError(errno.EIO, "private diagnostic must not escape")
    monkeypatch.setattr(handover, "post_agent_request", unavailable)
    answer = handover.resume_agent_request(host, kernel, wi, "lost-post")
    assert answer["status"] == "unknown"
    assert answer["error"]["retryable"] is True
    assert answer["error"]["code"] == "rollover_notice_unavailable"
    assert "private diagnostic" not in json.dumps(answer)
    assert answer["next_action"] == {"action": "resume", "work_item_id": wi, "request_id": "lost-post"}
    assert answer["result"]["request_observation"]["state"] == "committed"
    assert kernel.inspect(Query(wi), host.handle)["work_item"]["local_revision"] == committed["work_item"]["local_revision"]


@pytest.mark.parametrize("condition", ["tenant", "conflict", "unsafe_notice", "invalid_json", "permission", "unclassified_io"])
def test_permanent_notice_failure_keeps_commit_without_a_resume_loop(rig, monkeypatch, condition):
    _, _, kernel, host, wi, _ = rig
    commit_request_without_notice(rig)
    ref = handover.agent_request_ref(host.policy["namespace"], wi, "lost-post")
    notice = handover.handover_root(host.policy) / "agent-requests" / (ref + ".json")
    if condition == "tenant":
        host.environment.clear()
    elif condition in {"conflict", "unsafe_notice", "invalid_json"}:
        handover.post_agent_request(host, wi, "lost-post")
        if condition == "conflict":
            record = json.loads(notice.read_bytes())
            record["tenant"] = "another-tenant"
            notice.write_text(json.dumps(record))
        elif condition == "unsafe_notice":
            notice.chmod(0o644)
        else:
            notice.write_text("invalid private JSON")
    else:
        def fail(*args):
            if condition == "permission":
                raise PermissionError(errno.EACCES, "private diagnostic must not escape")
            raise OSError("private diagnostic must not escape")
        monkeypatch.setattr(handover, "post_agent_request", fail)
    existing = notice.read_bytes() if notice.exists() else None
    observed = kernel.inspect(Query(wi, view="request", request_id="lost-post"), host.handle)
    answer = handover.notice_result(host, wi, "lost-post", observed)
    assert answer["status"] == "unknown"  # Host post failed, the original command did commit.
    assert answer["error"]["code"] == "rollover_notice_blocked"
    assert answer["error"]["retryable"] is False
    assert "action" not in answer["next_action"] and "intent" not in answer["next_action"]
    assert "do not repeat execute or resume" in answer["next_action"]["agent_action"]
    assert "private diagnostic" not in json.dumps(answer)
    assert answer["result"]["request_observation"]["state"] == "committed"
    assert answer["result"]["original_request_result"]["work_item_id"] == wi
    if condition in {"tenant", "conflict"}:
        assert answer["error"]["cause_code"] == (
            "host_session_controller_required" if condition == "tenant" else "rollover_notice_conflict")
    assert (notice.read_bytes() if notice.exists() else None) == existing
    assert kernel.inspect(Query(wi), host.handle)["work_item"]["local_revision"] == answer["work_item"]["local_revision"]


def test_cli_commit_then_post_failure_is_repaired_by_exact_resume_without_reexecute(rig, monkeypatch, capsys):
    import sys
    from harness_rewrite import cli

    _, _, kernel, host, wi, _ = rig
    assert kernel.execute(Command("post-failure-frontier", "checkpoint", {"summary": "next", "resources": ["repo"]}, wi), host.handle)["status"] == "local_committed"
    envelope = entry_of(host).parent / "rollover-envelope.json"
    envelope.write_text(json.dumps({"request_id": "cli-post-gap", "intent": "request_rollover",
                                    "work_item_id": wi, "input": {"summary": "same original request"}}))
    monkeypatch.setattr(sys, "argv", [str(entry_of(host))])
    post = handover.post_agent_request
    def failed(*args):
        raise OSError(errno.EINTR, "post interrupted")
    monkeypatch.setattr(handover, "post_agent_request", failed)
    assert cli.main(["execute", "--input", str(envelope)], _host=host) == 0
    uncertain = json.loads(capsys.readouterr().out)
    assert uncertain["status"] == "unknown" and uncertain["error"]["code"] == "rollover_notice_unavailable"
    committed = kernel.inspect(Query(wi, view="request", request_id="cli-post-gap"), host.handle)
    assert committed["result"]["request_observation"]["state"] == "committed"
    revision = committed["work_item"]["local_revision"]
    monkeypatch.setattr(handover, "post_agent_request", post)
    assert cli.main(["resume", "--wi", wi, "--request-id", "cli-post-gap"], _host=host) == 0
    repaired = json.loads(capsys.readouterr().out)
    assert repaired["session_handover_request"]["request_id"] == "cli-post-gap"
    assert "record_work" not in json.dumps(repaired["next_action"])
    assert "record nothing more" in repaired["next_action"]["agent_action"]
    assert kernel.inspect(Query(wi), host.handle)["work_item"]["local_revision"] == revision


def test_cli_rollover_without_wi_returns_the_original_resolved_binding(rig, monkeypatch, capsys):
    import sys
    from harness_rewrite import cli

    _, _, kernel, host, wi, _ = rig
    assert kernel.execute(Command("implicit-frontier", "checkpoint", {"summary": "next", "resources": ["repo"]}, wi), host.handle)["status"] == "local_committed"
    envelope = entry_of(host).parent / "implicit-envelope.json"
    envelope.write_text(json.dumps({"request_id": "implicit-rollover", "intent": "request_rollover",
                                    "input": {"summary": "same original request"}}))
    monkeypatch.setattr(sys, "argv", [str(entry_of(host))])
    assert cli.main(["execute", "--input", str(envelope)], _host=host) == 0
    answer = json.loads(capsys.readouterr().out)
    assert answer["status"] == "local_committed"
    assert answer["request_id"] == "implicit-rollover"
    assert answer["work_item"]["id"] == wi
    assert answer["result"]["original_request_result"]["work_item_id"] == wi
    assert answer["session_handover_request"] == {
        "status": "posted", "ref": handover.agent_request_ref(host.policy["namespace"], wi, "implicit-rollover"),
        "work_item_id": wi, "request_id": "implicit-rollover",
    }


@pytest.mark.parametrize("change", ["tenant", "role", "standalone", "relay"])
def test_exact_resume_requires_actual_relay_producer_profile_and_tenant(rig, change):
    _, _, kernel, host, wi, proc = rig
    commit_request_without_notice(rig)
    if change == "tenant":
        host.environment.clear()
    elif change == "role":
        host.profile["role"] = "verifier"
    elif change == "standalone":
        # A declared standalone profile is never a Relay source, even if its
        # inherited environment happens to contain a tenant.
        host.profile["standalone"] = {"fixture": True}
    else:
        (proc / "101/status").write_text(f"Uid:\t{os.getuid()}\nPPid:\t1\n")
    with pytest.raises(Rejected) as denied:
        handover.resume_agent_request(host, kernel, wi, "lost-post")
    assert denied.value.code == "original_source_required"
    assert not (handover.handover_root(host.policy) / "agent-requests").exists()


def test_exact_resume_does_not_borrow_another_native_sources_identity(rig):
    import hashlib
    _, target, kernel, host, wi, proc = rig
    commit_request_without_notice(rig)
    target("different-source")
    other = NativeHost(entry_of(host).parent / "host-policy.json", proc=proc, pid=102)
    reader = Kernel(Path(host.policy["database"]), other.authenticate,
                    writer_id=writer_identity(hashlib.sha256(entry_of(host).read_bytes()).hexdigest(), other.policy))
    with pytest.raises(Rejected) as denied:
        handover.resume_agent_request(other, reader, wi, "lost-post")
    assert denied.value.code == "original_source_required"
    assert not (handover.handover_root(host.policy) / "agent-requests").exists()


@pytest.mark.parametrize("change", ["actor", "audit"])
def test_exact_resume_refuses_another_attested_actor_or_audit_policy(rig, change):
    import hashlib
    _, _, kernel, host, wi, proc = rig
    committed = commit_request_without_notice(rig)
    policy = json.loads((entry_of(host).parent / "host-policy.json").read_bytes())
    if change == "actor":
        policy["profiles"][0]["actor"] = "another-producer"
    else:
        policy["execution"] = {"mode": "audit", "batch_budget": 8}
    policy_path = entry_of(host).parent / (change + "-host-policy.json")
    policy_path.write_text(json.dumps(policy))
    other = NativeHost(policy_path, proc=proc, pid=101)
    reader = Kernel(Path(policy["database"]), other.authenticate,
                    writer_id=writer_identity(hashlib.sha256(entry_of(host).read_bytes()).hexdigest(), policy))
    assert other.base.actor == ("another-producer" if change == "actor" else host.base.actor)
    assert other.execution["mode"] == ("audit" if change == "audit" else "manual")
    # Both callers are authenticated by their actual fixture policy and native
    # process, rather than a supplied source principal or a fake Kernel result.
    observed = reader.inspect(Query(wi, view="request", request_id="lost-post"), other.handle)
    assert observed["result"]["request_observation"]["state"] == "committed"
    with pytest.raises(Rejected) as denied:
        handover.resume_agent_request(other, reader, wi, "lost-post")
    assert denied.value.code == "original_source_required"
    assert "retired" not in str(denied.value)
    assert not (handover.handover_root(host.policy) / "agent-requests").exists()
    assert kernel.inspect(Query(wi), host.handle)["work_item"]["local_revision"] == committed["work_item"]["local_revision"]


@pytest.mark.parametrize("accepted", [False, True], ids=["prepared", "accepted"])
@pytest.mark.parametrize("existing_notice", [False, True], ids=["missing-notice", "existing-notice"])
def test_exact_resume_after_manual_fence_never_revives_the_old_source(rig, accepted, existing_notice):
    run, target, kernel, host, wi, proc = rig
    commit_request_without_notice(rig)
    ref = handover.agent_request_ref(host.policy["namespace"], wi, "lost-post")
    notice = handover.handover_root(host.policy) / "agent-requests" / (ref + ".json")
    original_bytes = None
    if existing_notice:
        assert handover.post_agent_request(host, wi, "lost-post") == {"ref": ref}
        original_bytes = notice.read_bytes()
    # The real human rollover fixture fences this same original source, and
    # optionally transfers the WI. Leave PID 101 live and fully attestable.
    prepared = run("prepare", 101)
    assert prepared["session_handover"]["prepared"]
    if accepted:
        target(prepared["session_handover"]["target_session_id"])
        assert run("accept", caller=56)["session_handover"]["accepted"]
    assert handover.relay_parent(host.policy, proc, host.native_pid, native_accept=True) == (99, True)
    assert host.authenticate(host.handle).principal() == host.base.principal()
    before = kernel.inspect(Query(wi), host.handle)
    assert not any(cap.get("name") == "local_work" and cap.get("reason") == "current_grant"
                   and cap.get("state") == "available" for cap in before["capabilities"])
    if existing_notice:
        answer = handover.resume_agent_request(host, kernel, wi, "lost-post")
        assert answer["status"] == "read_only"
        assert answer["session_handover_request"] == {
            "ref": ref, "status": "posted", "work_item_id": wi, "request_id": "lost-post",
        }
        assert "record_work" not in json.dumps(answer["next_action"])
        assert "not WI continuation" in answer["next_action"]["agent_action"]
        assert "session_handover" not in answer  # Metadata confirmation, no business continuation.
        assert notice.read_bytes() == original_bytes
    else:
        with pytest.raises(Rejected) as denied:
            handover.resume_agent_request(host, kernel, wi, "lost-post")
        assert denied.value.code == "original_source_required"
        assert "retired" not in str(denied.value)
        assert not notice.exists()
    after = kernel.inspect(Query(wi), host.handle)
    assert after["work_item"]["local_revision"] == before["work_item"]["local_revision"]
    assert after["work_item"]["generation"] == before["work_item"]["generation"]
    assert run("inspect")["session_handover"]["accepted"] is accepted


def test_exact_resume_does_not_post_absent_rejected_or_wrong_wi_request(rig):
    _, _, kernel, host, wi, _ = rig
    # The rejected rollover has no committed rollover_request result.
    assert kernel.execute(Command("rejected-post", "request_rollover", {"summary": "no checkpoint"}, wi), host.handle)["status"] == "rejected"
    for request in ["absent-post", "rejected-post"]:
        answer = handover.resume_agent_request(host, kernel, wi, request)
        assert "session_handover_request" not in answer
    commit_request_without_notice(rig)
    answer = handover.resume_agent_request(host, kernel, "wi_wrong", "lost-post")
    assert "session_handover_request" not in answer
    assert not (handover.handover_root(host.policy) / "agent-requests").exists()
