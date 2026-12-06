"""WI switch points written when the action happens (`pulse_wi_evidence/v1`).

The declaration server (Codex) and the CC PostToolUse hook each append one
line per call to a node-local monthly file. Each record carries its own session,
thread identity and time, so attribution never has to infer them from a
transcript. A failed write never affects the call it records: the caller
gets False and the business result is unchanged; a missing record leaves the
usage undeclared.

Each accepted main-thread declaration also moves the session's current-WI
pointer `current/<runtime>/<session_id>.json` (`pulse_wi_current/v1`, with the
declaration's `call_id` and `declared_at`). Relay reads it only to decide
whether a request gets the declaration reminder; the CC write guard reads the
session transcript and cost attribution reads the records, so a stale or
missing pointer costs at most one reminder too many or too few.

The pointer has its own lock per session (`current/<runtime>/.<session_id>.lock`),
not the month file's, and is written or removed only under it; a writer that
cannot take it touches nothing. The lock file itself keeps the latest
declaration order seen (declared_at, call_id), rewritten in place; it only
grows and outlives the pointer, so a declaration no later than it gives up,
even when it was recorded in another month file or the pointer is gone. A
recorded declaration writes the pointer by temporary file and rename; an
unrecorded one, or a pointer that fails to move, removes it so Relay reminds
until the next declaration. Every pointer failure, including a failed removal,
is logged and never changes the record or the return value; the collector
counts sessions whose pointer does not match their latest settled declaration
(pulse_meter.tail.evidence_reconciliation).
"""

from __future__ import annotations

from datetime import datetime, timezone
import fcntl
import json
import logging
import os
from pathlib import Path
import pwd
import re

SCHEMA = "pulse_wi_evidence/v1"
TOOLS = ("declare", "work_item")
RUNTIMES = ("codex", "cc")
CURRENT_SCHEMA = "pulse_wi_current/v1"
# Only a session id of this shape becomes a pointer file name.
SESSION_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
LOG = logging.getLogger(__name__)


def default_root() -> Path:
    """The account's own state directory; an Agent's HOME is elsewhere, so not $HOME."""
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    return home / ".local/state/pulse/compute-cost/wi-evidence"


def utc_text(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def record(*, runtime, session_id, agent_id, call_id, tool, wi, started_at, ended_at, ok, action=None,
           request_id=None, start_known=None):
    """One switch point; `agent_id` is '' on the main thread.

    The CC hook also gives `action` ('declare', or the pulse_work_item action such as execute or inspect)
    and `request_id`, the envelope request_id an execute sent to the kernel (None for any other call): the
    kernel's session writes carry the same id, so cost attribution joins each write to the call that made
    it. Writers that give no `action` (the Codex declaration server) leave both fields out.
    The CC hook also gives `start_known`: True when CC passed the call's duration (0 ms included), so
    `started_at` is the call's real start; False when it did not and `started_at` is the callback time.
    Writers that do not know (the Codex declaration server) leave it out.
    """
    if runtime not in RUNTIMES or tool not in TOOLS:
        raise ValueError("wi_evidence_field_invalid")
    if not isinstance(session_id, str) or not session_id or not isinstance(agent_id, str):
        raise ValueError("wi_evidence_identity_missing")
    joined = {} if not isinstance(action, str) or not action else {
        "action": action, "request_id": request_id if isinstance(request_id, str) and request_id else None}
    return {**joined,
        "schema": SCHEMA,
        "runtime": runtime,
        "session_id": session_id,
        "agent_id": agent_id,
        "call_id": call_id if isinstance(call_id, str) and call_id else None,
        "tool": tool,
        "wi": wi if isinstance(wi, str) and wi else None,
        "started_at": started_at,
        "ended_at": ended_at,
        "ok": ok is True,
        **({"start_known": start_known} if isinstance(start_known, bool) else {}),
    }


def current_path(folder, runtime, session_id) -> Path | None:
    """The session's current-WI pointer, or None for a runtime or session id that names no file."""
    if runtime not in RUNTIMES or not isinstance(session_id, str) or SESSION_ID.fullmatch(session_id) is None:
        return None
    return Path(folder) / "current" / runtime / f"{session_id}.json"


def _moves_current(folder, row) -> Path | None:
    """The pointer an accepted main-thread declaration replaces, or None when the row moves none."""
    if row.get("tool") != "declare" or row.get("ok") is not True or row.get("agent_id") != "" or not row.get("wi"):
        return None
    return current_path(folder, row.get("runtime"), row.get("session_id"))


def _instant(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _order(declared_at, call_id):
    return _instant(declared_at), call_id or ""


def _seen(fd, lock):
    """The latest declaration order the lock file holds, or None when it holds none (an unreadable one is logged)."""
    raw = os.pread(fd, 4096, 0)
    if not raw:
        return None
    try:
        held = json.loads(raw)
        return _order(held["declared_at"], held["call_id"])
    except Exception:
        LOG.warning("wi_current_order_unreadable path=%s", lock, exc_info=True)
        return None


def _keep_order(fd, row) -> None:
    """Rewrite the lock file in place (no rename, so a failing rename elsewhere cannot lose it)."""
    body = json.dumps({"declared_at": row["ended_at"], "call_id": row.get("call_id") or ""}).encode()
    if os.pwrite(fd, body, 0) != len(body):
        raise OSError("wi_current_order_short_write")
    os.ftruncate(fd, len(body))


def _drop_current(path) -> None:
    """Remove the pointer: one extra reminder is the safe side of a failure. A failed removal is logged."""
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except Exception:
        LOG.warning("wi_current_drop_failed path=%s", path, exc_info=True)


def _write_current(path, row) -> None:
    """The new pointer."""
    _replace(path, {"schema": CURRENT_SCHEMA, "runtime": row["runtime"], "session_id": row["session_id"],
                    "wi": row["wi"], "call_id": row.get("call_id"), "declared_at": row["ended_at"]})


def _replace(path, value) -> None:
    """A whole JSON file: a temporary file, then rename."""
    body = json.dumps(value, sort_keys=True, ensure_ascii=False).encode() + b"\n"
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        written = os.write(fd, body)
    finally:
        os.close(fd)
    try:
        if written != len(body):
            raise OSError("wi_current_short_write")
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _move_current(path, row, recorded) -> None:
    """Point at `row` (or, when unrecorded, remove the pointer), only under the session's own lock.

    The lock file `.<session_id>.lock` also holds the latest declaration order the session has seen
    (declared_at, call_id). It only grows and survives the pointer's removal: a writer no later than
    it gives up, so a late older declaration never brings back a pointer a newer one replaced or
    removed. Without the lock nothing is touched.
    """
    lock = path.with_name(f".{path.stem}.lock")
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except Exception:
        LOG.warning("wi_current_lock_failed path=%s", path, exc_info=True)
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except Exception:
            LOG.warning("wi_current_lock_failed path=%s", path, exc_info=True)
            return
        try:
            seen = _seen(fd, lock)
            if seen is not None and _order(row["ended_at"], row.get("call_id")) <= seen:
                return
            _keep_order(fd, row)
        except Exception:
            LOG.warning("wi_current_order_failed path=%s", lock, exc_info=True)
            _drop_current(path)
            return
        if not recorded:
            _drop_current(path)
            return
        try:
            _write_current(path, row)
        except Exception:
            LOG.warning("wi_current_write_failed path=%s", path, exc_info=True)
            _drop_current(path)
    finally:
        os.close(fd)


def _drop_partial_tail(fd) -> int:
    """Cut an unterminated last line (a writer that died mid-line) and return the size."""
    size = os.fstat(fd).st_size
    end = size
    while end > 0:
        start = max(0, end - 4096)
        chunk = os.pread(fd, end - start, start)
        if end == size and chunk.endswith(b"\n"):
            return size
        cut = chunk.rfind(b"\n")
        if cut >= 0:
            os.ftruncate(fd, start + cut + 1)
            return start + cut + 1
        end = start
    if size:
        os.ftruncate(fd, 0)
    return 0


def append(row, root=None) -> bool:
    """Append one whole line, or nothing; False instead of raising.

    Writers on the node hold an exclusive lock on the file while they append.
    Under it a writer first cuts any unterminated tail left by a killed writer,
    and cuts its own line back off when the write comes up short, so every line
    in the file is a complete record. A declaration that moves the pointer then
    moves it under the session's own lock (`_move_current`); the pointer never
    changes the record or the return value.
    """
    pointer = None
    try:
        folder = Path(root) if root is not None else default_root()
        pointer = _moves_current(folder, row)
        recorded = _append_line(folder, row)
    except Exception:
        recorded = False
    if pointer is not None:
        _move_current(pointer, row, recorded)
    return recorded


def _append_line(folder, row, moment=None) -> bool:
    """One whole line into the month file of `moment` (UTC text; the row's `ended_at` when not given)."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    month = _instant(row["ended_at"] if moment is None else moment).strftime("%Y-%m")
    line = (json.dumps(row, sort_keys=True, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
    fd = os.open(folder / f"{month}.jsonl", os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        start = _drop_partial_tail(fd)
        try:
            if os.write(fd, line) == len(line):
                return True
        except OSError:
            pass
        os.ftruncate(fd, start)
        return False
    except Exception:
        return False
    finally:
        os.close(fd)
