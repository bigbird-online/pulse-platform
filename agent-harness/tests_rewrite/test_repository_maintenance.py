"""The production checkout stays bounded: no fetch without a new head, packs rolled up."""

import fcntl
import json
import os
from pathlib import Path
import subprocess
import time

import pytest

from harness_rewrite import repository_maintenance
from harness_rewrite.production_ledger import ProductionLedger
from tests_rewrite.test_production_ledger import Rig, git
from tests_rewrite.test_workflow import BASE


@pytest.fixture(autouse=True)
def small_pack_limit(monkeypatch):
    """The same rules at test scale: a few fetches cross the limit, not twenty."""
    monkeypatch.setattr(repository_maintenance, "PACK_LIMIT", 2)


def counted(ledger):
    calls = []
    original = ledger.git

    def recording(*args, **kwargs):
        calls.append(args[0])
        return original(*args, **kwargs)
    ledger.git = recording
    return calls


def publish_elsewhere(client, name):
    (client / name).write_text(name)
    git(client, "add", name)
    git(client, "commit", "-m", "Another node publishes " + name)
    git(client, "push", "-q", "origin", "main")


def keep_fetched_packs(repository):
    """As in production: each fetch keeps its pack, and Git's own automatic
    maintenance never runs (there a stale maintenance.lock blocked it)."""
    git(repository, "config", "fetch.unpackLimit", "1")
    git(repository, "config", "maintenance.auto", "false")


def packs(repository):
    return sorted((Path(repository) / ".git/objects/pack").glob("*.pack"))


def test_unchanged_production_head_is_observed_without_a_fetch(tmp_path):
    rig = Rig(tmp_path)
    calls = counted(rig.ledger)
    assert rig.ledger.refresh() == rig.before
    assert rig.ledger.refresh() == rig.before
    assert "fetch" not in calls and calls.count("ls-remote") == 2
    publish_elsewhere(rig.b, "other.txt")
    after = git(rig.remote, "rev-parse", "main")
    assert rig.ledger.refresh() == after
    assert calls.count("fetch") == 1
    assert git(rig.a, "for-each-ref", "refs/harness-core") == ""
    # Its own publication is already local: the write's readback fetches nothing.
    calls.clear()
    assert rig.approve()["status"] == "local_committed"
    assert "push" in calls and "fetch" not in calls
    assert rig.ledger.refresh() == git(rig.remote, "rev-parse", "main")
    assert "fetch" not in calls


def partial_clone(tmp_path):
    """A real promisor remote: a file-served authority with filters allowed."""
    remote = tmp_path / "authority.git"
    git(tmp_path, "init", "--bare", "--initial-branch=main", str(remote))
    git(remote, "config", "uploadpack.allowFilter", "true")
    writer = tmp_path / "writer"
    git(tmp_path, "clone", "-q", str(remote), str(writer))
    git(writer, "config", "user.name", "Test Writer")
    git(writer, "config", "user.email", "fixture@example.invalid")
    publish_elsewhere(writer, "first.txt")
    service = tmp_path / "service"
    git(tmp_path, "clone", "-q", "--no-local", "--filter=blob:none", "--no-checkout",
        str(remote), str(service))
    assert git(service, "config", "remote.origin.promisor") == "true"
    keep_fetched_packs(service)
    ledger = ProductionLedger({"repository": str(service), "remote": "origin",
                               "ref": "refs/heads/main", "identity": str(remote)},
                              BASE.namespace)
    return remote, writer, service, ledger


def test_the_presence_probe_sends_no_request_to_a_promisor_remote(tmp_path, monkeypatch):
    # The core gate forbids lazy fetches; here the probe alone must refrain, and the
    # control read below must reach the local file-served remote.
    monkeypatch.delenv("GIT_NO_LAZY_FETCH", raising=False)
    remote, writer, service, ledger = partial_clone(tmp_path)
    publish_elsewhere(writer, "other.txt")
    after = git(remote, "rev-parse", "main")
    trace = tmp_path / "packet.trace"
    monkeypatch.setenv("GIT_TRACE_PACKET", str(trace))
    assert not ledger.present(after)
    assert not trace.exists() or trace.read_text() == ""  # No upload-pack conversation.
    # The fixture can see one: an ordinary object read lazily fetches the commit.
    subprocess.run(["git", "-C", str(service), "cat-file", "-e", after], capture_output=True)
    assert "upload-pack" in trace.read_text() or "fetch" in trace.read_text()
    trace.unlink()
    assert ledger.present(after)  # The lazy read above brought it.
    assert not trace.exists() or trace.read_text() == ""


def sweep(rig, now, **kwargs):
    return repository_maintenance.sweep_read_refs(
        rig.a, rig.a / ".git", repository_maintenance.git, now, **kwargs)


def locks(rig):
    directory = rig.a / ".git" / repository_maintenance.READ_LOCKS
    return sorted(p.name for p in directory.iterdir()) if directory.exists() else []


def expired_refs(rig, count, *, lock_files=True):
    """`count` read refs whose readers exited long ago, each with a free lock file."""
    common = rig.a / ".git"
    old = time.time() - 2 * repository_maintenance.STALE_READ_REF
    names = [repository_maintenance.read_ref_name(old, f"{n:032x}") for n in range(count)]
    (common / repository_maintenance.READ_LOCKS).mkdir(parents=True, exist_ok=True)
    batch = "".join(f"create {name} {rig.before}\n" for name in names)
    subprocess.run(["git", "-C", str(rig.a), "update-ref", "--stdin"], input=batch.encode(),
                   check=True)
    if lock_files:
        for name in names:
            repository_maintenance.read_lock_path(common, name).write_text("")
    git(rig.a, "pack-refs", "--all", "--prune")
    return names


def test_a_paused_reader_keeps_its_packed_ref_past_any_clock(tmp_path):
    rig = Rig(tmp_path)
    publish_elsewhere(rig.b, "other.txt")
    after = git(rig.remote, "rev-parse", "main")
    original = rig.ledger.git
    swept = []

    def paused(*args, **kwargs):
        result = original(*args, **kwargs)
        if args[0] == "fetch":
            # Between this reader's fetch and its rev-parse: refs are packed,
            # loose files pruned, and the sweep's clock is a day ahead.
            git(rig.a, "pack-refs", "--all", "--prune")
            assert not list((rig.a / ".git/refs/harness-core/read").glob("*"))
            swept.append(sweep(rig, time.time() + 86400))
            assert git(rig.a, "for-each-ref", "refs/harness-core/read") != ""
        return result
    rig.ledger.git = paused
    assert rig.ledger.refresh() == after
    assert [(r["read_refs_deleted"], r["held_by_readers"]) for r in swept] == [(0, 1)]
    assert git(rig.a, "for-each-ref", "refs/harness-core") == ""  # Its own cleanup ran.
    assert not list((rig.a / ".git" / repository_maintenance.READ_LOCKS).iterdir())


HOLDER = """
import fcntl, os, sys, time
fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX)
print("held", flush=True)
time.sleep(600)
"""


def test_a_killed_readers_ref_is_deleted_and_a_live_ones_kept(tmp_path):
    import sys
    rig = Rig(tmp_path)
    common = rig.a / ".git"
    now = time.time()
    old = now - 2 * repository_maintenance.STALE_READ_REF
    names = {key: repository_maintenance.read_ref_name(old, key * 32) for key in "abcd"}
    fresh = repository_maintenance.read_ref_name(now, "e" * 32)
    legacy = repository_maintenance.READ_REF_PREFIX + "f" * 32
    for name in [*names.values(), fresh, legacy, "refs/harness-core/other"]:
        git(rig.a, "update-ref", name, rig.before)
    (common / repository_maintenance.READ_LOCKS).mkdir(parents=True)
    holders = {}
    for key in "ab":  # Two live readers in other processes.
        holders[key] = subprocess.Popen(
            [sys.executable, "-I", "-c", HOLDER,
             str(repository_maintenance.read_lock_path(common, names[key]))],
            stdout=subprocess.PIPE)
        assert holders[key].stdout.readline() == b"held\n"
    # "c": its reader exited and the kernel released its lock. "d": no lock
    # file at all, as from before this protocol.
    repository_maintenance.read_lock_path(common, names["c"]).write_text("")
    repository_maintenance.read_lock_path(common, fresh).write_text("")
    git(rig.a, "pack-refs", "--all", "--prune")
    try:
        assert sweep(rig, now)["read_refs_deleted"] == 1
        remaining = set(git(rig.a, "for-each-ref", "--format=%(refname)").splitlines())
        assert names["c"] not in remaining
        assert not repository_maintenance.read_lock_path(common, names["c"]).exists()
        assert {names["a"], names["b"], names["d"], fresh, legacy,
                "refs/harness-core/other"} <= remaining
        holders["a"].kill()  # A killed reader frees its lock with its process.
        holders["a"].wait()
        assert sweep(rig, now)["read_refs_deleted"] == 1
        remaining = set(git(rig.a, "for-each-ref", "--format=%(refname)").splitlines())
        assert names["a"] not in remaining and names["b"] in remaining
    finally:
        for holder in holders.values():
            holder.kill()
            holder.wait()


def test_a_reader_whose_ref_deletion_fails_keeps_its_lock_file_for_a_retry(tmp_path):
    rig = Rig(tmp_path)
    publish_elsewhere(rig.b, "other.txt")
    after = git(rig.remote, "rev-parse", "main")
    original = rig.ledger.git
    git_lock = rig.a / ".git/packed-refs.lock"
    git(rig.a, "config", "core.packedRefsTimeout", "0")  # Fail at once, not after Git's retry.

    def contended(*args, **kwargs):
        if args[0] == "update-ref":  # Another Git process holds packed-refs.
            git(rig.a, "pack-refs", "--all", "--prune")
            git_lock.write_text("")
        return original(*args, **kwargs)
    rig.ledger.git = contended
    assert rig.ledger.refresh() == after
    [left] = git(rig.a, "for-each-ref", "--format=%(refname)", "refs/harness-core/read")\
        .splitlines()
    assert locks(rig) == [left.removeprefix(repository_maintenance.READ_REF_PREFIX) + ".lock"]
    later = time.time() + 2 * repository_maintenance.STALE_READ_REF
    report = sweep(rig, later)  # Still contended: nothing deleted, the marker stays.
    assert report["reason"] == "ref_deletion_failed" and report["read_refs_deleted"] == 0
    assert len(locks(rig)) == 1
    git_lock.unlink()
    report = sweep(rig, later)
    assert report["complete"] and report["read_refs_deleted"] == 1
    assert git(rig.a, "for-each-ref", "refs/harness-core") == "" and locks(rig) == []


def test_contended_git_locks_never_hold_the_tick_and_the_pass_retries(
        tmp_path, monkeypatch, capsys):
    from harness_rewrite import effect_service
    from harness_rewrite.effect_service import main
    from tests_rewrite.test_effect_service import automatic

    fixture = tmp_path / "git"
    fixture.mkdir()
    rig = Rig(fixture)
    rig.approve()
    revision = git(rig.remote, "rev-parse", "main")
    names = expired_refs(rig, 64)
    git_lock = rig.a / ".git/packed-refs.lock"
    git(rig.a, "config", "core.packedRefsTimeout", "0")  # Fail at once, not after Git's retry.
    git_lock.write_text("")
    entry, _ = automatic(tmp_path, rig)
    launched = []
    monkeypatch.setattr(effect_service, "start_detached", launched.append)
    for _ in range(2):  # This tick and the next both run their work items.
        started = time.monotonic()
        assert main(entry, ["tick", "--work-items", "1"]) == 0
        response = json.loads(capsys.readouterr().out)
        assert time.monotonic() - started < 15
        assert response["status"] != "busy" and len(response["items"]) == 1
        assert response["repository_maintenance"]["status"] == "started"
        assert response["repository_maintenance"]["expired_read_locks"] == 64
    assert len(launched) == 2 and launched[0][-1] == revision
    views = tmp_path / "views"
    started = time.monotonic()
    report = repository_maintenance.run_pass(rig.a, views, revision)
    assert time.monotonic() - started < repository_maintenance.SWEEP_BUDGET
    assert report["sweep"]["reason"] == "ref_deletion_failed" and len(locks(rig)) == 64
    # A swept-but-held state is not relaunched at once; the next pass retries.
    assert main(entry, ["tick", "--work-items", "1"]) == 0
    response = json.loads(capsys.readouterr().out)
    assert response["repository_maintenance"]["status"] == "skipped"
    git_lock.unlink()
    report = repository_maintenance.run_pass(rig.a, views, revision)
    assert report["sweep"]["complete"] and report["sweep"]["read_refs_deleted"] == 64
    remaining = git(rig.a, "for-each-ref", "--format=%(refname)").splitlines()
    assert not set(names) & set(remaining) and locks(rig) == []


def test_a_sweep_stops_at_its_time_budget(tmp_path):
    rig = Rig(tmp_path)
    expired_refs(rig, 3)
    ticks = iter([0.0, 0.0, 10.0])
    report = sweep(rig, time.time(), clock=lambda: next(ticks, 10.0), budget=5.0)
    assert report["reason"] == "time_budget" and report["read_refs_deleted"] == 0
    assert len(locks(rig)) == 3
    assert sweep(rig, time.time())["read_refs_deleted"] == 3


def test_orphan_lock_files_of_readers_that_never_wrote_a_ref_are_reclaimed(tmp_path):
    import sys
    rig = Rig(tmp_path)
    common = rig.a / ".git"
    directory = common / repository_maintenance.READ_LOCKS
    directory.mkdir(parents=True)
    old = time.time() - 2 * repository_maintenance.STALE_READ_REF
    orphan = repository_maintenance.read_ref_name(old, "1" * 32)
    paused = repository_maintenance.read_ref_name(old, "2" * 32)
    fresh = repository_maintenance.read_ref_name(time.time(), "3" * 32)
    for name in (orphan, fresh):
        repository_maintenance.read_lock_path(common, name).write_text("")
    (directory / "unrelated.lock").write_text("")
    holder = subprocess.Popen(
        [sys.executable, "-I", "-c", HOLDER, str(repository_maintenance.read_lock_path(common, paused))],
        stdout=subprocess.PIPE)
    try:
        assert holder.stdout.readline() == b"held\n"
        report = sweep(rig, time.time())
        assert report["lock_files_removed"] == 1 and report["held_by_readers"] == 1
        assert sorted(p.name for p in directory.iterdir()) == sorted(
            [paused.rsplit("/", 1)[1] + ".lock", fresh.rsplit("/", 1)[1] + ".lock",
             "unrelated.lock"])
    finally:
        holder.kill()
        holder.wait()


def many_packs(rig):
    keep_fetched_packs(rig.a)
    for number in range(repository_maintenance.PACK_LIMIT + 4):
        publish_elsewhere(rig.b, f"other-{number}.txt")
        revision = rig.ledger.refresh()
    assert len(packs(rig.a)) > repository_maintenance.PACK_LIMIT
    return revision


def test_many_fetched_packs_are_rolled_up_below_the_limit(tmp_path):
    rig = Rig(tmp_path)
    revision = many_packs(rig)
    root = tmp_path / "views"
    root.mkdir()
    report = repository_maintenance.run_pass(rig.a, root, revision)
    assert report["status"] == "maintained", report
    assert report["after"]["packs"] <= repository_maintenance.PACK_LIMIT
    assert len(packs(rig.a)) <= repository_maintenance.PACK_LIMIT
    subprocess.run(["git", "-C", str(rig.a), "fsck", "--connectivity-only"], check=True,
                   capture_output=True)
    assert rig.ledger.refresh() == revision
    state = json.loads((root / repository_maintenance.STATE).read_bytes())
    assert state["failures"] == 0 and state["last"]["status"] == "maintained"
    # Below the limit the next pass leaves the checkout alone.
    assert repository_maintenance.run_pass(rig.a, root, revision)["status"] == "skipped"


def test_partial_clone_keeps_promisor_semantics_or_reports(tmp_path):
    remote, writer, service, ledger = partial_clone(tmp_path)
    for number in range(repository_maintenance.PACK_LIMIT + 2):
        publish_elsewhere(writer, f"other-{number}.txt")
        revision = ledger.refresh()
    before = packs(service)
    assert len(before) > repository_maintenance.PACK_LIMIT
    root = tmp_path / "views"
    root.mkdir()
    report = repository_maintenance.run_pass(service, root, revision)
    if report["status"] == "maintained":
        after = packs(service)
        assert len(after) <= repository_maintenance.PACK_LIMIT
        assert any(p.with_suffix(".promisor").exists() for p in after)
    else:
        # Git 2.50 and older refuse a promisor roll-up; nothing is lost.
        assert report["status"] == "warning" and report["reason"] == "repack_failed"
        assert packs(service) == before
    subprocess.run(["git", "-C", str(service), "fsck", "--connectivity-only"], check=True,
                   capture_output=True)
    assert ledger.refresh() == revision


def test_a_due_roll_up_is_started_detached_and_never_twice(tmp_path):
    rig = Rig(tmp_path)
    revision = many_packs(rig)
    root = tmp_path / "views"
    root.mkdir()
    started = []
    report = rig.ledger.schedule_maintenance(root, lambda: started.append(1))
    assert report["status"] == "started" and started == [1]
    assert len(packs(rig.a)) > repository_maintenance.PACK_LIMIT  # The tick repacked nothing.
    # While a pass holds the repository lock, ticks start no second one.
    with open(root / repository_maintenance.LOCK, "rb") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX)
        report = rig.ledger.schedule_maintenance(root, lambda: started.append(2))
        assert report["status"] == "running" and started == [1]
        assert repository_maintenance.run_pass(rig.a, root, revision) == {"status": "running"}
    assert repository_maintenance.run_pass(rig.a, root, revision)["status"] == "maintained"
    report = rig.ledger.schedule_maintenance(root, lambda: started.append(3))
    assert report["status"] == "skipped" and started == [1]
    assert report["last"]["status"] == "maintained"


def test_the_tick_launches_its_own_installed_pass(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from harness_rewrite import effect_service

    launched = []

    class Ledger:
        def refresh(self):
            return "f" * 40

        def tree(self, revision):
            return {}

        def schedule_maintenance(self, root, launch):
            launch()
            return {"status": "started"}

    monkeypatch.setattr(effect_service, "known_work_items", lambda ledger, rev: {})
    monkeypatch.setattr(effect_service, "read_journals", lambda *a: ({}, set()))
    monkeypatch.setattr(effect_service, "copies_once", lambda *a: (lambda: []))
    monkeypatch.setattr(effect_service, "start_detached", launched.append)
    root = tmp_path / "views"
    root.mkdir(mode=0o700)
    entry = tmp_path / "core/active/harness.pyz"
    host = SimpleNamespace(policy={"views_root": str(root), "pull_request_gate": {},
                                   "execution": {"mode": "automatic", "batch_budget": 8}},
                           entry=entry, worker=None)
    response = effect_service.tick(None, host, Ledger(), budget=8, work_items=1)
    assert response["repository_maintenance"] == {"status": "started"}
    [argv] = launched
    assert argv[-5:] == [str(entry), "effect-service", "maintain-repository",
                         "--revision", "f" * 40]
    monkeypatch.undo()
    spawned = []
    monkeypatch.setattr(effect_service.subprocess, "Popen",
                        lambda argv, **kwargs: spawned.append(kwargs))
    effect_service.start_detached(["true"])
    monkeypatch.undo()
    assert spawned[0]["start_new_session"] and spawned[0]["stdout"] is subprocess.DEVNULL


def test_a_failed_or_slow_pass_backs_off_and_never_raises(tmp_path, monkeypatch):
    rig = Rig(tmp_path)
    root = tmp_path / "views"
    root.mkdir()
    monkeypatch.setattr(repository_maintenance, "PACK_LIMIT", -1)
    real = repository_maintenance.git
    clock = [1_000_000.0]

    def failing(repository, *args, **kwargs):
        if "repack" in args:
            return subprocess.CompletedProcess(args, 128, b"", b"fatal: https://token@host")
        return real(repository, *args, **kwargs)

    def run(runner):
        return repository_maintenance.run_pass(rig.a, root, rig.before, run=runner,
                                               clock=lambda: clock[0])

    report = run(failing)
    assert report["status"] == "warning" and report["reason"] == "repack_failed"
    assert "token" not in repr(report)
    state = json.loads((root / repository_maintenance.STATE).read_bytes())
    assert state["failures"] == 1 and state["next_at"] == clock[0] + 900
    assert "token" not in json.dumps(state)
    # Inside the backoff neither a pass nor a tick starts one.
    assert run(real)["status"] == "backoff"
    started = []
    tick = repository_maintenance.schedule(rig.a, root, lambda: started.append(1),
                                           clock=lambda: clock[0])
    assert tick["status"] == "backoff" and started == []
    assert tick["last"]["reason"] == "repack_failed"

    def slow(repository, *args, **kwargs):
        if "repack" in args:
            clock[0] += repository_maintenance.REPACK_TIMEOUT  # The whole run elapses.
            raise subprocess.TimeoutExpired(args, repository_maintenance.REPACK_TIMEOUT)
        return real(repository, *args, **kwargs)

    clock[0] += 901
    assert run(slow)["reason"] == "repack_timed_out"
    state = json.loads((root / repository_maintenance.STATE).read_bytes())
    # Backoff counts from the pass's end, not its start.
    assert state["failures"] == 2 and state["next_at"] == clock[0] + 1800
    clock[0] += 1
    tick = repository_maintenance.schedule(rig.a, root, lambda: started.append(2),
                                           clock=lambda: clock[0])
    assert tick["status"] == "backoff" and started == []
    for _ in range(10):
        clock[0] = state["next_at"] + 1
        run(slow)
        state = json.loads((root / repository_maintenance.STATE).read_bytes())
    assert state["next_at"] - clock[0] == repository_maintenance.BACKOFF_LIMIT

    def broken(repository, *args, **kwargs):
        raise OSError("git unavailable")

    clock[0] = state["next_at"] + 1
    report = run(broken)
    assert report["status"] == "warning" and report["reason"] == "maintenance_unavailable"
    assert repository_maintenance.schedule(rig.a, root, lambda: None, run=broken)["status"] \
        == "warning"
    # A success clears the backoff.
    clock[0] = json.loads((root / repository_maintenance.STATE).read_bytes())["next_at"] + 1
    assert run(real)["status"] == "maintained"
    state = json.loads((root / repository_maintenance.STATE).read_bytes())
    assert (state["failures"], state["next_at"]) == (0, 0.0)


def test_a_live_git_maintenance_lock_defers_the_pass(tmp_path, monkeypatch):
    rig = Rig(tmp_path)
    root = tmp_path / "views"
    root.mkdir()
    monkeypatch.setattr(repository_maintenance, "PACK_LIMIT", -1)
    lock = rig.a / ".git/objects/maintenance.lock"
    lock.write_text("")
    report = repository_maintenance.run_pass(rig.a, root, rig.before)
    assert report["status"] == "deferred" and report["reason"] == "git_maintenance_running"
    assert json.loads((root / repository_maintenance.STATE).read_bytes())["failures"] == 0
    stale = time.time() - 2 * repository_maintenance.LIVE_GIT_LOCK
    os.utime(lock, (stale, stale))
    assert repository_maintenance.run_pass(rig.a, root, rig.before)["status"] == "maintained"


def test_a_timed_out_git_is_terminated_not_killed(tmp_path, monkeypatch):
    script = tmp_path / "bin/git"
    script.parent.mkdir()
    marker = tmp_path / "terminated"
    script.write_text(f"#!/bin/sh\ntrap 'touch {marker}; exit 143' TERM\nsleep 30 &\nwait\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", str(script.parent) + os.pathsep + os.environ.get("PATH", ""))
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        repository_maintenance.git(tmp_path, "repack", timeout=1.5)
    # SIGTERM lets Git remove its own lock and temporary pack.
    assert marker.exists() and time.monotonic() - started < 20


def test_the_installed_pass_entry_runs_one_pass(tmp_path, capsys):
    from harness_rewrite.effect_service import main
    from tests_rewrite.test_effect_service import automatic

    fixture = tmp_path / "git"
    fixture.mkdir()
    rig = Rig(fixture)
    entry, _ = automatic(tmp_path, rig)
    (tmp_path / "views").mkdir(mode=0o700)
    assert main(entry, ["maintain-repository", "--revision", rig.before]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "skipped"
    assert main(entry, ["maintain-repository", "--revision", "HEAD"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "invalid_input"


def test_an_audit_installation_refuses_the_pass_and_writes_nothing(tmp_path, capsys):
    from harness_rewrite.effect_service import main
    from tests_rewrite.test_effect_service import installed

    fixture = tmp_path / "git"
    fixture.mkdir()
    rig = Rig(fixture)
    revision = many_packs(rig)
    old = repository_maintenance.read_ref_name(time.time() - 3600, "a" * 32)
    git(rig.a, "update-ref", old, revision)
    (rig.a / ".git" / repository_maintenance.READ_LOCKS).mkdir(parents=True, exist_ok=True)
    repository_maintenance.read_lock_path(rig.a / ".git", old).write_text("")
    entry = installed(tmp_path, rig.ledger.config, audit=True)
    views = tmp_path / "views"
    views.mkdir(mode=0o700)
    before = packs(rig.a)
    assert main(entry, ["maintain-repository", "--revision", revision]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "policy_read_only"
    assert main(entry, ["tick"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "policy_read_only"
    assert packs(rig.a) == before
    assert list(views.iterdir()) == []
    assert old in git(rig.a, "for-each-ref", "--format=%(refname)").splitlines()


def test_an_unprotected_cache_root_refuses_the_pass(tmp_path, capsys):
    from harness_rewrite.effect_service import main
    from tests_rewrite.test_effect_service import automatic

    fixture = tmp_path / "git"
    fixture.mkdir()
    rig = Rig(fixture)
    entry, _ = automatic(tmp_path, rig)
    assert main(entry, ["maintain-repository", "--revision", rig.before]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "service_unavailable"
    assert not (tmp_path / "views").exists()  # The pass entry never creates it.
    views = tmp_path / "views"
    views.mkdir(mode=0o700)
    views.chmod(0o777)
    assert main(entry, ["maintain-repository", "--revision", rig.before]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "service_unavailable"
    assert list(views.iterdir()) == []
