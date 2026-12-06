"""Read the agy (Antigravity CLI) account quota from ``agy -p /quota``.

The command answers locally without a model turn; its JSON ``command.data``
lists quota groups, each with a weekly bucket and, except Gemini 4 Argon, a
5-hour bucket. A group whose weekly limit is spent reports its 5-hour bucket
as ``disabled`` with no reset time; it is published as a disabled bucket, not
a reading. A bucket never used yet reports a full remaining fraction with
the Unix epoch as its reset time; it is published as full with no reset time.
The answer has no published contract, so it is validated
strictly: anything unexpected is an unavailable fact with a stable reason,
never a simulated value.

Every failed read (command missing, timeout, non-zero exit, unexpected
output) replaces the previous reading with an unavailable fact carrying the
reason and the time of the failed read, so an old figure is never shown as a
new one. An available reading is current for ``MAX_AGE_SECONDS`` and each
bucket only until its own reset.

The quota is the account's pool, not per-agent cost or tokens, and never
joins a cost total.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
import re
from pathlib import Path
import signal
import subprocess
import tempfile
from typing import Any, Callable

SCHEMA = "pulse.stats.agy_quota/v1"
SOURCE = "agy_cli_quota"
ARGS = ("-p", "/quota", "--output-format", "json")
MAX_BYTES = 65536
MAX_GROUPS = 16
MAX_BUCKETS = 8
MAX_NAME = 64
WINDOWS = frozenset({"weekly", "5h"})
# A weekly bucket resets within 7 days; a longer horizon means the meaning changed.
MAX_RESET_SECONDS = 8 * 24 * 3600
FUTURE_TOLERANCE_SECONDS = 60
# An unused bucket has no reset yet; agy reports the Unix epoch for it. Any
# spelling of exactly that instant counts (any zone, all-zero fraction digits);
# a non-zero fraction digit, however small, is another instant and does not.
UNUSED_RESET = datetime(1970, 1, 1, tzinfo=timezone.utc)
# Whole seconds, optional fraction digits, zone. Split on the raw text so the
# fraction is judged digit by digit, never rounded by a parser. ASCII digits only.
RESET_PARTS = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})", re.ASCII)
# The reader refreshes every publication cycle; an older reading is stale.
MAX_AGE_SECONDS = 3600
TIMEOUT_SECONDS = 45
# After a timeout kill, how long to wait for the killed process to be reaped.
KILL_WAIT_SECONDS = 5

# Every read failure is published as unavailable with one of these codes.
READ_FAILURES = frozenset({
    "agy_command_unavailable", "agy_command_timeout", "agy_command_failed",
    "quota_output_too_large", "quota_schema_changed",
})

# (argv, env, cwd, timeout) -> (exit code, stdout bytes)
Runner = Callable[[list[str], dict[str, str], str, float], tuple[int, bytes]]


class QuotaError(ValueError):
    """Stable error code only: never command output or environment values."""


def subprocess_runner(argv: list[str], env: dict[str, str], cwd: str,
                      timeout: float) -> tuple[int, bytes]:
    """Run once in its own process group; a timeout kills the whole group.

    Every wait is bounded, so a stuck command cannot hold the caller.
    """
    try:
        process = subprocess.Popen(argv, env=env, cwd=cwd, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   start_new_session=True)
    except OSError:
        raise QuotaError("agy_command_unavailable") from None
    try:
        stdout, _ = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            pass
        # A descendant that left the group may still hold the pipe open, so
        # close it instead of draining it, and bound the reap.
        try:
            process.stdout.close()
        except OSError:
            pass
        try:
            process.wait(timeout=KILL_WAIT_SECONDS)
        except subprocess.TimeoutExpired:
            pass
        raise QuotaError("agy_command_timeout") from None
    return process.returncode, stdout


def command_env(home: Path) -> dict[str, str]:
    """The account HOME locates the agy launcher's state; nothing else is inherited."""
    env = {"HOME": str(home), "PATH": os.environ.get("PATH") or "/usr/bin:/bin:/usr/sbin:/sbin"}
    for name in ("LANG", "LC_ALL", "TMPDIR", "USER", "LOGNAME"):
        if os.environ.get(name):
            env[name] = os.environ[name]
    return env


def _moment(value: Any) -> datetime:
    """The zoned instant; callers compare it at whole-second precision."""
    if not isinstance(value, str):
        raise QuotaError("quota_schema_changed")
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise QuotaError("quota_schema_changed") from None
    if at.tzinfo is None:
        raise QuotaError("quota_schema_changed")
    return at


def _unused_reset(value: Any) -> bool:
    """Whether ``value`` is exactly the epoch: zero fraction digits, any zone."""
    parts = RESET_PARTS.fullmatch(value) if isinstance(value, str) else None
    if parts is None:
        return False
    whole, digits, zone = parts.groups()
    if digits is not None and digits.strip("0"):
        return False
    try:
        at = datetime.fromisoformat(whole + ("+00:00" if zone == "Z" else zone))
    except ValueError:
        return False
    return at == UNUSED_RESET


def _name(value: Any) -> str:
    if (not isinstance(value, str) or not value.strip() or len(value) > MAX_NAME
            or not value.isprintable()):
        raise QuotaError("quota_schema_changed")
    return value.strip()


def _fraction(value: Any) -> float:
    # Range before finiteness: a huge JSON integer overflows math.isfinite.
    if type(value) not in (int, float) or not 0 <= value <= 1 or not math.isfinite(value):
        raise QuotaError("quota_schema_changed")
    return float(value)


def projection(response: Any, observed: datetime) -> dict[str, Any]:
    """Validate the ``/quota`` JSON answer and project the published fact."""
    if not isinstance(response, dict):
        raise QuotaError("quota_schema_changed")
    if response.get("status") != "SUCCESS":
        raise QuotaError("agy_command_failed")
    command = response.get("command")
    data = command.get("data") if isinstance(command, dict) else None
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list) or not 0 < len(groups) <= MAX_GROUPS:
        raise QuotaError("quota_schema_changed")
    now = observed.timestamp()
    published, names = [], set()
    for group in groups:
        if not isinstance(group, dict):
            raise QuotaError("quota_schema_changed")
        name = _name(group.get("name"))
        buckets = group.get("buckets")
        if name in names or not isinstance(buckets, list) or not 0 < len(buckets) <= MAX_BUCKETS:
            raise QuotaError("quota_schema_changed")
        names.add(name)
        windows, rows = set(), []
        for bucket in buckets:
            if not isinstance(bucket, dict) or not isinstance(bucket.get("window"), str) \
                    or bucket["window"] not in WINDOWS:
                raise QuotaError("quota_schema_changed")
            window = bucket["window"]
            if window in windows or type(bucket.get("disabled", False)) is not bool:
                raise QuotaError("quota_schema_changed")
            windows.add(window)
            # Only the 5-hour window is suspended, while the weekly one is spent.
            if bucket.get("disabled") is True:
                if window != "5h":
                    raise QuotaError("quota_schema_changed")
                rows.append({"window": window, "disabled": True})
                continue
            if "remaining_fraction" not in bucket or "reset_time" not in bucket:
                raise QuotaError("quota_schema_changed")
            fraction = _fraction(bucket["remaining_fraction"])
            # Untouched: full, and no reset until first use. Only exactly the epoch
            # counts; any other reset, a nanosecond off included, takes the range check.
            if fraction == 1 and _unused_reset(bucket["reset_time"]):
                rows.append({"window": window, "remaining_fraction": fraction})
                continue
            resets = int(_moment(bucket["reset_time"]).timestamp())
            if not now - FUTURE_TOLERANCE_SECONDS < resets <= now + MAX_RESET_SECONDS:
                raise QuotaError("quota_schema_changed")
            rows.append({"window": window, "remaining_fraction": fraction, "resets_at": resets})
        # Every group has a weekly bucket; only some (not Argon) have a 5-hour one.
        if "weekly" not in windows:
            raise QuotaError("quota_schema_changed")
        published.append({"name": name, "buckets": rows})
    return {"schema": SCHEMA, "source": SOURCE, "status": "available",
            "observed_at": observed.isoformat(), "groups": published}


def failure_document(code: str, observed: datetime) -> dict[str, Any]:
    """The published fact for a failed read; it replaces any earlier reading."""
    if code not in READ_FAILURES:
        raise QuotaError("quota_schema_changed")
    return {"schema": SCHEMA, "source": SOURCE, "status": "unavailable",
            "observed_at": observed.isoformat(), "reason": code}


def read_quota(*, command: Path, home: Path, runner: Runner | None = None,
               now: Callable[[], datetime] | None = None,
               timeout: float = TIMEOUT_SECONDS) -> dict[str, Any]:
    """One ``agy -p /quota`` read; raises ``QuotaError`` with a ``READ_FAILURES`` code."""
    clock = now or (lambda: datetime.now(timezone.utc))
    run = runner or subprocess_runner
    if not command.is_absolute() or not home.is_absolute():
        raise QuotaError("agy_command_unavailable")
    # A scratch directory, so the CLI never sees or writes a real workspace.
    with tempfile.TemporaryDirectory(prefix="agy-quota-") as cwd:
        code, stdout = run([str(command), *ARGS], command_env(home), cwd, timeout)
    observed = clock()
    if code != 0:
        raise QuotaError("agy_command_failed")
    if len(stdout) > MAX_BYTES:
        raise QuotaError("quota_output_too_large")
    try:
        return projection(json.loads(stdout), observed)
    except QuotaError:
        raise
    except (ValueError, TypeError, OverflowError, RecursionError, AttributeError):
        # Any other malformed answer is a changed schema, never a crash.
        raise QuotaError("quota_schema_changed") from None


def observed_at(document: dict[str, Any]) -> datetime:
    try:
        at = datetime.fromisoformat(document["observed_at"].replace("Z", "+00:00"))
    except (ValueError, TypeError, KeyError, AttributeError):
        raise QuotaError("invalid_quota_time") from None
    if at.tzinfo is None:
        raise QuotaError("invalid_quota_time")
    return at


def validate(document: Any, now: datetime) -> dict[str, Any]:
    """Validate a published fact; an available reading must be recent."""
    if not isinstance(document, dict) or document.get("schema") != SCHEMA:
        raise QuotaError("invalid_quota_document")
    if document.get("source") != SOURCE:
        raise QuotaError("invalid_quota_source")
    at = observed_at(document)
    if (at - now).total_seconds() > FUTURE_TOLERANCE_SECONDS:
        raise QuotaError("quota_from_future")
    common = {"schema", "source", "status", "observed_at"}
    status = document.get("status")
    if status == "unavailable":
        if set(document) != common | {"reason"} or document["reason"] not in READ_FAILURES:
            raise QuotaError("invalid_quota_document")
        return document
    if status != "available" or set(document) != common | {"groups"}:
        raise QuotaError("invalid_quota_document")
    groups = document["groups"]
    if not isinstance(groups, list) or not 0 < len(groups) <= MAX_GROUPS:
        raise QuotaError("invalid_quota_document")
    # Row by row: a malformed bucket is dropped on its own (a repeated group
    # name or window keeps the first). A named group stays even with no
    # readable bucket, so the reading still says the group exists.
    kept: list[dict[str, Any]] = []
    for group in groups:
        if not isinstance(group, dict) or not _group_name(group.get("name")) \
                or group["name"] in {g["name"] for g in kept}:
            continue
        buckets, windows = [], set()
        well_formed = set(group) == {"name", "buckets"} and isinstance(group["buckets"], list)
        for bucket in group["buckets"][:MAX_BUCKETS] if well_formed else []:
            if isinstance(bucket, dict) and valid_row({"group": group["name"], **bucket}) \
                    and "group" not in bucket and bucket["window"] not in windows:
                windows.add(bucket["window"])
                buckets.append(bucket)
        kept.append({"name": group["name"], "buckets": buckets})
    if not any(group["buckets"] for group in kept):
        raise QuotaError("invalid_quota_window")
    if (now - at).total_seconds() >= MAX_AGE_SECONDS:
        raise QuotaError("quota_reading_stale")
    return {**document, "groups": kept}


def _group_name(value: Any) -> bool:
    return isinstance(value, str) and 0 < len(value) <= MAX_NAME


# Why a known group has no current weekly reading.
WITHHELD = frozenset({"quota_window_elapsed", "invalid_quota_window"})


def withheld_row(row: Any) -> bool:
    """A published placeholder: the group exists but its weekly window has no current reading."""
    return (isinstance(row, dict) and set(row) == {"group", "window", "withheld"} and _group_name(row["group"])
            and row["window"] == "weekly" and row["withheld"] in WITHHELD)


def published_rows(rows: list[Any], now: datetime, groups: list[str] = ()) -> list[dict[str, Any]]:
    """Current bucket rows, then one ``withheld`` weekly row for every other known group.

    A group whose weekly window reset, or whose buckets are unreadable, stays
    in the reading, so a consumer never takes the remaining groups for all of
    them (all spent is not "the only one left is spent"). Known groups are
    ``groups`` (from the published document) plus every row naming a group;
    the reason is ``quota_window_elapsed`` only when its weekly reset truly passed.
    """
    current = current_rows(rows, now)
    weekly = {row["group"] for row in current if row["window"] == "weekly"}
    named = [row["group"] for row in rows
             if isinstance(row, dict) and _group_name(row.get("group")) and isinstance(row.get("window"), str)
             and row["window"] in WINDOWS]
    withheld = []
    for group in dict.fromkeys([*groups, *named]):
        if group in weekly:
            continue
        own = [row for row in rows if isinstance(row, dict) and row.get("group") == group]
        elapsed = any(row.get("withheld") == "quota_window_elapsed" for row in own if withheld_row(row)) or any(
            row["window"] == "weekly" and "resets_at" in row and row["resets_at"] <= now.timestamp()
            for row in own if valid_row(row))
        withheld.append({"group": group, "window": "weekly",
                         "withheld": "quota_window_elapsed" if elapsed else "invalid_quota_window"})
    return current + withheld


def valid_row(row: Any) -> bool:
    """One published bucket row: a named group and window, then either the
    disabled 5-hour flag, a remaining fraction with an integer reset time, or
    an unused bucket: a full fraction with no reset time."""
    if not (isinstance(row, dict) and isinstance(row.get("group"), str) and 0 < len(row["group"]) <= MAX_NAME
            and isinstance(row.get("window"), str) and row["window"] in WINDOWS):
        return False
    if set(row) == {"group", "window", "disabled"}:
        return row["window"] == "5h" and row["disabled"] is True
    if set(row) == {"group", "window", "remaining_fraction"}:
        return type(row["remaining_fraction"]) in (int, float) and row["remaining_fraction"] == 1
    # Type and range first: an integer is compared as an integer, so 10**309 is
    # out of range instead of overflowing a float conversion.
    fraction = row.get("remaining_fraction")
    return (set(row) == {"group", "window", "remaining_fraction", "resets_at"} and type(row["resets_at"]) is int
            and type(fraction) in (int, float) and 0 <= fraction <= 1 and math.isfinite(fraction))


def unused_row(row: dict[str, Any]) -> bool:
    """A valid row of a bucket never used yet: full, with no reset time."""
    return "remaining_fraction" in row and "resets_at" not in row


def current_rows(rows: list[Any], now: datetime) -> list[dict[str, Any]]:
    """Valid rows whose window has not reset, in order; a malformed row is
    dropped on its own and never voids the others. An unused bucket has no
    reset to pass, so it is current for as long as the reading is. A disabled bucket stays only
    while its group's weekly window is current: the suspension ends with it."""
    valid, seen = [], set()
    for row in rows:
        # A repeated (group, window) keeps the first, as the App does.
        if valid_row(row) and (row["group"], row["window"]) not in seen:
            seen.add((row["group"], row["window"]))
            valid.append(row)
    # The same horizon as the shared window rule: a reset beyond it is not a reading.
    current = [row for row in valid if unused_row(row) or "resets_at" in row
               and now.timestamp() < row["resets_at"] <= now.timestamp() + MAX_RESET_SECONDS]
    weekly = {row["group"] for row in current if row["window"] == "weekly"}
    return [row for row in valid if row in current or "disabled" in row and row["group"] in weekly]


def withheld_reason(rows: list[Any], now: datetime) -> str:
    """Why no row of a reading is current: ``quota_window_elapsed`` only when
    some bucket's reset has truly passed; a reset beyond the horizon, or no
    well-formed reading row, is ``invalid_quota_window``."""
    seen = set()
    for row in rows:
        if valid_row(row) and (row["group"], row["window"]) not in seen:
            seen.add((row["group"], row["window"]))
            if "resets_at" in row and row["resets_at"] <= now.timestamp():
                return "quota_window_elapsed"
    return "invalid_quota_window"


def flat_rows(document: dict[str, Any]) -> list[dict[str, Any]]:
    """One row per bucket of every group, in published order."""
    return [{"group": group["name"], **bucket} for group in document["groups"] for bucket in group["buckets"]]


def current_buckets(document: dict[str, Any], now: datetime) -> list[dict[str, Any]]:
    """Flat rows for the current buckets of every group, in published order."""
    return current_rows(flat_rows(document), now)


def load_quota(path: Path, now: datetime) -> tuple[dict[str, Any] | None, str | None]:
    """(document, reason). An unavailable fact returns itself with its reason."""
    try:
        if (path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077
                or path.stat().st_size > MAX_BYTES):
            raise QuotaError("quota_source_unavailable")
        document = validate(json.loads(path.read_bytes()), now)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return None, str(exc) if isinstance(exc, QuotaError) else "quota_source_unavailable"
    return document, None if document["status"] == "available" else document["reason"]
