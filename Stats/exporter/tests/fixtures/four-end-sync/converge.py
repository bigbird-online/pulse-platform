#!/usr/bin/env python3
"""Fast-forward registered shared checkouts to GitHub main.

Each root must be the primary worktree of the named repository and sit on
`main`. The script fetches origin/main, then only fast-forwards. It never
resets, stashes, cleans, commits or pushes; Git itself refuses a fast-forward
that would overwrite a local change, and that root is reported as blocked.

Every successful fetch leaves a sync stamp in the repository's Git directory:
the time the fetch started and the origin/main commit it left. A fetch that
finds nothing new moves no ref and writes no reflog entry, so readers that need
"origin/main was GitHub main as of T" (Stats agent_day) read the stamp.

A run started by the Relay job has the job's run id in its environment
(`RELAY_JOB_RUN_ID`, a lowercase UUID); the receipt then carries it as
`relay_run_id`, so a reader can tell this round's receipt from another's. A run
without a valid id still converges and writes no such field. The id travels in
the environment, never as an argument, so an older copy of this script ignores
it and keeps converging.

A root whose fast-forward Git refused also lists, for display only, the local
changes the incoming commits touch as `blocked_paths`. They are read after the
refusal from Git's NUL-separated path lists as raw bytes, never from its
messages, and decide nothing; if reading them fails, the field is left out.
Each entry has `path` and `kind` (`tracked`, a staged or unstaged change to a
tracked file; `untracked`, a file Git does not track). `path` is the file name
as UTF-8 text when its bytes are valid UTF-8; otherwise each invalid byte shows
as U+FFFD and the entry adds `path_hex`, the exact bytes in hex. At most 200
entries and 20000 characters of paths are written, in byte order; a longer list
keeps its first entries and sets `blocked_paths_truncated`.

Exit codes follow the Relay pre-LLM gate: 3 when every root is current or was
fast-forwarded, 1 on every run while any root is blocked or failed, 2 for
invalid arguments. Alert dedupe belongs to Relay alone: the job is convergent,
so a streak of failures alerts once after it persists.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

SCHEMA = "four_end_sync_convergence/v1"
STAMP_SCHEMA = "four_end_sync_fetch_stamp/v1"
# Under the shared checkout's Git directory.
STAMP_PATH = "four-end-sync/origin-main.json"
TRACKING = "refs/remotes/origin/main"
EXIT_CONVERGED = 3
EXIT_ATTENTION = 1
GIT_TIMEOUT = 120
# A fast-forward runs the checkout's post-merge hook; restoring file mtimes in
# the CollaborateWithAI checkout takes minutes after a large update.
MERGE_TIMEOUT = 1200
# A GitHub fetch through the local egress fails now and then and succeeds on
# the next attempt; one retry keeps such a failure out of the alerts.
FETCH_ATTEMPTS = 2
FETCH_RETRY_SECONDS = 20
# Relay names each run with a lowercase UUID (crypto.randomUUID).
RUN_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# Written to `blocked_paths`; a longer list keeps its first entries and says it was cut.
BLOCKED_PATHS = 200
BLOCKED_CHARS = 20000


class Blocked(Exception):
    """The root needs a person; nothing was changed."""


def raw_paths(root: Path, *args: str) -> set[bytes]:
    """A NUL-separated Git path list as raw bytes, for display only."""
    result = subprocess.run(["git", "-C", str(root), *args, "-z"], capture_output=True, timeout=GIT_TIMEOUT,
                            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}, check=True)
    return set(result.stdout.split(b"\0")) - {b""}


def collisions(changed: set[bytes], tracked: set[bytes], untracked: set[bytes],
               ignorecase: bool) -> list[tuple[bytes, str]]:
    """Local paths an incoming change touches: the same path, or a file where a directory comes or goes.

    Names compare as their exact bytes (surrogateescape keeps a byte that is not
    UTF-8 apart from U+FFFD), case-folded when the checkout ignores case; the
    local path is kept as it is on disk.
    """
    def key(path: bytes) -> str:
        name = os.fsdecode(path)
        return name.casefold() if ignorecase else name

    def parents(name: str):
        return (name[:i] for i, char in enumerate(name) if char == "/")
    incoming = {key(path) for path in changed}
    above = {parent for name in incoming for parent in parents(name)}
    return [(path, "tracked" if path in tracked else "untracked") for path in sorted(tracked | untracked)
            if key(path) in incoming or key(path) in above or any(p in incoming for p in parents(key(path)))]


def blocked_paths(root: Path, target: str) -> dict:
    """What a refused fast-forward has in its way, for the receipt only; {} when it cannot be read."""
    try:
        ignorecase = subprocess.run(["git", "-C", str(root), "config", "--bool", "core.ignorecase"],
                                    capture_output=True, timeout=GIT_TIMEOUT).stdout.strip() == b"true"
        changed = raw_paths(root, "diff", "--name-only", "--no-renames", "HEAD", target)
        tracked = (raw_paths(root, "diff", "--cached", "--name-only", "--no-renames", "HEAD")
                   | raw_paths(root, "diff", "--name-only", "--no-renames"))
        untracked = raw_paths(root, "ls-files", "--others", "--exclude-standard")
        entries, size = [], 0
        for path, kind in collisions(changed, tracked, untracked, ignorecase):
            try:
                entry = {"path": path.decode("utf-8"), "kind": kind}
            except UnicodeDecodeError:
                entry = {"path": path.decode("utf-8", "replace"), "path_hex": path.hex(), "kind": kind}
            size += len(entry["path"])
            if len(entries) == BLOCKED_PATHS or size > BLOCKED_CHARS:
                return {"blocked_paths": entries, "blocked_paths_truncated": True}
            entries.append(entry)
        return {"blocked_paths": entries} if entries else {}
    except Exception:  # Display only: whatever goes wrong here must not change the result.
        return {}


def run_id() -> str | None:
    value = os.environ.get("RELAY_JOB_RUN_ID", "")
    return value if RUN_ID.fullmatch(value) else None


def slug_of(url: str) -> str:
    """owner/repo from https, scp-style or ssh-alias GitHub remotes."""
    match = re.search(r"[:/]([^/:]+/[^/]+?)(?:\.git)?/?$", url.strip())
    if not match:
        raise Blocked(f"remote URL has no owner/repository: {url}")
    return match.group(1).lower()


def summary(result: subprocess.CompletedProcess) -> str:
    lines = [line.strip() for line in (result.stderr or result.stdout).splitlines() if line.strip()]
    return " | ".join(lines)[:400] or f"exit {result.returncode}"


def git(root: Path, *args: str, timeout: float = GIT_TIMEOUT) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True,
        timeout=timeout, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    if result.returncode:
        raise Blocked(f"git {args[0]}: {summary(result)}")
    return result.stdout.strip()


def fetch(root: Path, fetch_tool: str | None) -> None:
    if fetch_tool:
        command = [fetch_tool, "--repo", str(root)]
    else:
        command = ["git", "-C", str(root), "fetch", "--quiet", "--no-tags", "origin",
                   "+refs/heads/main:refs/remotes/origin/main"]
    for attempt in range(FETCH_ATTEMPTS):
        if attempt:
            time.sleep(FETCH_RETRY_SECONDS)
        result = subprocess.run(command, capture_output=True, text=True, timeout=GIT_TIMEOUT * 3,
                                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        if not result.returncode:
            return
    raise Blocked(f"fetch failed: {summary(result)}")


def blob(root: Path, revision: str, path: str) -> bytes | None:
    result = subprocess.run(["git", "-C", str(root), "cat-file", "blob", f"{revision}:{path}"],
                            capture_output=True, timeout=GIT_TIMEOUT)
    return result.stdout if result.returncode == 0 else None


def paths(root: Path, *args: str) -> set[str]:
    return set(git(root, *args, "-z").split("\0")) - {""}


def fast_forward(root: Path, head: str, target: str) -> list[str]:
    """Fast-forward; local edits that already equal GitHub's bytes do not block.

    An Agent that edited a shared checkout and published the same content
    leaves "landed" dirt. Only when every local change the incoming commits
    touch is byte-identical to GitHub's version are those paths set aside so
    the merge can recreate them; any other difference blocks unchanged.
    """
    try:
        git(root, "merge", "--ff-only", "--quiet", target, timeout=MERGE_TIMEOUT)
        return []
    except Blocked as refused:
        changed = paths(root, "diff", "--name-only", head, target)
        dirty = paths(root, "diff", "--name-only", "HEAD") | paths(root, "ls-files", "--others", "--exclude-standard")
        colliding = sorted(changed & dirty)
        incoming = {path: blob(root, target, path) for path in colliding}
        if not colliding or any(
                content is None or (root / path).is_symlink() or not (root / path).is_file()
                or (root / path).read_bytes() != content for path, content in incoming.items()):
            raise refused
    for path in colliding:
        if blob(root, head, path) is None:
            (root / path).unlink()
        else:
            git(root, "checkout", "--quiet", head, "--", path)
    try:
        git(root, "merge", "--ff-only", "--quiet", target, timeout=MERGE_TIMEOUT)
    except Blocked:
        for path, content in incoming.items():
            (root / path).write_bytes(content)
        raise
    return colliding


def converge(root: Path, slug: str, fetch_tool: str | None) -> dict:
    row: dict = {"root": str(root), "repository": slug}
    try:
        if Path(git(root, "rev-parse", "--show-toplevel")).resolve() != root.resolve():
            raise Blocked("path is not the repository root")
        git_dir, common_dir = git(root, "rev-parse", "--absolute-git-dir", "--git-common-dir").splitlines()
        if Path(git_dir).resolve() != (root / common_dir).resolve():
            raise Blocked("path is a linked worktree, not the shared checkout")
        if slug_of(git(root, "remote", "get-url", "origin")) != slug.lower():
            raise Blocked("origin is not the registered repository")
        branch = git(root, "symbolic-ref", "--quiet", "--short", "HEAD")
        if branch != "main":
            raise Blocked(f"checkout is on {branch}, not main")
        # Taken before the fetch: GitHub main at this moment is contained in what it brings.
        started = datetime.now(timezone.utc).isoformat()
        fetch(root, fetch_tool)
        head = git(root, "rev-parse", "HEAD")
        target = git(root, "rev-parse", TRACKING)
        write_receipt(Path(git_dir) / STAMP_PATH, {"schema": STAMP_SCHEMA, "ref": TRACKING,
                                                   "sha": target, "synced_at": started})
        row.update(before=head, target=target, synced_at=started)
        if head == target:
            row["status"] = "current"
        elif subprocess.run(["git", "-C", str(root), "merge-base", "--is-ancestor", head, target]).returncode == 0:
            try:
                landed = fast_forward(root, head, target)
            except Blocked as refused:
                refused.shown = blocked_paths(root, target)
                raise
            row["status"] = "fast_forwarded"
            if landed:
                row["landed_paths"] = landed
        elif subprocess.run(["git", "-C", str(root), "merge-base", "--is-ancestor", target, head]).returncode == 0:
            raise Blocked("local main has commits that are not on GitHub")
        else:
            raise Blocked("local main and GitHub main have diverged")
        row["after"] = git(root, "rev-parse", "HEAD")
        row["dirty_paths"] = len(git(root, "status", "--porcelain").splitlines())
    except Blocked as error:
        row.update(status="blocked", reason=str(error), **getattr(error, "shown", {}))
    except (OSError, subprocess.TimeoutExpired) as error:
        row.update(status="failed", reason=f"{type(error).__name__}: {error}")
    return row


def write_receipt(path: Path, receipt: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=".receipt-", dir=path.parent)
    with os.fdopen(fd, "w") as handle:
        json.dump(receipt, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    os.replace(temporary, path)


def parse_root(value: str) -> tuple[Path, str]:
    path, separator, slug = value.partition("=")
    if not separator or not Path(path).is_absolute() or not re.fullmatch(r"[\w.-]+/[\w.-]+", slug):
        raise argparse.ArgumentTypeError("expected /absolute/path=owner/repository")
    return Path(path), slug


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", action="append", type=parse_root, required=True,
                        help="/absolute/shared/checkout=owner/repository; repeat per repository")
    parser.add_argument("--fetch-tool", help="command run as TOOL --repo ROOT instead of git fetch")
    parser.add_argument("--receipt", type=Path, required=True)
    args = parser.parse_args(argv)
    args.receipt.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(args.receipt.with_suffix(".lock"), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("four-end-sync: previous run still in progress", file=sys.stderr)
            return EXIT_ATTENTION
        rows = [converge(root, slug, args.fetch_tool) for root, slug in args.root]
        run = run_id()
        receipt = {"schema": SCHEMA, "observed_at": datetime.now(timezone.utc).isoformat(),
                   "host": os.uname().nodename, **({"relay_run_id": run} if run else {}), "roots": rows}
        write_receipt(args.receipt, receipt)
    problems = [row for row in rows if row["status"] in {"blocked", "failed"}]
    for row in rows:
        print(f"{row['repository']} {row['status']}" + (f": {row['reason']}" if "reason" in row else ""),
              file=sys.stderr if row in problems else sys.stdout)
    return EXIT_ATTENTION if problems else EXIT_CONVERGED


if __name__ == "__main__":
    raise SystemExit(main())
