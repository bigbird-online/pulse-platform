"""Sparse checkout keeps Unicode paths byte for byte and checks their spelling
before any Git change."""

from pathlib import Path
import subprocess
import unicodedata

import pytest

from harness_rewrite.git_workspaces import misspelled, pattern
from harness_rewrite.model import Rejected
from harness_rewrite.workspaces import sparse_paths
from tests_rewrite.test_workflow import original
from tests_rewrite.test_workspaces import allocate, drain, effect_of, git, make_setup, rows

NOTES = "笔记"  # Composed (NFC) Chinese directory.
NFD_FILE = unicodedata.normalize("NFD", "文档/résumé.md")  # Stored decomposed.
NFC_FILE = unicodedata.normalize("NFC", NFD_FILE)  # The same text, composed.
TRAILING = "尾随 "  # A directory whose name ends in a space.
FILES = {NOTES + "/周报.md": "weekly", NFD_FILE: "cv", TRAILING + "/x.md": "tail"}


def add_tree(source):
    """Commit FILES on top of HEAD through the index plumbing, so the tree holds
    exactly these bytes whatever the file system or core.precomposeUnicode does."""
    index = source / ".git" / "unicode-index"
    env = {"GIT_INDEX_FILE": str(index), "PATH": "/usr/bin:/bin:/usr/local/bin"}

    def run(*args, stdin=None):
        return subprocess.run(["git", "-C", str(source), *args], input=stdin, env=env,
                              capture_output=True, check=True).stdout

    run("read-tree", "HEAD")
    lines = b""
    for path, content in FILES.items():
        blob = run("hash-object", "-w", "--stdin", stdin=content.encode()).strip()
        lines += b"100644 " + blob + b"\t" + path.encode() + b"\n"
    run("update-index", "--index-info", stdin=lines)
    tree = run("write-tree").strip().decode()
    commit = run("-c", "user.name=t", "-c", "user.email=t@example.invalid",
                 "commit-tree", tree, "-p", "HEAD", "-m", "unicode paths").strip().decode()
    index.unlink()
    return commit


@pytest.fixture
def setup(tmp_path):
    made = make_setup(tmp_path)
    rig, bindings, commits, worker = made
    source = Path(bindings[0].source)
    commits["one"] = add_tree(source)
    # The source keeps Git's macOS default, which reads a decomposed file name
    # from disk as composed; the kernel's own Git calls must read names as
    # written without changing this shared setting.
    git(source, "config", "core.precomposeUnicode", "true")
    yield made
    assert git(source, "config", "core.precomposeUnicode") == "true"


def revise(rig, resource, sparse):
    return original(rig.send("revise_workspace", {
        "resource_id": resource["resource_id"], "resources": ["repo"],
        "sparse": sparse, "purpose": "Approved scope revision"}))["effect_ids"][0]


def listed(target):
    """Raw `sparse-checkout list` lines."""
    raw = subprocess.check_output(["git", "-C", str(target), "sparse-checkout", "list"])
    return [line.decode() for line in raw.split(b"\n") if line]


def test_composed_chinese_path_allocates_revises_and_reads_back(setup):
    rig = setup[0]
    original(allocate(setup, sparse=[NOTES]))
    drain(setup)
    [resource] = rows(rig)
    target = Path(resource["path"])
    assert resource["status"] == "observed_success" and resource["sparse"] == [NOTES]
    assert (target / NOTES / "周报.md").read_text() == "weekly"
    assert not (target / "a/result").exists()
    revision = revise(rig, resource, [NOTES, "a"])
    drain(setup)
    assert effect_of(rig, revision)["status"] == "observed_success"
    assert rows(rig)[0]["sparse"] == [NOTES, "a"]
    assert (target / "a/result").exists() and (target / NOTES / "周报.md").exists()
    assert listed(target) == ["/" + NOTES, "/a"]


def test_decomposed_file_and_trailing_space_allocate_revise_and_read_back(setup):
    rig = setup[0]
    original(allocate(setup, sparse=[NFD_FILE, TRAILING]))
    drain(setup)
    [resource] = rows(rig)
    target = Path(resource["path"])
    assert resource["status"] == "observed_success"
    assert resource["sparse"] == [NFD_FILE, TRAILING]  # Kept byte for byte.
    assert (target / NFD_FILE).read_text() == "cv"
    assert (target / TRAILING / "x.md").read_text() == "tail"
    # Unescaped, Git would drop the trailing space; the escape survives in the list.
    assert listed(target) == ["/" + NFD_FILE, "/尾随\\ "]
    revision = revise(rig, resource, [NFD_FILE.split("/")[0]])
    drain(setup)
    assert effect_of(rig, revision)["status"] == "observed_success"
    assert (target / NFD_FILE).exists() and not (target / TRAILING).exists()


def test_misspelled_allocation_fails_before_git_and_is_withdrawn_then_reallocated(setup):
    rig, bindings, _, _ = setup
    source = Path(bindings[0].source)
    worktrees = git(source, "worktree", "list", "--porcelain")
    allocation = original(allocate(setup, sparse=[NFC_FILE]))["effect_ids"][0]
    drain(setup)
    effect = effect_of(rig, allocation)
    assert effect["status"] == "observed_failure"
    [observation] = [o for o in effect["observations"] if o["outcome"] == "failure"]
    details = observation["details"]
    assert details["reason"] == "sparse_path_spelling" and details["git_unchanged"] is True
    assert details["paths"] == [{"path": NFC_FILE, "prefix": NFC_FILE, "repository": [NFD_FILE]}]
    assert details["message"] == (
        'sparse path "文档/résumé.md" is spelled "文档/re\\u0301sume\\u0301.md" in the repository')
    # Withdrawn in the same settlement; Git saw no worktree, branch or marker.
    assert rows(rig) == []
    assert git(source, "worktree", "list", "--porcelain") == worktrees
    assert git(source, "for-each-ref", "refs/heads/harness") == ""
    original(allocate(setup, sparse=[NFD_FILE]))
    drain(setup)
    [resource] = rows(rig)
    assert resource["status"] == "observed_success" and resource["sparse"] == [NFD_FILE]


def test_misspelled_revision_fails_and_restores_the_previous_scope(setup):
    rig = setup[0]
    original(allocate(setup, sparse=["a"]))
    drain(setup)
    [before] = rows(rig)
    target = Path(before["path"])
    revision = revise(rig, before, [NFC_FILE])
    drain(setup)
    assert effect_of(rig, revision)["status"] == "observed_failure"
    [restored] = rows(rig)
    assert restored == before
    assert (target / "a/result").exists() and listed(target) == ["/a"]
    corrected = revise(rig, restored, [NFD_FILE])
    drain(setup)
    assert effect_of(rig, corrected)["status"] == "observed_success"
    assert rows(rig)[0]["sparse"] == [NFD_FILE] and (target / NFD_FILE).exists()


def test_spelling_rules():
    names = {b"a", NOTES.encode(), "文档".encode(), NFD_FILE.encode()}
    assert misspelled(names, [NFD_FILE, NOTES + "/新建", "新目录/子目录"]) is None
    # A misspelled prefix fails even when the rest is new.
    assert misspelled(names, [NFC_FILE + "/x"])["paths"][0]["prefix"] == NFC_FILE
    one, other = "x/ệ", "x/ệ"  # Two non-NFC spellings of "x/ệ".
    found = misspelled({b"x", one.encode(), other.encode()}, ["x/ệ"])
    assert found["paths"][0]["repository"] == sorted([one, other], key=str.encode)
    assert "is ambiguous in the repository" in found["message"]
    assert pattern("a  ") == "/a\\ \\ "


@pytest.mark.parametrize("path", ["a*", "a?b", "[a]", "a\\b", "a\nb", "a\tb", "a b"])
def test_sparse_paths_refuse_pattern_and_control_characters(path):
    with pytest.raises(Rejected) as refused:
        sparse_paths([path])
    assert refused.value.reason.startswith("Sparse paths must be literal relative paths: ")


def test_sparse_paths_keep_unicode_spelling_exactly():
    assert sparse_paths([NFD_FILE, NOTES, TRAILING]) == [NFD_FILE, NOTES, TRAILING]


def test_a_base_that_is_no_commit_fails_unchanged_and_is_withdrawn(setup):
    rig, bindings, commits, _ = setup
    commits["one"] = git(Path(bindings[0].source), "rev-parse", commits["one"] + "^{tree}")
    allocation = original(allocate(setup))["effect_ids"][0]
    drain(setup)
    effect = effect_of(rig, allocation)
    assert effect["status"] == "observed_failure"
    assert effect["observations"][-1]["details"] == {
        "reason": "base_is_not_commit", "git_unchanged": True}
    assert rows(rig) == []


@pytest.mark.parametrize("rule", ["a", "/a/", "/a*", "/尾随 "])
def test_readback_requires_the_exact_anchored_rule(setup, rule):
    from harness_rewrite.git_workspaces import GitWorkspaces

    rig = setup[0]
    original(allocate(setup, sparse=["a", TRAILING]))
    drain(setup)
    target = Path(rows(rig)[0]["path"])
    adapter = GitWorkspaces()
    assert adapter.sparse_matches(target, ["a", TRAILING])
    # A rule naming more (unanchored `a` also checks out nested/a) or less
    # (an unescaped trailing space is dropped) is not the recorded scope.
    rules = [rule, "/尾随\\ "] if rule != "/尾随 " else ["/a", rule]
    subprocess.run(["git", "-C", str(target), "sparse-checkout", "set", "--no-cone", "--stdin"],
                   input="".join(r + "\n" for r in rules).encode(), check=True)
    assert not adapter.sparse_matches(target, ["a", TRAILING])


def test_an_earlier_attempt_resumed_after_an_unchanged_failure_changes_nothing(setup):
    """A misspelled revision fails unchanged and is withdrawn; an earlier attempt
    of the same effect, held before the adapter and resumed once HEAD no longer
    holds the path at all, must not apply the withdrawn scope."""
    from harness_rewrite.effects import Effects
    from harness_rewrite.git_workspaces import GitWorkspaces

    class Recording(GitWorkspaces):
        calls: list = []

        def apply(self, effect, content):
            self.calls.append((effect, content))
            return super().apply(effect, content)

    rig, bindings, commits, worker = setup
    original(allocate(setup, sparse=["a"]))
    drain(setup)
    [before] = rows(rig)
    target = Path(before["path"])
    revision = revise(rig, before, [NFC_FILE])
    Effects(rig.kernel, Recording(), worker).drain(rig.wi)
    assert effect_of(rig, revision)["status"] == "observed_failure" and rows(rig) == [before]
    [(effect, content)] = [c for c in Recording.calls if c[0]["effect_id"] == revision]
    # HEAD moves to a commit without 文档/, where the spelling check would pass.
    git(target, "reset", "-q", "--hard", git(target, "rev-parse", "HEAD^"))
    # It replays the recorded unchanged failure instead of acting.
    outcome, details = GitWorkspaces().apply(effect, content)
    assert (outcome, details["reason"], details["git_unchanged"]) == (
        "failure", "sparse_path_spelling", True)
    assert listed(target) == ["/a"] and (target / "a/result").exists()
    # A fenced probe of that attempt reads the same withdrawal.
    probed = GitWorkspaces().probe(effect)
    assert probed[0] == "absence" and probed[1]["reason"] == "withdrawn_intention_fenced"


class Crash(BaseException):
    pass


def crash_after_send(setup):
    """Drain once and crash after the adapter answered, before its observation."""
    from harness_rewrite.effects import Effects
    from harness_rewrite.git_workspaces import GitWorkspaces

    rig, _, _, worker = setup

    def fault(stage):
        if stage == "after_send":
            raise Crash()

    with pytest.raises(Crash):
        Effects(rig.kernel, GitWorkspaces(), worker, fault=fault).drain(rig.wi)


def test_an_unchanged_allocation_failure_recorded_before_a_crash_still_withdraws(setup):
    rig = setup[0]
    allocation = original(allocate(setup, sparse=[NFC_FILE]))["effect_ids"][0]
    crash_after_send(setup)
    assert effect_of(rig, allocation)["status"] == "attempt_started"
    drain(setup)  # The readback replays the recorded failure.
    effect = effect_of(rig, allocation)
    assert effect["status"] == "observed_failure"
    details = effect["observations"][-1]["details"]
    assert details["reason"] == "sparse_path_spelling" and details["git_unchanged"] is True
    assert rows(rig) == []
    original(allocate(setup, sparse=[NFD_FILE]))
    drain(setup)
    assert rows(rig)[0]["status"] == "observed_success"


def test_an_unchanged_revision_failure_recorded_before_a_crash_restores_the_scope(setup):
    rig = setup[0]
    original(allocate(setup, sparse=["a"]))
    drain(setup)
    [before] = rows(rig)
    target = Path(before["path"])
    revision = revise(rig, before, [NFC_FILE])
    crash_after_send(setup)
    drain(setup)
    assert effect_of(rig, revision)["status"] == "observed_failure"
    assert rows(rig) == [before] and listed(target) == ["/a"]
    corrected = revise(rig, rows(rig)[0], [NFD_FILE])
    drain(setup)
    assert effect_of(rig, corrected)["status"] == "observed_success"


@pytest.mark.parametrize("marker", ["other_effect", "truncated", "git_changed"])
def test_a_probe_does_not_settle_on_a_withdrawal_marker_it_cannot_verify(setup, marker):
    """After a revision acted, a marker naming another effect, a truncated one,
    or one whose failure is not unchanged must leave the probe unknown, never
    absence (which would cancel the revision and hide the new scope)."""
    import json as _json
    from harness_rewrite.effects import Effects
    from harness_rewrite.git_workspaces import GitWorkspaces

    class Recording(GitWorkspaces):
        calls: list = []

        def apply(self, effect, content):
            self.calls.append(effect)
            return super().apply(effect, content)

    rig, _, _, worker = setup
    original(allocate(setup, sparse=["a"]))
    drain(setup)
    revision = revise(rig, rows(rig)[0], ["a", "b"])
    Effects(rig.kernel, Recording(), worker).drain(rig.wi)
    [effect] = [e for e in Recording.calls if e["effect_id"] == revision]
    root = Path(effect["snapshot"]["binding"]["managed_root"])
    path = root / ".harness-resource-evidence" / (revision + ".withdrawn.json")
    path.write_bytes({
        "other_effect": _json.dumps({"effect_id": "op_other"}).encode(),
        "truncated": b'{"effect_id": "' + revision.encode(),
        "git_changed": _json.dumps({"effect_id": revision, "failure": {
            "reason": "sparse_path_spelling", "git_unchanged": False}}).encode(),
    }[marker])
    outcome, details = GitWorkspaces().probe(effect)
    assert outcome == "unknown"


def test_a_probe_keeps_cancelling_on_a_verified_marker(setup):
    from harness_rewrite.effects import Effects
    from harness_rewrite.git_workspaces import GitWorkspaces

    class Recording(GitWorkspaces):
        calls: list = []

        def apply(self, effect, content):
            self.calls.append(effect)
            return super().apply(effect, content)

    rig, _, _, worker = setup
    original(allocate(setup, sparse=["a"]))
    drain(setup)
    revision = revise(rig, rows(rig)[0], [NFC_FILE])
    Effects(rig.kernel, Recording(), worker).drain(rig.wi)
    [effect] = [e for e in Recording.calls if e["effect_id"] == revision]
    assert GitWorkspaces().probe(effect)[0] == "absence"


def test_a_replayed_unchanged_failure_after_a_cancel_needs_no_human_check():
    from harness_rewrite.delivery import apply_event

    def late(outcome, details):
        state = {"effects": {"e": {"effect_kind": "workspace_revise", "status": "cancelled"}}}
        apply_event(state, "EffectLateObserved", {"effect_id": "e", "observation": {
            "outcome": outcome, "details": details}})
        return state["effects"]["e"]

    agreeing = late("failure", {"reason": "sparse_path_spelling", "git_unchanged": True})
    assert "attention" not in agreeing and len(agreeing["late_observations"]) == 1
    assert late("failure", {"reason": "other"})["attention"] == "late_result_after_cancel"
    assert late("success", {})["attention"] == "late_result_after_cancel"
