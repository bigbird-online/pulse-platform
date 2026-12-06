"""Automatic assignment tests; the process stub is not a model or UAT receipt."""

from dataclasses import replace
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness_rewrite.delivery import WORKER_INTENTS
from harness_rewrite.effects import Effects
from harness_rewrite.model import Query, native_session_ref
from harness_rewrite.pi_dispatch import PiDispatch
from harness_rewrite.native_compute import checksum
from tests_rewrite.test_review import produce, ARTIFACT
from tests_rewrite.test_workflow import Rig, BASE, original, error


def configured(tmp_path):
    rig = Rig(tmp_path)
    rig.contexts["owner"] = replace(BASE, verification_actor="native-verifier")
    candidate = produce(rig)

    def worker(artifacts):
        rig.contexts["worker"] = replace(
            BASE,
            actor="worker",
            session="worker",
            allowed_intents=WORKER_INTENTS,
            effect_kinds=frozenset({"verification_dispatch"}),
            artifacts=artifacts,
        )
        return "worker"

    worker(())
    return rig, candidate, worker


def test_fixed_candidate_assignment_and_intention_precede_dispatch(tmp_path):
    rig, candidate, worker = configured(tmp_path)
    view = rig.state()
    item = view["result"]["current_observation"]["candidates"]["items"][0]
    assert item["assignment"]["acknowledged"] is False
    assert item["verification"] is None
    assert view["effects"][0]["status"] == "requested"
    assert "native_session_id" not in view["effects"][0]
    effect = rig.state(handle=worker(()))["effects"][0]
    principal = effect["recipient"]
    assert principal["session"] == native_session_ref(
        BASE.namespace, "native-verifier", effect["native_session_id"], BASE.surface
    )
    data = {"candidate_id": candidate, "assignment_id": item["assignment"]["id"]}
    assert error(rig.send("acknowledge_verification", data)) == "authority_denied"
    rig.contexts["native"] = replace(
        BASE, actor=principal["actor"], session=principal["session"]
    )
    original(rig.send("acknowledge_verification", data, handle="native"))
    assert (
        rig.state()["result"]["current_observation"]["candidates"]["items"][0][
            "verification"
        ]
        is None
    )


def write_session(directory, effect):
    """The assigned native session file an SDK runner would create."""
    config = json.loads((directory / "launch-config.json").read_text())
    selection = config["selection"]
    (
        directory / "session" / ("2026-10-08_" + effect["native_session_id"] + ".jsonl")
    ).write_text(
        "\n".join(
            json.dumps(row)
            for row in [
                {"type": "session", "id": effect["native_session_id"]},
                {
                    "type": "model_change",
                    "provider": selection["provider"],
                    "modelId": selection["model"],
                },
                {
                    "type": "thinking_level_change",
                    "thinkingLevel": selection["thinking"],
                },
                {
                    "type": "custom",
                    "customType": "harness.verification-compute/v1",
                    "data": {
                        "selection": selection,
                        "runner_sha256": config["runner_sha256"],
                        "config_sha256": checksum(
                            (directory / "launch-config.json").read_bytes()
                        ),
                    },
                },
            ]
        )
        + "\n"
    )


@pytest.mark.parametrize("parent_lost_result", [False, True])
def test_uncertain_dispatch_reads_native_session_without_second_launch(
    tmp_path, monkeypatch, parent_lost_result
):
    rig, _, worker = configured(tmp_path)
    root = tmp_path / "dispatch"
    root.mkdir()
    delivery = tmp_path / "delivery"
    delivery.mkdir()
    policy = {
        "dispatch_root": str(root),
        "delivery_root": str(delivery),
        "python": "/canonical/python",
        "node": "/canonical/node",
        "pi_binary": "/existing/pi",
        "agent_config_dir": "/existing/auth",
    }
    launches = []

    def launch(argv, **kwargs):
        launches.append(argv)
        if parent_lost_result:
            raise OSError("parent lost launch result after creating child")
        return SimpleNamespace(pid=123)

    monkeypatch.setattr("harness_rewrite.pi_dispatch.subprocess.Popen", launch)
    adapter = PiDispatch(rig.kernel, policy, worker, rig.wi, tmp_path / "harness.pyz")
    runner = Effects(rig.kernel, adapter, worker)
    runner.drain(rig.wi)
    runner.drain(rig.wi)
    assert len(launches) == 1
    effect = rig.state(handle=worker(()))["effects"][0]
    assert effect["status"] == "unknown"
    directory = root / effect["effect_id"]
    assert (directory / "artifact-0").read_bytes() == ARTIFACT.content
    write_session(directory, effect)
    runner.drain(rig.wi)
    assert len(launches) == 1
    assert rig.state()["effects"][0]["status"] == "observed_success"
    candidate = rig.state()["result"]["current_observation"]["candidates"]["items"][0]
    assert candidate["assignment"]["acknowledged"] is False
    assert candidate["verification"] is None
    assert launches[0][0] == policy["python"]
    assert "native_launch" in launches[0][4]
    config = json.loads((directory / "launch-config.json").read_text())
    assert config["runner"] == "pi-sdk/v1"
    assert config["selection"]["model"] == "gpt-6.2-sol"
    assert len(config["argv"]) == 2
    assert not (directory / "spawn.json").exists()  # Only the real child writes it.
    assert Path(directory / "candidate.json").exists()


def test_empty_spawn_proof_is_a_pre_exec_failure_only_without_procfs(tmp_path, monkeypatch):
    rig, _, worker = configured(tmp_path)
    root = tmp_path / "dispatch"
    root.mkdir()
    policy = {
        "dispatch_root": str(root),
        "delivery_root": str(tmp_path),
        "python": "/canonical/python",
        "node": "/canonical/node",
        "pi_binary": "/existing/pi",
        "agent_config_dir": "/existing/auth",
    }
    monkeypatch.setattr(
        "harness_rewrite.pi_dispatch.subprocess.Popen", lambda *a, **k: None
    )
    adapter = PiDispatch(rig.kernel, policy, worker, rig.wi, tmp_path / "harness.pyz")
    Effects(rig.kernel, adapter, worker).drain(rig.wi)
    effect = rig.state(handle=worker(()))["effects"][0]
    directory = root / effect["effect_id"]
    # Wrapper created spawn.json, then failed before writing it (no exec).
    (directory / "spawn.json").write_bytes(b"")
    # With procfs a paused older wrapper may still write and exec: no proof.
    monkeypatch.setattr("harness_rewrite.pi_dispatch.empty_proof_unspawned", lambda: False)
    assert adapter.readback(effect) == (
        "unknown", {"reason": "native_dispatch_not_yet_observed"}
    )
    # Without procfs (macOS) an older wrapper's stamp always failed before its write.
    monkeypatch.setattr("harness_rewrite.pi_dispatch.empty_proof_unspawned", lambda: True)
    assert adapter.readback(effect) == (
        "failure",
        {"reason": "native_launcher_failed_before_exec", "model_invoked": False},
    )
    write_session(directory, effect)
    assert adapter.readback(effect)[0] == "success"


def compute(model, thinking):
    return {"provider": "openai-codex", "model": model, "thinking": thinking, "tools": ["read", "bash"]}


POLICY = {"python": "/canonical/python", "node": "/canonical/node",
          "pi_binary": "/existing/pi", "agent_config_dir": "/existing/auth"}
EARLIER, LATER = compute("gpt-6.1-sol", "medium"), compute("gpt-6.2-sol", "high")


def recording(monkeypatch, *, lost=False):
    """Record what every native launch (dispatch or continuation) would run:
    the manifest digest handed to the wrapper and the files it would read."""
    from harness_rewrite.pi_dispatch import MANIFEST_ENV, intact

    launches = []

    def launch(argv, cwd=None, env=None, **kwargs):
        root = Path(cwd)
        config = root / "launch-config.json"
        raw = config.read_bytes() if config.is_file() and not config.is_symlink() else b""
        try:
            parsed = json.loads(raw)
            inputs = parsed["inputs"]
            whole = all(intact(root / name, sha) for name, sha in inputs.items())
        except (ValueError, KeyError, TypeError):
            parsed, whole = None, False
        launches.append({"manifest": env.get(MANIFEST_ENV), "config_sha256": checksum(raw),
                         "selection": (parsed or {}).get("selection"), "inputs_intact": whole,
                         "continuation": len(argv) == 8})
        if lost:
            raise OSError("parent lost the launch result")
        return SimpleNamespace(pid=123)

    monkeypatch.setattr("harness_rewrite.pi_dispatch.subprocess.Popen", launch)
    return launches


def dispatching(tmp_path, monkeypatch, *, lost=True):
    """A rig whose verifier dispatch is about to begin, and adapters per policy."""
    rig, _, worker = configured(tmp_path)
    root = tmp_path / "dispatch"
    root.mkdir()
    launches = recording(monkeypatch, lost=lost)

    def adapter(selection):
        return PiDispatch(rig.kernel, {**POLICY, "dispatch_root": str(root), "delivery_root": str(tmp_path),
                                       "verification_compute": selection},
                          worker, rig.wi, tmp_path / "harness.pyz")

    return rig, worker, adapter, root, launches


def manifest_of(rig, worker):
    effect = rig.state(handle=worker(()))["effects"][0]
    return effect, effect["launch"]["config"]["sha256"]


def launched_exactly(launches, sha):
    """Every launch ran the journal manifest `sha`, with every input intact."""
    for launch in launches:
        assert launch == {**launch, "manifest": sha, "config_sha256": sha, "inputs_intact": True}


def test_first_begin_records_the_launch_manifest_in_the_journal(tmp_path, monkeypatch):
    rig, worker, adapter, root, launches = dispatching(tmp_path, monkeypatch)
    Effects(rig.kernel, adapter(EARLIER), worker).drain(rig.wi)
    effect, sha = manifest_of(rig, worker)
    directory = root / effect["effect_id"]
    raw = (directory / "launch-config.json").read_bytes()
    config = json.loads(raw)
    assert checksum(raw) == sha and config["selection"] == EARLIER
    assert config["inputs"] == {name: checksum((directory / name).read_bytes())
                                for name in ("candidate.json", "instructions.txt", "artifact-0")}
    assert effect["launch"]["instructions"]["sha256"] == config["inputs"]["instructions.txt"]
    assert {key: config[key] for key in ("effect_id", "candidate_id", "assignment_id", "native_session_id")} == {
        key: effect[key] for key in ("effect_id", "candidate_id", "assignment_id", "native_session_id")}
    assert len(launches) == 1
    launched_exactly(launches, sha)
    assert json.loads((directory / "launch.json").read_bytes())["manifest_sha256"] == sha


@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("stage", ["after_attempt", "after_send", "after_readback", "before_observation"])
def test_crash_at_any_point_launches_the_first_manifest_once(tmp_path, monkeypatch, stage, changed):
    rig, worker, adapter, root, launches = dispatching(tmp_path, monkeypatch, lost=False)
    crashed = []

    def fault(at):
        if at == stage and not crashed:
            crashed.append(at)
            raise RuntimeError("crash at " + at)

    selection = EARLIER
    for _ in range(6):
        try:
            Effects(rig.kernel, adapter(selection), worker, fault=fault).drain(rig.wi)
        except RuntimeError:
            selection = LATER if changed else EARLIER  # The deployment switched in between.
    effect, sha = manifest_of(rig, worker)
    assert crashed == [stage]
    assert len(launches) == 1
    launched_exactly(launches, sha)
    assert launches[0]["selection"] == EARLIER
    write_session(root / effect["effect_id"], effect)
    Effects(rig.kernel, adapter(selection), worker).drain(rig.wi)
    assert rig.state()["effects"][0]["status"] == "observed_success" and len(launches) == 1


def test_a_later_policy_relaunches_the_recorded_manifest_after_an_interruption(tmp_path, monkeypatch):
    rig, worker, adapter, root, launches = dispatching(tmp_path, monkeypatch)
    Effects(rig.kernel, adapter(EARLIER), worker).drain(rig.wi)
    effect, sha = manifest_of(rig, worker)
    directory = root / effect["effect_id"]
    (directory / "launch.json").unlink()  # Interrupted before the launch request.
    (directory / "launch-config.json").write_bytes(b"{}")
    launches.clear()
    runner = Effects(rig.kernel, adapter(LATER), worker)
    runner.drain(rig.wi)
    assert rig.state(handle=worker(()))["effects"][0]["status"] == "observed_absence" and not launches
    runner.drain(rig.wi)
    assert len(launches) == 1 and launches[0]["selection"] == EARLIER
    launched_exactly(launches, sha)
    assert manifest_of(rig, worker)[1] == sha


def test_launched_runner_pre_model_failure_reads_back_as_failure(tmp_path, monkeypatch):
    rig, worker, adapter, root, launches = dispatching(tmp_path, monkeypatch)
    Effects(rig.kernel, adapter(EARLIER), worker).drain(rig.wi)
    effect, _ = manifest_of(rig, worker)
    (root / effect["effect_id"] / "runner-result.json").write_text(json.dumps(
        {"phase": "pre_model_failure", "reason": "model_not_in_catalog", "model_invoked": False}))
    assert adapter(LATER).readback(effect) == (
        "failure", {"reason": "model_not_in_catalog", "model_invoked": False})


def test_a_session_of_another_configuration_is_a_failure_that_never_denies_a_model(
    tmp_path, monkeypatch
):
    rig, worker, adapter, root, launches = dispatching(tmp_path, monkeypatch)
    Effects(rig.kernel, adapter(EARLIER), worker).drain(rig.wi)
    effect, _ = manifest_of(rig, worker)
    directory = root / effect["effect_id"]
    config = json.loads((directory / "launch-config.json").read_bytes())
    (directory / "launch-config.json").write_text(json.dumps({**config, "selection": LATER}))
    write_session(directory, effect)  # A process that ran the rewritten configuration.
    assert adapter(EARLIER).readback(effect) == ("failure", {"reason": "launched_configuration_differs"})


def test_a_runner_neither_present_nor_installed_is_not_launched(tmp_path, monkeypatch):
    rig, worker, adapter, root, launches = dispatching(tmp_path, monkeypatch)
    Effects(rig.kernel, adapter(EARLIER), worker).drain(rig.wi)
    effect, _ = manifest_of(rig, worker)
    directory = root / effect["effect_id"]
    (directory / "launch.json").unlink()
    (directory / "verifier-runner.mjs").write_bytes(b"// damaged")
    launches.clear()
    monkeypatch.setattr("harness_rewrite.pi_dispatch.runner_bytes", lambda: b"// another installed runner")
    runner = Effects(rig.kernel, adapter(EARLIER), worker)
    runner.drain(rig.wi)
    runner.drain(rig.wi)
    effect = rig.state(handle=worker(()))["effects"][0]
    assert effect["observations"][-1]["details"] == {"reason": "sealed_runner_unavailable", "model_invoked": False}
    assert not launches and not (directory / "launch.json").exists()


# Phases of a dispatch directory, and the files (cache and evidence) each holds.
PHASES = ("unlaunched", "requested", "spawned", "session")
FILES = ("launch-config.json", "candidate.json", "instructions.txt", "artifact-0", "verifier-runner.mjs",
         ".preparation.lock", "launch.json", "spawn.json", "runner-result.json", "session")
DAMAGES = ("delete", "truncate", "array", "other", "symlink")


def into_phase(rig, worker, root, effect, phase):
    directory = root / effect["effect_id"]
    if phase == "unlaunched":
        (directory / "launch.json").unlink()
        (directory / "native-output.jsonl").unlink()
    if phase in {"spawned", "session"}:
        (directory / "spawn.json").write_text(json.dumps({
            "effect_id": effect["effect_id"], "native_session_id": effect["native_session_id"],
            "process": {"pid": 42, "start_ticks": "123", "boot": "old-boot"}}))
    if phase == "session":
        write_session(directory, effect)
    return directory


def session_file(directory, effect):
    return directory / "session" / ("2026-10-08_" + effect["native_session_id"] + ".jsonl")


@pytest.fixture(scope="module")
def other_dispatch(tmp_path_factory):
    """Every file of another dispatch, launched under another selection. Its
    rig is built like the tested one, so its files also name the same
    assignment: only the journal manifest tells them apart."""
    tmp_path = tmp_path_factory.mktemp("other")
    monkeypatch = pytest.MonkeyPatch()
    try:
        rig, worker, adapter, root, _ = dispatching(tmp_path, monkeypatch)
        Effects(rig.kernel, adapter(LATER), worker).drain(rig.wi)
        effect = rig.state(handle=worker(()))["effects"][0]
        directory = into_phase(rig, worker, root, effect, "session")
        (directory / "runner-result.json").write_text('{"phase": "prompt_completed", "model_invoked": true}')
    finally:
        monkeypatch.undo()
    files = {name: directory / name for name in FILES if name != "session"}
    files["session"] = session_file(directory, effect)
    return files


def allowed(result):
    """Only the outcomes of the recovery table, with their claims."""
    outcome, details = result
    assert outcome in {"absence", "success", "failure", "unknown"}, result
    if outcome == "absence":
        assert details == {"reason": "no_original_launch_intention"}
    if outcome == "success":
        assert details["reason"] == "assigned_native_session_observed"
    if outcome == "failure":
        assert (details in ({"reason": "launched_configuration_differs"},
                            {"reason": "verifier_inputs_differ"},
                            {"reason": "verifier_inputs_changed_during_run"})
                or details.get("model_invoked") is False)


@pytest.mark.parametrize("damage", DAMAGES)
@pytest.mark.parametrize("name", FILES)
@pytest.mark.parametrize("phase", PHASES)
def test_a_damaged_dispatch_cache_never_launches_another_configuration(
    tmp_path, monkeypatch, other_dispatch, phase, name, damage
):
    from harness_rewrite.verifier_recovery import recover

    rig, worker, adapter, root, launches = dispatching(tmp_path, monkeypatch)
    Effects(rig.kernel, adapter(EARLIER), worker).drain(rig.wi)
    effect, sha = manifest_of(rig, worker)
    directory = into_phase(rig, worker, root, effect, phase)
    launches.clear()
    target = session_file(directory, effect) if name == "session" else directory / name
    foreign = other_dispatch[name]
    before = foreign.read_bytes()
    if damage == "delete":
        if target.exists():
            target.unlink()
    elif damage == "truncate":
        target.write_bytes(target.read_bytes()[:20] if target.exists() else b"")
    elif damage == "array":
        target.write_bytes(b"[]")
    elif damage == "other":
        target.write_bytes(before)
    else:
        if os.path.lexists(target):
            target.unlink()
        target.symlink_to(foreign)
    proc = tmp_path / "proc"
    (proc / "sys/kernel/random").mkdir(parents=True)
    (proc / "sys/kernel/random/boot_id").write_text("new-boot")
    later = adapter(LATER)
    allowed(later.readback(effect))
    if phase == "session" and name != "session":
        # The verdict comes from the journal manifest and the session alone.
        assert later.readback(effect)[0] == "success"
    for _ in range(3):
        Effects(rig.kernel, later, worker).drain(rig.wi)
        recover(later, proc=proc)
    for observation in rig.state(handle=worker(()))["effects"][0]["observations"]:
        allowed((observation["outcome"], observation["details"]))
    launched_exactly(launches, sha)
    assert all(launch["selection"] == EARLIER for launch in launches)
    dispatched = [launch for launch in launches if not launch["continuation"]]
    if phase != "unlaunched" and not (phase == "requested" and name == "launch.json" and damage == "delete"):
        assert not dispatched  # Evidence of a launch request is never relaunched by dispatch.
    assert len(dispatched) <= 1
    assert foreign.read_bytes() == before  # Nothing is written through a link.


def begin(rig, worker, effect, request, manifest=(), captured=None):
    from harness_rewrite.model import Command

    data = {"effect_id": effect["effect_id"]}
    if manifest:
        data["launch"] = {"config": manifest[0].reference(), "instructions": manifest[1].reference()}
    return rig.kernel.execute(Command(request, "begin_effect", data, rig.wi),
                              worker(tuple(manifest) if captured is None else captured))


def test_the_kernel_keeps_the_first_launch_manifest_of_an_effect(tmp_path, monkeypatch):
    from harness_rewrite.kernel import Kernel

    rig, worker, adapter, root, _ = dispatching(tmp_path, monkeypatch)
    effect = rig.state(handle=worker(()))["effects"][0]
    first, second = adapter(EARLIER).manifest(effect, 1), adapter(LATER).manifest(effect, 2)
    assert first[0].content != second[0].content
    attempt = original(begin(rig, worker, effect, "begin-1", first))["attempt_id"]
    Effects(rig.kernel, adapter(EARLIER), worker)._observe(
        rig.wi, effect, attempt, "absence", {"reason": "no_original_launch_intention"})
    original(begin(rig, worker, effect, "begin-2", second))
    recorded = {"config": first[0].reference(), "instructions": first[1].reference()}
    assert rig.state(handle=worker(()))["effects"][0]["launch"] == recorded
    # The journal replays to the same manifest.
    reopened = Kernel(tmp_path / "journal.sqlite", rig.contexts.__getitem__,
                      clock=lambda: "2026-10-07T00:00:00Z")
    assert reopened.inspect(Query(rig.wi), worker(()))["effects"][0]["launch"] == recorded


def test_a_begin_without_a_manifest_keeps_the_earlier_effect_shape(tmp_path, monkeypatch):
    rig, worker, adapter, root, _ = dispatching(tmp_path, monkeypatch)
    effect = rig.state(handle=worker(()))["effects"][0]
    original(begin(rig, worker, effect, "begin-1"))
    assert "launch" not in rig.state(handle=worker(()))["effects"][0]


def test_the_kernel_refuses_a_manifest_it_did_not_capture_or_of_another_assignment(tmp_path, monkeypatch):
    from harness_rewrite.model import ArtifactInput, encoded

    rig, worker, adapter, root, _ = dispatching(tmp_path, monkeypatch)
    effect = rig.state(handle=worker(()))["effects"][0]
    manifest = adapter(EARLIER).manifest(effect, 1)
    assert error(begin(rig, worker, effect, "uncaptured", manifest, captured=manifest[1:])) == "source_invalid"
    other = encoded({**json.loads(manifest[0].content), "native_session_id": "another"})
    forged = (ArtifactInput(manifest[0].object, checksum(other), other), manifest[1])
    assert error(begin(rig, worker, effect, "forged", forged)) == "invalid_input"
    assert rig.state(handle=worker(()))["effects"][0]["attempts"] == []
