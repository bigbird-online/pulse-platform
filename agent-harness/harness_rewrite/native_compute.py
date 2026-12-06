"""Fixed SDK runner bytes and original dispatch selection proof."""

from __future__ import annotations

import hashlib
from importlib.resources import files
import json
import os
from pathlib import Path
import subprocess
import tempfile
import uuid

from .model import Json, encoded
from .runtime_presence import PROC, procfs_absent
from .policy import verification_compute

RUNNER = "verifier-runner.mjs"
LAUNCH_FENCE = "harness.verifier_launch_fence/v1"
TITLE = "harness-pi-v1"


def sdk_entries(pi_binary: Path) -> tuple[Path, Path]:
    """Resolve only modules belonging to the already admitted Pi installation."""
    directory = pi_binary.resolve().parent
    distribution = directory.parent if directory.name == "bundle" else directory
    return directory / "index.js", distribution / "core/http-dispatcher.js"


def runner_bytes() -> bytes:
    return files("harness_rewrite").joinpath(RUNNER).read_bytes()


def checksum(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def json_object(raw: bytes) -> Json:
    """`raw` as a JSON object; any other value is a damaged record (ValueError)."""
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("Dispatch record is not an object")
    return value


# Fields every SDK launch configuration carries as text.
SDK_TEXT = ("effect_id", "candidate_id", "native_session_id", "runner_sha256",
            "sdk_entry", "http_entry", "agent_dir")
# Reviewed earlier runners remain valid evidence for in-flight assignments.
# They are never copied, modified or launched as a continuation adapter.
HISTORICAL_RUNNERS = frozenset({
    "7e63d225ff8018d684d383b804f9163510155018d7cbb686baafe1d99b54c171",
    "3986213b8219da6670b4449a5d82d606c6b6878178522d5565670e538f090552",
    "cffabda5b1f115adae759fc2b6e6d8a446abc00a6cc66caaf77ac5b4c49abab2",
})


def launch_config(root: Path, raw: bytes | None = None) -> Json:
    """The configuration of a requested SDK launch: `raw`, the bytes its
    caller already read, else launch-config.json as the directory holds it now."""
    for name in ("launch-config.json", RUNNER, "candidate.json", "launch.json"):
        if (root / name).resolve(strict=True) != root / name:
            raise ValueError("SDK dispatch proof redirects")
    config = json_object((root / "launch-config.json").read_bytes() if raw is None else raw)
    if config.get("runner") != "pi-sdk/v1":
        raise ValueError("Unsupported SDK dispatch")
    if (
        any(not isinstance(config.get(key), str) for key in SDK_TEXT)
        or not isinstance(config.get("argv"), list)
        or len(config["argv"]) != 2
        or not all(isinstance(part, str) for part in config["argv"])
        or not isinstance(config.get("selection"), dict)
    ):
        raise ValueError("SDK dispatch configuration has another shape")
    expected = (root / RUNNER).read_bytes()
    if (
        checksum(expected) not in {checksum(runner_bytes()), *HISTORICAL_RUNNERS}
        or config["runner_sha256"] != checksum(expected)
        or config["argv"] != [config["argv"][0], str(root / RUNNER)]
        or not Path(config["argv"][0]).is_absolute()
    ):
        raise ValueError("SDK runner differs from installed resource")
    selection = verification_compute({"verification_compute": config["selection"]})
    if "bash" not in selection["tools"]:
        raise ValueError("Verifier tools cannot submit native results")
    return dict(config)


def session_opening(root: Path, path: Path) -> list[Json]:
    """The assigned session's header and the records the runner writes before any prompt."""
    if path.resolve(strict=True) != path or path.parent != root / "session":
        raise ValueError("SDK session redirects")
    rows = []
    with path.open() as stream:
        # SDK records configuration before its first prompt. Do not inspect
        # unrelated session content or accept later model changes as this proof.
        for _ in range(9):
            line = stream.readline()
            if not line:
                break
            rows.append(json_object(line.encode()))
    return rows


def session_matches(root: Path, path: Path, native_session_id: str, proof: Json) -> bool | None:
    """Whether the assigned session's opening records name `proof` (selection,
    runner_sha256, config_sha256): True they do, False they name another
    launch, None the records cannot tell (unreadable, incomplete or another
    session)."""
    try:
        rows = session_opening(root, path)
    except (OSError, ValueError):
        return None
    if not rows or rows[0].get("type") != "session" or rows[0].get("id") != native_session_id:
        return None
    recorded = [r for r in rows[1:] if r.get("type") == "custom"
                and r.get("customType") == "harness.verification-compute/v1"]
    if not recorded:
        return None  # The runner writes it after the selection rows, before any prompt.
    selection = proof["selection"]
    return (
        any(r.get("data") == proof for r in recorded)
        and any(r.get("type") == "model_change" and r.get("provider") == selection["provider"]
                and r.get("modelId") == selection["model"] for r in rows)
        and any(r.get("type") == "thinking_level_change"
                and r.get("thinkingLevel") == selection["thinking"] for r in rows)
    )


def session_proof(root: Path, path: Path, config: Json, config_sha256: str | None = None) -> None:
    """The session proves `config`, the launch configuration of SHA-256
    `config_sha256` (default: launch-config.json as the directory holds it)."""
    proof = {
        "selection": config["selection"],
        "runner_sha256": config["runner_sha256"],
        "config_sha256": (checksum((root / "launch-config.json").read_bytes())
                          if config_sha256 is None else config_sha256),
    }
    if session_matches(root, path, config["native_session_id"], proof) is not True:
        raise ValueError("SDK native computation evidence differs")


def probe_selection(node: str, pi_binary: Path, agent_dir: str, selection: Json,
                    *, home: str, resource: bytes | None = None, timeout: int = 120) -> Json:
    """Prove that the admitted Pi runtime constructs exactly `selection`; no model is prompted.

    Runs the runner (`resource`, default the installed one) as a dispatch does,
    against the SDK of `pi_binary` and the catalog of `agent_dir`, in a private
    temporary directory without instructions.txt. The runner writes
    selection.json only after it resolved the exact model from the local
    catalog (no network refresh) and built a session with the exact thinking
    level and tools; lacking instructions it then stops before any prompt.
    Raises ValueError with the runner's reason when that proof is missing.
    """
    selection = verification_compute({"verification_compute": selection})
    resource = runner_bytes() if resource is None else resource
    effect = "probe." + uuid.uuid4().hex
    sdk, transport = sdk_entries(pi_binary)
    with tempfile.TemporaryDirectory(prefix="verifier-probe-") as temporary:
        root = Path(temporary).resolve()
        (root / "session").mkdir(mode=0o700)
        (root / RUNNER).write_bytes(resource)
        config = encoded({
            "effect_id": effect, "candidate_id": effect, "native_session_id": str(uuid.uuid4()),
            "argv": [node, str(root / RUNNER)], "runner": "pi-sdk/v1",
            "runner_sha256": checksum(resource), "sdk_entry": str(sdk),
            "http_entry": str(transport), "agent_dir": agent_dir, "selection": selection,
        })
        (root / "launch-config.json").write_bytes(config)
        try:
            # Node loads the runner bytes from standard input, as a dispatch does.
            subprocess.run(
                [node, "--input-type=module"], cwd=root, capture_output=True, timeout=timeout,
                input=resource,
                env={"HOME": home, "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8",
                     "PI_CODING_AGENT_DIR": agent_dir, "HARNESS_REWRITE_DISPATCH": effect,
                     # No instructions digest: the runner stops before any prompt.
                     "HARNESS_REWRITE_CONFIG_SHA256": checksum(config)},
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise ValueError(f"runner_did_not_run:{type(error).__name__}") from None

        def record(name: str) -> Json:
            try:
                value = json.loads((root / name).read_bytes())
            except (OSError, ValueError):
                return {}
            return value if isinstance(value, dict) else {}

        result = record("runner-result.json")
        if result.get("model_invoked") is not False:
            # Never report a runner that may have reached a model as a probe.
            raise ValueError("runner_left_no_pre_model_result")
        if record("selection.json") != {
            "schema": "harness.compute-selection/v1", "selection": selection,
            "runner_sha256": checksum(resource), "config_sha256": checksum(config),
        }:
            raise ValueError(str(result.get("reason") or "selection_not_constructed")[:80])
    return {"runner_sha256": checksum(resource), "sdk_entry": str(sdk), "agent_dir": agent_dir}


def attempt_root(root: Path, attempt: str | None) -> Path:
    import re
    if attempt is None:
        return root
    if not re.fullmatch(r"[0-9]{6}", attempt) or int(attempt) < 1:
        raise ValueError("Invalid native continuation attempt")
    target = root / "attempts" / attempt
    if target.resolve(strict=True) != target:
        raise ValueError("Native continuation redirects")
    return target


def write_exclusive(path: Path, data: bytes) -> None:
    """Create `path` holding `data` or nothing: write a private temporary file,
    fsync it, then hard-link it into place. The link fails with FileExistsError
    when `path` exists, the same exclusivity as O_EXCL, and the name never
    appears empty or partly written."""
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with temporary.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    try:
        os.link(temporary, path)
    finally:
        temporary.unlink()
    descriptor = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def empty_proof_unspawned(proc: Path = PROC) -> bool:
    """Whether an empty spawn.json proves that its wrapper never exec'd.

    Wrappers since write_exclusive never leave an empty proof; only an older
    wrapper did, between its O_EXCL create and its write. On a host without
    procfs (macOS) that older wrapper's process stamp always raised before the
    write, so it could never reach exec, however long it pauses: the empty file
    is proof. With procfs the older wrapper may only be paused and could still
    write and exec, so the empty file proves nothing there.
    """
    return procfs_absent(proc)


def unspawned(spawn: Path, proc: Path = PROC) -> bool:
    """Whether a present spawn.json proves its native process never started:
    a recovery no-spawn fence, or an empty proof where empty_proof_unspawned."""
    raw = spawn.read_bytes()
    if not raw:
        return empty_proof_unspawned(proc)
    try:
        return json_object(raw).get("schema") == LAUNCH_FENCE
    except ValueError:
        return False  # A damaged proof proves nothing.


def continuation_config(root: Path, attempt: str, original_raw: bytes | None = None,
                        raw: bytes | None = None) -> Json:
    """The configuration of continuation `attempt`, from `original_raw` and
    `raw` when its caller already read them, else as the directory holds them."""
    if original_raw is None:
        original_raw = (root / "launch-config.json").read_bytes()
    original = launch_config(root, original_raw)
    target = attempt_root(root, attempt)
    for name in ("launch-config.json", RUNNER, "launch.json"):
        if (target / name).resolve(strict=True) != target / name:
            raise ValueError("Continuation proof redirects")
    config = json_object((target / "launch-config.json").read_bytes() if raw is None else raw)
    expected = {**original, "argv": [original["argv"][0], str(target / RUNNER)],
                "runner_sha256": checksum(runner_bytes()),
                "original_config_sha256": checksum(original_raw),
                "session_file": config.get("session_file"), "attempt": attempt}
    if (config != expected or (target / RUNNER).read_bytes() != runner_bytes()
            or not isinstance(config["session_file"], (str, type(None)))):
        raise ValueError("Continuation differs from the fixed assignment")
    if config['session_file'] is None:
        predecessors = [root, *(p for p in sorted((root / 'attempts').iterdir()) if p.name < attempt)]
        if (list((root / 'session').glob('*_' + original['native_session_id'] + '.jsonl'))
                or not all(unspawned(p / 'spawn.json') for p in predecessors)):
            raise ValueError('First native execution is not proven absent')
    else:
        session_proof(root, Path(config["session_file"]), original, checksum(original_raw))
    return dict(config)
