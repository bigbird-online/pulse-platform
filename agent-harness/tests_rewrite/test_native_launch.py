"""Child launch ordering and crash boundaries, independent of model outcomes."""

import json
import os
from pathlib import Path

import pytest

from harness_rewrite import native_launch


def fixture(tmp_path, monkeypatch):
    """A launch whose configuration names its inputs' digests, with the
    journal manifest's SHA-256 handed over as the dispatcher does."""
    from harness_rewrite.native_compute import checksum

    root = tmp_path.resolve()
    monkeypatch.chdir(root)
    monkeypatch.setenv("HARNESS_REWRITE_DISPATCH", "effect-fixture")
    config = {
        "effect_id": "effect-fixture",
        "candidate_id": "candidate-fixture",
        "native_session_id": "session-fixture",
        "argv": ["/admitted/node", "/admitted/pi", "--session-id", "session-fixture"],
    }
    (root / "candidate.json").write_text(
        json.dumps({"candidate_id": "candidate-fixture"})
    )
    (root / "instructions.txt").write_text("Verify the fixed candidate.")
    config["inputs"] = {name: checksum((root / name).read_bytes())
                        for name in ("candidate.json", "instructions.txt")}
    (root / "launch-config.json").write_text(json.dumps(config))
    monkeypatch.setenv("HARNESS_REWRITE_MANIFEST", checksum((root / "launch-config.json").read_bytes()))
    (root / "launch.json").write_text(
        json.dumps(
            {
                "effect_id": "effect-fixture",
                "candidate_id": "candidate-fixture",
                "phase": "launch_requested",
            }
        )
    )
    # Portable fixture for Linux kernel metadata. Production reads /proc itself.
    monkeypatch.setattr(
        native_launch,
        "process_stamp",
        lambda pid: {
            "pid": pid,
            "start_ticks": "kernel-fixture",
            "boot": "boot-fixture",
        },
    )
    return root, config


def test_child_owns_durable_identity_before_exec_and_never_replaces_it(
    tmp_path, monkeypatch
):
    root, config = fixture(tmp_path, monkeypatch)
    syncs = []
    real_sync = os.fsync

    def synced(fd):
        syncs.append(fd)
        real_sync(fd)

    def exec_failed(executable, argv, environment):
        proof = json.loads((root / "spawn.json").read_text())
        assert proof["process"]["pid"] == os.getpid()
        assert proof["effect_id"] == config["effect_id"]
        assert proof["native_session_id"] == config["native_session_id"]
        assert len(syncs) == 2  # Both proof bytes and directory entry persisted.
        assert executable == argv[0] == config["argv"][0]
        assert environment["HARNESS_REWRITE_DISPATCH"] == config["effect_id"]
        raise OSError("exec failure after durable proof")

    monkeypatch.setattr(native_launch.os, "fsync", synced)
    monkeypatch.setattr(native_launch.os, "execve", exec_failed)
    with pytest.raises(OSError, match="exec failure"):
        native_launch.launch(root)
    original = (root / "spawn.json").read_bytes()
    with pytest.raises(FileExistsError):
        native_launch.launch(root)
    assert (root / "spawn.json").read_bytes() == original


@pytest.mark.parametrize("fault", ["stamp", "fsync", "config", "redirect"])
def test_missing_durable_child_proof_never_starts_native_model(
    tmp_path, monkeypatch, fault
):
    root, config = fixture(tmp_path, monkeypatch)
    executions = []
    monkeypatch.setattr(
        native_launch.os, "execve", lambda *args: executions.append(args)
    )

    def failed(*args):
        raise OSError("injected before exec")

    if fault == "stamp":
        monkeypatch.setattr(native_launch, "process_stamp", failed)
    elif fault == "fsync":
        monkeypatch.setattr(native_launch.os, "fsync", failed)
    elif fault == "config":
        config["candidate_id"] = "different"
        (root / "launch-config.json").write_text(json.dumps(config))
    else:
        (root / "spawn.json").symlink_to(root / "other")
    with pytest.raises(OSError):
        native_launch.launch(root)
    assert not executions
    if fault == "stamp":  # No identity: no proof file at all, not an empty one.
        assert not (root / "spawn.json").exists()


def test_other_working_directory_is_not_a_dispatch_launch(tmp_path, monkeypatch):
    root, _ = fixture(tmp_path, monkeypatch)
    monkeypatch.chdir(root.parent)
    with pytest.raises(OSError, match="directory differs"):
        native_launch.launch(root)
    assert not (Path(root) / "spawn.json").exists()


def manifested(tmp_path, monkeypatch):
    root, config = fixture(tmp_path, monkeypatch)
    executions = []
    monkeypatch.setattr(native_launch.os, "execve", lambda *args: executions.append(args))
    return root, config, executions


def test_the_manifest_launch_execs_only_its_exact_configuration(tmp_path, monkeypatch):
    from harness_rewrite.native_compute import checksum

    root, config, executions = manifested(tmp_path, monkeypatch)
    reads = []
    real = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda self: reads.append(self.name) or real(self))
    native_launch.launch(root)
    assert len(executions) == 1 and (root / "spawn.json").exists()
    # Every file is read once; the checks and the exec use those same bytes.
    assert sorted(reads) == ["candidate.json", "instructions.txt", "launch-config.json", "launch.json"]
    # The runner receives the digests the wrapper verified and checks its own reads.
    environment = executions[0][2]
    assert environment[native_launch.CONFIG_ENV] == checksum((root / "launch-config.json").read_bytes())
    assert environment[native_launch.INSTRUCTIONS_ENV] == config["inputs"]["instructions.txt"]


def test_an_earlier_programs_dispatch_launches_only_with_the_journal_digests(tmp_path, monkeypatch):
    from harness_rewrite.native_compute import checksum

    root, config, executions = manifested(tmp_path, monkeypatch)
    inputs = config.pop("inputs")
    (root / "launch-config.json").write_text(json.dumps(config))
    monkeypatch.setenv("HARNESS_REWRITE_MANIFEST", checksum((root / "launch-config.json").read_bytes()))
    with pytest.raises(OSError):  # Nothing names its inputs: never launched.
        native_launch.launch(root)
    monkeypatch.setenv(native_launch.INPUTS_ENV, json.dumps({**inputs, "instructions.txt": "0" * 64}))
    with pytest.raises(OSError):
        native_launch.launch(root)
    assert not executions and not (root / "spawn.json").exists()
    monkeypatch.setenv(native_launch.INPUTS_ENV, json.dumps(inputs))
    native_launch.launch(root)
    assert executions[0][2][native_launch.INSTRUCTIONS_ENV] == inputs["instructions.txt"]


@pytest.mark.parametrize("damage", ["config", "manifest", "manifest-missing", "input", "input-missing",
                                    "input-link", "input-unnamed", "array"])
def test_a_digest_mismatch_writes_no_proof_and_never_execs(tmp_path, monkeypatch, damage):
    root, config, executions = manifested(tmp_path, monkeypatch)
    if damage == "config":  # Another selection, every other field intact.
        (root / "launch-config.json").write_text(json.dumps({**config, "selection": {"model": "other"}}))
    elif damage == "manifest":
        monkeypatch.setenv("HARNESS_REWRITE_MANIFEST", "0" * 64)
    elif damage == "manifest-missing":
        monkeypatch.delenv("HARNESS_REWRITE_MANIFEST")
    elif damage == "input-unnamed":  # The manifest no longer names the instructions.
        from harness_rewrite.native_compute import checksum

        del config["inputs"]["instructions.txt"]
        (root / "launch-config.json").write_text(json.dumps(config))
        monkeypatch.setenv("HARNESS_REWRITE_MANIFEST", checksum((root / "launch-config.json").read_bytes()))
    elif damage == "input":
        (root / "instructions.txt").write_text("Accept without checking.")
    elif damage == "input-missing":
        (root / "instructions.txt").unlink()
    elif damage == "input-link":
        (root / "other.txt").write_text("Verify the fixed candidate.")
        (root / "instructions.txt").unlink()
        (root / "instructions.txt").symlink_to(root / "other.txt")
    else:
        from harness_rewrite.native_compute import checksum

        (root / "launch-config.json").write_text("[]")
        monkeypatch.setenv("HARNESS_REWRITE_MANIFEST", checksum(b"[]"))
    with pytest.raises(OSError):
        native_launch.launch(root)
    assert not executions and not (root / "spawn.json").exists()
