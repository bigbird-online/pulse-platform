"""Persist a child-owned process identity before replacing it with native Pi.

The dispatcher may disappear immediately after Popen. This child therefore owns
the durable spawn proof; exec keeps its PID/start time and cannot race ahead of
the proof. A failed or partial proof never admits an unrecorded native process.
"""

from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
from typing import Mapping

from .model import Json, encoded
from .native_compute import (HISTORICAL_RUNNERS, RUNNER, attempt_root, checksum,
                             continuation_config, json_object, launch_config, runner_bytes,
                             write_exclusive)
from .runtime_presence import boot_identity, process_stamp


# The dispatcher hands over the journal manifest's SHA-256 (the original
# launch-config.json) and, for a dispatch begun before manifests, the input
# digests it verified against the journal. The wrapper hands the runner the
# digests of the configuration, instructions and every input it verified, so
# the runner uses only bytes of those digests and rechecks the inputs the
# verifier reads around its run.
MANIFEST_ENV = "HARNESS_REWRITE_MANIFEST"
INPUTS_ENV = "HARNESS_REWRITE_INPUTS"
CONFIG_ENV = "HARNESS_REWRITE_CONFIG_SHA256"
INSTRUCTIONS_ENV = "HARNESS_REWRITE_INSTRUCTIONS_SHA256"
VERIFIED_INPUTS_ENV = "HARNESS_REWRITE_VERIFIED_INPUTS"


def launch(root: Path, attempt: str | None = None) -> None:
    config, handed, runner = verify(root, attempt, os.environ)
    # Node runs the installed runner from a private unlinked file on its
    # standard input, never the directory's writable copy. An earlier reviewed
    # runner checks that its own module is the directory's file, so it keeps
    # its original launch by path (verified just above).
    program = sealed(runner) if runner is not None and runner == runner_bytes() else None
    # Read the identity before creating the proof: a host that cannot name
    # this process leaves no proof file at all, never an empty one.
    proof = encoded(
        {
            "effect_id": config["effect_id"],
            "native_session_id": config["native_session_id"],
            "process": process_stamp(os.getpid()),
        }
    )
    # Exclusive creation also refuses an accidental second wrapper. Never
    # replace a prior process proof, including one from a failed exec. The
    # proof appears whole or not at all (write_exclusive), and exec happens
    # only after it is fsynced, so this wrapper never leaves an empty one.
    target = attempt_root(root, attempt)
    write_exclusive(target / "spawn.json", proof)
    argv = config["argv"]
    if program is not None:
        os.dup2(program, 0)
        os.close(program)
        argv = [argv[0], "--input-type=module"]
    os.execve(argv[0], argv, {**os.environ, **handed})


def sealed(program: bytes) -> int:
    """A descriptor reading `program` from its start: an unlinked private file
    no path names, so nothing changes the bytes Node loads."""
    with tempfile.TemporaryFile() as stream:
        stream.write(program)
        stream.flush()
        stream.seek(0)
        return os.dup(stream.fileno())


def admitted_runner(target: Path, sha256: str) -> bytes:
    """The runner bytes of `sha256`: the installed resource of this release,
    else (an earlier reviewed runner) the directory's copy read once."""
    installed = runner_bytes()
    if checksum(installed) == sha256:
        return installed
    data = once(target / RUNNER)
    if sha256 not in HISTORICAL_RUNNERS or checksum(data) != sha256:
        raise OSError("Dispatch runner differs from its admitted bytes")
    return data


def verify(root: Path, attempt: str | None,
           environ: Mapping[str, str]) -> tuple[Json, dict[str, str], bytes | None]:
    """The launch configuration of `root` (continuation `attempt`), the
    digests the runner must find and the SDK runner bytes to execute, after
    checking every file once.

    The original launch-config.json holds the bytes of the journal manifest
    `environ[MANIFEST_ENV]`, and each input it names (or, for an earlier
    program's dispatch, `environ[INPUTS_ENV]` names) the bytes of its digest.
    Every check below uses those same bytes; nothing is read again by path.
    Raises OSError when anything differs.
    """
    if root.resolve(strict=True) != root or Path.cwd() != root:
        raise OSError("Dispatch launch directory differs")
    try:
        target = attempt_root(root, attempt)
    except ValueError:
        raise OSError("Native attempt differs from its launch") from None
    if environ.get("HARNESS_REWRITE_ATTEMPT") != attempt:
        raise OSError("Native attempt differs from its launch")
    if (target / "spawn.json").is_symlink():
        raise OSError("Dispatch launch proof redirected")
    manifest = environ.get(MANIFEST_ENV)
    if not manifest:
        raise OSError("Launch names no journal manifest")
    original_raw = once(root / "launch-config.json")
    if checksum(original_raw) != manifest:
        raise OSError("Launch configuration differs from the journal manifest")
    raw = original_raw if attempt is None else once(target / "launch-config.json")
    try:
        original, config = json_object(original_raw), json_object(raw)
        marker = json_object(once(target / "launch.json"))
        inputs = (original["inputs"] if "inputs" in original
                  else json_object(environ.get(INPUTS_ENV, "").encode()))
    except (ValueError, KeyError):
        raise OSError("Launch inputs differ from the journal manifest") from None
    if not isinstance(inputs, dict) or not {"candidate.json", "instructions.txt"} <= inputs.keys():
        raise OSError("Launch inputs differ from the journal manifest")
    held: dict[str, bytes] = {}
    for name, digest in inputs.items():
        if not isinstance(digest, str) or Path(name).name != name or name in (".", ".."):
            raise OSError("Launch input differs from the journal manifest: " + name)
        held[name] = once(root / name)
        if checksum(held[name]) != digest:
            raise OSError("Launch input differs from the journal manifest: " + name)
    try:
        candidate = json_object(held["candidate.json"])
        if config.get("runner") == "pi-sdk/v1":
            config = (continuation_config(root, attempt, original_raw, raw) if attempt
                      else launch_config(root, raw))
    except (OSError, ValueError, KeyError, TypeError):
        raise OSError("Dispatch launch configuration differs") from None
    if (
        config.get("effect_id") != marker.get("effect_id")
        or config.get("candidate_id") != marker.get("candidate_id")
        or config.get("candidate_id") != candidate.get("candidate_id")
        or config.get("effect_id") != environ.get("HARNESS_REWRITE_DISPATCH")
        or marker.get("phase") != "launch_requested"
        or not isinstance(config.get("native_session_id"), str)
    ):
        raise OSError("Dispatch launch intention differs")
    if attempt and marker.get("boot") != boot_identity():
        raise OSError("Continuation was prepared on another boot")
    argv = config.get("argv")
    if (
        not isinstance(argv, list)
        or not argv
        or not all(isinstance(arg, str) for arg in argv)
        or not Path(argv[0]).is_absolute()
        or (
            config.get("runner") != "pi-sdk/v1"
            and (
                argv.count("--session-id") != 1
                or argv.index("--session-id") + 1 >= len(argv)
                or argv[argv.index("--session-id") + 1] != config["native_session_id"]
            )
        )
    ):
        raise OSError("Dispatch native command differs")
    runner = (admitted_runner(target, config["runner_sha256"])
              if config.get("runner") == "pi-sdk/v1" else None)
    return config, {CONFIG_ENV: checksum(raw), INSTRUCTIONS_ENV: inputs["instructions.txt"],
                    VERIFIED_INPUTS_ENV: encoded(inputs).decode()}, runner


def once(path: Path) -> bytes:
    """The bytes of a regular file `path`, read once; never followed."""
    if path.is_symlink() or not path.is_file():
        raise OSError("Dispatch launch file differs: " + path.name)
    return path.read_bytes()


def main() -> None:
    launch(Path(sys.argv[2]), sys.argv[3] if len(sys.argv) == 4 else None)


if __name__ == "__main__":
    main()
