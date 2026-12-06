"""Bounded Git maintenance of the registered production checkout.

Every ledger observation that finds a new production head fetches into this
checkout, and in a partial clone Git also copies local ledger commits into each
new promisor pack. Git's own automatic maintenance runs detached after a fetch;
one killed run leaves `objects/maintenance.lock`, and every later run silently
skips. This pass does not depend on it: a geometric roll-up keeps pack sizes
doubling, so the count stays logarithmic and objects duplicated across packs
collapse as small packs merge. Promisor packs roll up into a promisor pack on
current Git (2.56 verified); Git 2.50 and older refuse that roll-up, and the
pass only reports it.

The effect-service tick only decides (`schedule`): it reads object counts and
lists the read-lock directory and, when a roll-up or a read-ref sweep is due,
starts one detached pass (`run_pass`). The pass holds its own repository lock,
never the tick lock, so ticks keep working meanwhile. It sweeps abandoned read
refs within a time budget, then rolls packs up; a failed roll-up backs off
exponentially, up to a day. Nothing here prunes an object or deletes a pack Git did not just roll
up, so concurrent kernel reads, fetches and pushes stay valid. Nothing raises.
"""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time
from typing import Callable, Iterator

from .git_environment import repository_environment
from .model import Json

READ_REF_PREFIX = "refs/harness-core/read/"
# `<prefix><unix seconds>-<uuid hex>`. Its reader holds an flock on
# `<git common dir>/harness-core/read-locks/<name>.lock` from before the ref
# exists. Reader and sweep alike end in one order: delete the ref, confirm it
# is gone, remove the lock file, release the flock. A ref still present keeps
# its lock file, so a later sweep retries it. A sweep acts only on a lock file
# whose flock it can take, so its reader has exited; the kernel releases an
# flock when its holder dies, whether or not the ref was packed. A ref without
# a lock file predates this protocol and is kept.
READ_REF = re.compile(re.escape(READ_REF_PREFIX) + r"([0-9]{10})-[0-9a-f]{32}")
READ_LOCKS = Path("harness-core") / "read-locks"
# A cheap first filter only: a normal read holds its ref for one fetch.
STALE_READ_REF = 600.0
# One sweep's whole wall time and lock count; the rest waits for the next pass.
SWEEP_BUDGET = 60.0
SWEEP_BATCH = 512
PACK_LIMIT = 16
# Git's own loose-object threshold (gc.auto, geometric-repack.auto).
LOOSE_LIMIT = 6700
# A Git gc or maintenance lock younger than this belongs to a running process;
# an older one was left by a killed run.
LIVE_GIT_LOCK = 3600.0
REPACK_TIMEOUT = 3600.0
BACKOFF_FIRST = 900.0
BACKOFF_LIMIT = 86400.0
LOCK = ".repository-maintenance.lock"
STATE = "repository-maintenance.json"
# Bounded memory on a 16 GiB node; deltas are reused, not searched again.
REPACK = (
    "-c", "pack.threads=2", "-c", "pack.windowMemory=256m", "-c", "pack.deltaCacheSize=64m",
    "repack", "-d", "-q", "--geometric=2",
)
NO_LAZY_FETCH = {"GIT_NO_LAZY_FETCH": "1"}
Runner = Callable[..., subprocess.CompletedProcess[bytes]]


def read_ref_name(now: float, token: str) -> str:
    return f"{READ_REF_PREFIX}{int(now):010d}-{token}"


def read_lock_path(common: Path, name: str) -> Path:
    return common / READ_LOCKS / (name.removeprefix(READ_REF_PREFIX) + ".lock")


def hold_read_ref(
    common: Path, now: float, token: str,
) -> tuple[str, Callable[[bool], None]]:
    """A fresh private read ref name with its lock held, and its release.

    The caller creates the ref after this. It releases only after deleting the
    ref, passing whether the ref is confirmed gone: only then is the lock file
    removed, while still held. Otherwise the file stays for a sweep to retry.
    """
    name = read_ref_name(now, token)
    (common / READ_LOCKS).mkdir(mode=0o700, parents=True, exist_ok=True)
    path = read_lock_path(common, name)
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
    except OSError:
        os.close(descriptor)
        path.unlink(missing_ok=True)
        raise

    def release(gone: bool) -> None:
        try:
            if gone:
                path.unlink(missing_ok=True)
        finally:
            os.close(descriptor)
    return name, release


def git(
    repository: Path, *args: str, data: bytes | None = None, timeout: float = 60.0,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """Run Git in its own process group. A timeout terminates the group, so Git
    and its pack-objects child remove their own locks and temporary packs."""
    process = subprocess.Popen(
        ["git", "-C", str(repository), *args],
        stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=repository_environment(env),
        start_new_session=True,
    )
    try:
        out, err = process.communicate(data, timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.communicate()
        raise
    return subprocess.CompletedProcess(process.args, process.returncode, out, err)


def counts(repository: Path, run: Runner) -> Json:
    result = run(repository, "count-objects", "-v")
    if result.returncode:
        raise OSError("Object counts unavailable")
    values = dict(line.split(": ", 1) for line in result.stdout.decode().splitlines() if ": " in line)
    return {
        "packs": int(values["packs"]),
        "loose": int(values["count"]),
        "size_pack_kib": int(values["size-pack"]),
        "size_loose_kib": int(values["size"]),
    }


def expired_read_locks(common: Path, now: float) -> list[str]:
    """Read ref names whose lock file is dated past one fetch; a directory listing."""
    try:
        entries = sorted(os.listdir(common / READ_LOCKS))
    except FileNotFoundError:
        return []
    names = []
    for entry in entries:
        name = READ_REF_PREFIX + entry.removesuffix(".lock")
        dated = READ_REF.fullmatch(name)
        if entry.endswith(".lock") and dated and now - int(dated.group(1)) > STALE_READ_REF:
            names.append(name)
    return names


def read_refs(repository: Path, run: Runner, timeout: float) -> dict[str, str]:
    listed = run(repository, "for-each-ref", "--format=%(objectname) %(refname)",
                 READ_REF_PREFIX, timeout=timeout)
    if listed.returncode:
        raise OSError("Private read refs unavailable")
    rows = (row.split(" ", 1) for row in listed.stdout.decode().splitlines())
    return {name: oid for oid, name in rows}


def sweep_read_refs(
    repository: Path, common: Path, run: Runner, now: float, *,
    clock: Callable[[], float] = time.monotonic, budget: float | None = None,
) -> Json:
    """Retire read refs and lock files whose reader is gone, within one budget.

    Starts from lock files, so a reader that died before its fetch wrote a ref
    leaves nothing behind. All deletions are one Git transaction; if it fails,
    nothing counts as deleted and every lock file of a remaining ref stays.
    """
    deadline = clock() + (SWEEP_BUDGET if budget is None else budget)
    report: Json = {"read_refs_deleted": 0, "lock_files_removed": 0, "held_by_readers": 0,
                    "complete": False}
    free: dict[str, int] = {}
    try:
        candidates = expired_read_locks(common, now)
        if len(candidates) > SWEEP_BATCH:
            candidates, report["reason"] = candidates[:SWEEP_BATCH], "batch_limit"
        for name in candidates:
            if clock() >= deadline:
                return {**report, "reason": "time_budget"}
            try:
                descriptor = os.open(read_lock_path(common, name), os.O_RDWR | os.O_NOFOLLOW)
            except FileNotFoundError:
                continue  # Its reader finished meanwhile.
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(descriptor)
                report["held_by_readers"] += 1  # Kept, however long it paused.
                continue
            free[name] = descriptor

        def remaining() -> float:
            left = deadline - clock()
            if left <= 0:
                raise subprocess.TimeoutExpired("sweep", SWEEP_BUDGET)
            return left
        refs = read_refs(repository, run, remaining()) if free else {}
        doomed = {name: refs[name] for name in free if name in refs}
        transaction_failed = False
        if doomed:
            batch = "".join(f"delete {name} {oid}\n" for name, oid in doomed.items())
            if run(repository, "update-ref", "--stdin", data=batch.encode(),
                   timeout=remaining()).returncode:
                transaction_failed = True  # Nothing deleted; retried next pass.
            else:
                refs = read_refs(repository, run, remaining())
                report["read_refs_deleted"] = sum(name not in refs for name in doomed)
        for name in free:
            if name not in refs:  # Confirmed gone: its lock file goes, still held.
                read_lock_path(common, name).unlink(missing_ok=True)
                report["lock_files_removed"] += 1
        if transaction_failed:
            return {**report, "reason": "ref_deletion_failed"}
        return {**report, "complete": "reason" not in report}
    except subprocess.TimeoutExpired:
        return {**report, "reason": "time_budget"}
    except OSError as exc:
        return {**report, "reason": "unavailable", "detail": type(exc).__name__}
    finally:
        for descriptor in free.values():
            os.close(descriptor)


def common_directory(repository: Path, run: Runner) -> Path:
    common = Path(run(repository, "rev-parse", "--path-format=absolute", "--git-common-dir")
                  .stdout.decode().strip())
    if not common.is_absolute():
        raise OSError("Git common directory unavailable")
    return common


def git_maintenance_running(common: Path, now: float) -> bool:
    for lock in (common / "gc.pid", common / "objects" / "maintenance.lock"):
        try:
            if now - lock.stat().st_mtime < LIVE_GIT_LOCK:
                return True
        except FileNotFoundError:
            continue
    return False


def due(before: Json) -> bool:
    return int(before["packs"]) > PACK_LIMIT or int(before["loose"]) > LOOSE_LIMIT


def read_state(root: Path) -> Json:
    try:
        state = json.loads((root / STATE).read_bytes())
    except FileNotFoundError:
        return {"failures": 0, "next_at": 0.0}
    except ValueError:
        return {"failures": 0, "next_at": 0.0}  # A torn state never blocks maintenance.
    if not isinstance(state, dict):
        return {"failures": 0, "next_at": 0.0}
    return state


def write_state(root: Path, state: Json) -> None:
    temporary = root / (STATE + ".tmp")
    descriptor = os.open(temporary, os.O_CREAT | os.O_TRUNC | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        json.dump(state, stream, sort_keys=True)
    os.replace(temporary, root / STATE)


def backoff(failures: int) -> float:
    return min(BACKOFF_LIMIT, BACKOFF_FIRST * 2.0 ** max(0, failures - 1))


@contextmanager
def repository_lock(root: Path) -> Iterator[bool]:
    """The pass's own lock; it is released when its holder dies, so it cannot go stale."""
    descriptor = os.open(root / LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "rb") as stream:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def waiting(state: Json, now: float) -> Json | None:
    if float(state.get("next_at", 0.0)) > now:
        return {"status": "backoff", "until": state["next_at"],
                "failures": state.get("failures", 0)}
    return None


def schedule(
    repository: Path, root: Path, launch: Callable[[], None], *, run: Runner = git,
    clock: Callable[[], float] = time.time,
) -> Json:
    """The tick's whole share: cheap reads, then at most one detached pass started.

    It deletes nothing and takes no Git lock, so Git lock contention cannot
    hold the tick.
    """
    report: Json = {"status": "skipped"}
    try:
        now = clock()
        common = common_directory(repository, run)
        state = read_state(root)
        if "last" in state:
            report["last"] = state["last"]
        held = waiting(state, now)
        if held:
            return {**report, **held}
        with repository_lock(root) as free:
            if not free:
                return {**report, "status": "running"}
        before = counts(repository, run)
        report["before"] = before
        expired = len(expired_read_locks(common, now))
        report["expired_read_locks"] = expired
        # A sweep that found every expired lock still held is not retried at
        # once; a reader paused that long is checked again after a while.
        sweep_due = expired > 0 and now - float(state.get("swept_at", 0.0)) > STALE_READ_REF
        if not due(before) and not sweep_due:
            return report
        if not sweep_due and git_maintenance_running(common, now):
            return {**report, "status": "deferred", "reason": "git_maintenance_running"}
        launch()
        return {**report, "status": "started"}
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        return {**report, "status": "warning", "reason": "maintenance_unavailable",
                "detail": type(exc).__name__}


def run_pass(
    repository: Path, root: Path, revision: str, *, run: Runner = git,
    clock: Callable[[], float] = time.time,
) -> Json:
    """One bounded sweep and roll-up under the repository lock; `revision` must
    stay readable."""
    try:
        with repository_lock(root) as free:
            if not free:
                return {"status": "running"}
            now = clock()
            state = read_state(root)
            held = waiting(state, now)
            if held:
                return held
            try:
                sweep = sweep_read_refs(repository, common_directory(repository, run), run, now)
            except (OSError, subprocess.SubprocessError) as exc:
                sweep = {"complete": False, "reason": "unavailable", "detail": type(exc).__name__}
            result = {**attempt(repository, revision, run, now), "sweep": sweep}
            # A pass may run for an hour: its outcome is dated when it ends.
            ended = clock()
            failures = int(state.get("failures", 0))
            next_at = 0.0
            if result["status"] == "warning":
                failures += 1
                next_at = ended + backoff(failures)
            elif result["status"] == "deferred":
                next_at = float(state.get("next_at", 0.0))  # Not an outcome: counters stay.
            else:
                failures = 0
            write_state(root, {"failures": failures, "next_at": next_at, "swept_at": ended,
                               "last": {**result, "at": ended}})
            return result
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        return {"status": "warning", "reason": "maintenance_unavailable",
                "detail": type(exc).__name__}


def attempt(repository: Path, revision: str, run: Runner, now: float) -> Json:
    report: Json = {"status": "skipped"}
    try:
        before = counts(repository, run)
        report["before"] = before
        if not due(before):
            return report
        if git_maintenance_running(common_directory(repository, run), now):
            return {**report, "status": "deferred", "reason": "git_maintenance_running"}
        try:
            repacked = run(repository, *REPACK, timeout=REPACK_TIMEOUT)
        except subprocess.TimeoutExpired:
            return {**report, "status": "warning", "reason": "repack_timed_out"}
        if repacked.returncode:
            # Git stderr may name credentialized URLs; report only the class.
            return {**report, "status": "warning", "reason": "repack_failed"}
        # Light verification: the observed revision and its tree are still
        # local objects, read without a lazy fetch.
        if run(repository, "cat-file", "-e", revision + "^{tree}", env=NO_LAZY_FETCH).returncode:
            return {**report, "status": "warning", "reason": "verification_failed"}
        return {**report, "status": "maintained", "after": counts(repository, run)}
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        return {**report, "status": "warning", "reason": "maintenance_unavailable",
                "detail": type(exc).__name__}
