"""Exploratory WI N03 slice 1: launching a standard project from a goal-map stone.

Spec: agent-harness/project-specs/harness-exploratory-wi-design.md, section 14. Each test
name is the anchor a section of that spec cites.
"""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys

import pytest

from harness_rewrite import Command, Kernel, Query, SourceInput, project_page
from harness_rewrite import launch as launching
from harness_rewrite.guide import GUIDES
from harness_rewrite.model import Rejected, digest
from tests_rewrite.released_kernels import released_kernel
from tests_rewrite.test_default_affiliation import state
from tests_rewrite.test_exploratory_control import decide as control, reopen
from tests_rewrite.test_exploratory_goal_map import MAP, changed, started, write
from tests_rewrite.test_exploratory_wi import EXPLORE, code, create, terminate
from tests_rewrite.test_exploratory_wi import switching as switching  # noqa: F401  (fixture)
from tests_rewrite.test_native_host import native as native  # noqa: F401  (fixture)
from tests_rewrite.test_external_entry import external as external  # noqa: F401  (fixture)
from tests_rewrite.test_production_ledger import git
from tests_rewrite.test_relay_session import rig as relay_rig  # noqa: F401  (fixture)
from tests_rewrite.test_workflow import DEFINITION

PROJECT = {k: v for k, v in DEFINITION.items() if k != "owner"} | {
    "summary": "Split one week of cost by WI and compare with the bill"}


def data_for(wi, stone="S2", version=1):
    return {**PROJECT, "origin": {"work_item_id": wi, "stone": stone, "version": version}}


def approval(data, message="可以，从 S2 发起这个项目"):
    return SourceInput("native-confirmation", "native_human", message.encode(), "launch_project",
                       digest({"intent": "launch_project", "work_item_id": None, "input": data}))


def launch(rig, wi, stone="S2", version=1, request="launch", data=None, source=None, session=None):
    data = data or data_for(wi, stone, version)
    holder = rig.context
    rig.context = replace(rig.context, actor="producer", source=source or approval(data),
                          **({"session": session} if session else {}))
    try:
        return rig.kernel.execute(Command(request, "launch_project", data), "native")
    finally:
        if session:
            rig.context = replace(rig.context, session=holder.session)


def project_of(response):
    assert response["status"] == "local_committed", response
    return response["work_item"]["id"]


def explored(tmp_path):
    """A started exploratory WI with goal map version 1, where S2 is the active stone."""
    rig, wi = started(tmp_path)
    assert write(rig, wi, {"based_on": 0, "map": MAP}, "map-1")["status"] == "local_committed"
    return rig, wi


def preview_of(text):
    """The pulse-confirm block a refusal or preview carries, as the Agent pastes it."""
    start = text.index("```pulse-confirm")
    return text[start:text.index("\n```", start) + 4]


def projects(rig, wi):
    view = rig.kernel.inspect(Query(wi), "native")["result"]["current_observation"]
    return {p["id"]: p for p in view["exploratory"].get("projects", [])}


def end(rig, project, request):
    """The human terminates a launched project."""
    return control(rig, "terminate_work", {"kind": "cancelled", "reason": "S2 answered without it"},
                   project, request)


def write_back(rig, wi, based_on, projects_, request, status="stood", edits=None):
    the_map = changed(stones__S2__status=status, **(edits or {}))
    return write(rig, wi, {"based_on": based_on, "map": the_map, "written_back": projects_}, request)


def test_a_launched_project_is_a_standard_draft_on_the_exploratory_area_not_a_child(tmp_path):
    rig, wi = explored(tmp_path)
    launched = launch(rig, wi)
    project = project_of(launched)
    origin = {"work_item_id": wi, "stone": "S2", "version": 1}
    result = launched["result"]["original_request_result"]
    assert (result["created"], result["origin"], result["work_item_id"]) == (True, origin, project)
    current, _ = state(rig, project)
    assert (current["profile"], current["status"], current.get("parent")) == ("standard", "draft", None)
    assert current["origin"] == origin and current["definition"]["owner"] == "producer"
    assert current["affiliation"]["admission_ref"] == "OA-PULSE"
    assert current["affiliation"]["inherited_from"] == wi
    view = rig.kernel.inspect(Query(project), "native")["result"]["current_observation"]
    assert view["origin"] == origin and view["parent"] is None
    explored_view = rig.kernel.inspect(Query(wi), "native")["result"]["current_observation"]
    assert explored_view["children"] == []
    [row] = explored_view["exploratory"]["projects"]
    assert {k: row[k] for k in ("id", "stone", "version", "status", "outcome", "pending")} == {
        "id": project, "stone": "S2", "version": 1, "status": "draft", "outcome": None, "pending": False}


def test_launch_needs_the_humans_approval(tmp_path):
    rig, wi = explored(tmp_path)
    before = git(rig.remote, "rev-parse", "main")
    agent = launch(rig, wi, request="agent", source=SourceInput("agent", "native_agent", b"Agent launches"))
    assert code(agent) == "source_invalid" and "human's approval" in agent["error"]["reason"], agent
    other = launch(rig, wi, request="other", source=approval(data_for(wi, "S3")))
    assert code(other) == "source_invalid", other
    assert git(rig.remote, "rev-parse", "main") == before
    assert projects(rig, wi) == {}


def test_only_the_holder_launches_from_an_active_stone_of_the_latest_map(tmp_path):
    rig, wi = explored(tmp_path)
    refused = launch(rig, wi, request="elsewhere", session="another-session")
    assert code(refused) == "authority_denied", refused
    for stone, version, expected in (("S3", 1, "domain_conflict"), ("S9", 1, "invalid_input"),
                                     ("S2", 0, "domain_conflict")):
        refused = launch(rig, wi, stone, version, request=f"bad-{stone}-{version}")
        assert code(refused) == expected, (stone, version, refused)
    assert write(rig, wi, {"based_on": 1, "map": changed(stones__S3__text="Ask Duke again")},
                 "map-2")["status"] == "local_committed"
    stale = launch(rig, wi, "S2", 1, request="stale")
    assert code(stale) == "domain_conflict", stale
    assert stale["error"]["reason"].startswith("The goal map is at version 2, not 1")
    assert projects(rig, wi) == {}
    # Only exploratory work launches projects, and only once it has started.
    project = project_of(launch(rig, wi, "S2", 2, request="first"))
    refused = launch(rig, project, "S2", 1, request="from-standard")
    assert code(refused) == "domain_conflict", refused
    draft = create(rig, {**EXPLORE, "operating_area": "OA-OTHER"}, request="other-oa")
    refused = launch(rig, draft["work_item"]["id"], request="from-draft")
    assert code(refused) == "domain_conflict", refused


def test_one_stone_has_at_most_one_project_in_progress(tmp_path):
    rig, wi = explored(tmp_path)
    project_of(launch(rig, wi))
    second = launch(rig, wi, request="second")
    assert code(second) == "domain_conflict", second
    assert "in progress" in second["error"]["reason"]
    assert len(projects(rig, wi)) == 1


def test_concurrent_launches_on_one_stone_are_decided_again(tmp_path):
    rig, wi = explored(tmp_path)
    other = rig.client(rig.backend(rig.b))
    first_kernel = rig.kernel

    def race(stage):
        if stage == "before_push":
            rig.ledger.fault = lambda _: None
            saved, rig.kernel = rig.context, other
            assert launch(rig, wi, request="competing")["status"] == "local_committed"
            rig.kernel, rig.context = first_kernel, saved

    rig.ledger.fault = race
    raced = launch(rig, wi, request="original")
    assert code(raced) == "ledger_conflict", raced
    retried = launch(rig, wi, request="original")
    assert code(retried) == "domain_conflict", retried
    assert len(projects(rig, wi)) == 1


def test_the_map_keeps_a_stone_with_a_project_in_progress(tmp_path):
    rig, wi = explored(tmp_path)
    project_of(launch(rig, wi))
    removed = {**MAP, "stones": [MAP["stones"][0], MAP["stones"][2]], "edges": MAP["edges"][1:],
               "next_steps": MAP["next_steps"][1:]}
    for request, the_map in (("remove", removed), ("settle", changed(stones__S2__status="stood"))):
        refused = write(rig, wi, {"based_on": 1, "map": the_map}, request)
        assert code(refused) == "invalid_input", refused
        assert refused["error"]["reason"].startswith("stone S2: project ")
    kept = write(rig, wi, {"based_on": 1, "map": changed(stones__S3__text="Ask Duke later")}, "other-stone")
    assert kept["status"] == "local_committed", kept


def test_an_ended_project_waits_for_its_write_back(tmp_path):
    rig, wi = explored(tmp_path)
    project = project_of(launch(rig, wi))
    early = write_back(rig, wi, 1, [project], "early")
    assert code(early) == "invalid_input" and "not waiting for a write-back" in early["error"]["reason"]
    assert end(rig, project, "end")["status"] == "local_committed"
    row = projects(rig, wi)[project]
    assert row["status"] == "terminated" and row["pending"] is True
    outcome = row["outcome"]
    assert (outcome["kind"], outcome["termination"], outcome["reason"]) == (
        "terminated", "cancelled", "S2 answered without it")
    assert outcome["at"] == "2026-10-09T00:00:00Z" and outcome["request_id"] == "end"
    # A pending project's stone stays on the map until the write-back.
    removed = {**MAP, "stones": [MAP["stones"][0], MAP["stones"][2]], "edges": MAP["edges"][1:],
               "next_steps": MAP["next_steps"][1:]}
    refused = write(rig, wi, {"based_on": 1, "map": removed}, "remove")
    assert code(refused) == "invalid_input", refused
    written = write_back(rig, wi, 1, [project], "write-back")
    assert written["status"] == "local_committed", written
    row = projects(rig, wi)[project]
    assert row["pending"] is False and row["outcome"] == outcome
    maps = rig.kernel.inspect(Query(wi), "native")["result"]["current_observation"]["exploratory"]["goal_maps"]
    assert maps[-1]["written_back"] == [{"project": project, "round": 1}]
    again = write_back(rig, wi, 2, [project], "again")
    assert code(again) == "invalid_input", again


def test_write_back_excludes_launch_and_reopen_until_it_is_settled(tmp_path):
    rig, wi = explored(tmp_path)
    earlier = project_of(launch(rig, wi, request="launch-earlier"))
    assert end(rig, earlier, "end-earlier")["status"] == "local_committed"
    assert write_back(rig, wi, 1, [earlier], "back-earlier", status="active")["status"] == "local_committed"
    a = project_of(launch(rig, wi, version=2, request="launch-a"))
    assert end(rig, a, "end-a")["status"] == "local_committed"
    blocked = launch(rig, wi, version=2, request="launch-b")
    assert code(blocked) == "domain_conflict" and "waits for its write-back" in blocked["error"]["reason"]
    other = reopen(rig, earlier, "reopen-earlier")
    assert code(other) == "domain_conflict" and "waits for its write-back" in other["error"]["reason"]
    assert reopen(rig, a, "reopen-a")["status"] == "local_committed"
    assert projects(rig, wi)[a]["pending"] is False
    assert end(rig, a, "end-a-again")["status"] == "local_committed"
    assert projects(rig, wi)[a]["pending"] is True
    assert write_back(rig, wi, 2, [a], "back-a", status="active")["status"] == "local_committed"
    assert launch(rig, wi, version=3, request="launch-b-after")["status"] == "local_committed"


def test_reopening_a_launched_project_follows_its_stone(tmp_path):
    rig, wi = explored(tmp_path)
    a = project_of(launch(rig, wi))
    assert end(rig, a, "end-a")["status"] == "local_committed"
    assert write_back(rig, wi, 1, [a], "back-a")["status"] == "local_committed"
    settled = reopen(rig, a, "reopen-settled")
    assert code(settled) == "domain_conflict" and "stone S2 is stood" in settled["error"]["reason"]
    # The recovery rule: a map version puts the stone back to active first.
    assert write(rig, wi, {"based_on": 2, "map": MAP}, "map-3")["status"] == "local_committed"
    b = project_of(launch(rig, wi, version=3, request="launch-b"))
    busy = reopen(rig, a, "reopen-busy")
    assert code(busy) == "domain_conflict" and f"{b} is in progress" in busy["error"]["reason"]
    assert end(rig, b, "end-b")["status"] == "local_committed"
    assert write_back(rig, wi, 3, [b], "back-b", status="active")["status"] == "local_committed"
    assert reopen(rig, a, "reopen-a")["status"] == "local_committed"
    assert state(rig, a)[0]["status"] == "draft"
    assert terminate(rig, wi, request="end-exploration")["status"] == "local_committed"
    assert end(rig, a, "end-a-again")["status"] == "local_committed"
    ended = reopen(rig, a, "reopen-after-exploration")
    assert code(ended) == "domain_conflict" and "has ended" in ended["error"]["reason"]


@pytest.mark.parametrize("first", ["launch", "settle"])
def test_launch_and_a_map_change_race_without_two_projects_or_a_settled_busy_stone(tmp_path, first):
    rig, wi = explored(tmp_path)
    other = rig.client(rig.backend(rig.b))
    first_kernel = rig.kernel
    settle = {"based_on": 1, "map": changed(stones__S2__status="stood")}

    def competing():
        if first == "launch":
            assert launch(rig, wi, request="competing")["status"] == "local_committed"
        else:
            assert write(rig, wi, settle, "competing")["status"] == "local_committed"

    def race(stage):
        if stage == "before_push":
            rig.ledger.fault = lambda _: None
            saved, rig.kernel = rig.context, other
            competing()
            rig.kernel, rig.context = first_kernel, saved

    rig.ledger.fault = race
    original = (lambda: write(rig, wi, settle, "original")) if first == "launch" else (
        lambda: launch(rig, wi, request="original"))
    assert code(original()) == "ledger_conflict"
    retried = original()
    if first == "launch":
        assert code(retried) == "invalid_input" and retried["error"]["reason"].startswith("stone S2: project ")
    else:
        assert code(retried) == "domain_conflict", retried
    rows = projects(rig, wi)
    assert len(rows) == (1 if first == "launch" else 0)


def test_project_changes_redraw_the_exploratory_page(tmp_path):
    rig, wi = explored(tmp_path)
    views = tmp_path / "views"
    rig.kernel = Kernel(rig.a.parent / "must-not-exist.sqlite", lambda _: rig.context, storage=rig.ledger,
                        clock=lambda: "2026-10-09T00:00:00Z", pages=views)
    project = project_of(launch(rig, wi))
    page = views / (wi + ".html")
    assert project in page.read_text() and "草稿" in page.read_text()
    assert f"发起自 {wi} 的石头 S2（第 1 版）" in (views / (project + ".html")).read_text()
    assert end(rig, project, "end")["status"] == "local_committed"
    text = page.read_text()
    assert "已终止" in text and "待写回" in text
    assert reopen(rig, project, "reopen")["status"] == "local_committed"
    assert "待写回" not in page.read_text()


def test_a_completed_project_shows_its_completion_from_its_journal():
    """The overlay reads a completion from the project's own journal: kind, time and request."""
    history = [{"request_id": "create", "at": "2026-12-01T00:00:00Z", "events": [
                   {"kind": "WorkItemCreated", "payload": {}}]},
               {"request_id": "complete", "at": "2026-12-02T00:00:00Z", "events": [
                   {"kind": "WorkCompleted", "payload": {"record_ids": ["R1"]}}]}]
    project = {"status": "completed", "origin": {"work_item_id": "wi_x", "stone": "S2", "version": 1},
               "execution_round": 1, "definition": {"summary": "Split cost"}}
    row = launching.row("wi_p", project, history, "completed")
    assert row["outcome"] == {"kind": "completed", "at": "2026-12-02T00:00:00Z", "request_id": "complete"}
    text = project_page.project_rows([{**row, "pending": True}])
    assert "已完成" in text and "2026-12-02" in text and "待写回" in text and "wi_p" in text
    assert "Split cost" not in text


def test_launch_through_the_host_needs_the_humans_latest_message(switching):  # noqa: F811
    rig, kernel, host, wi, proc, target = switching
    from tests_rewrite.test_exploratory_wi import message

    data = data_for(target)
    with pytest.raises(Rejected) as refused:
        host.prepare("launch_project", data, None, 1, (), None)
    assert refused.value.code == "needs_confirmation" and launching.preview(data) in refused.value.reason
    approved = message(host, "launch-approve", "可以，发起")
    message(host, "launch-later", "先别发起")
    with pytest.raises(Rejected) as refused:
        host.prepare("launch_project", data, None, 1, (), approved)
    assert refused.value.code == "source_invalid"


def test_the_launch_guide_and_the_write_back_field():
    guide = GUIDES["launch_project"]
    assert guide["required"]["origin"].startswith("{work_item_id, stone, version}")
    assert "human_input_ref" in guide and "latest" in guide["human_input_ref"]
    assert "confirmation code" in guide["human_input_ref"]
    assert "written_back" in GUIDES["write_goal_map"]["optional"]


def test_released_reader_refuses_launched_projects(tmp_path):
    old = released_kernel("e7fec2599de6f82a9b16449cb97bf89cef0668fe", tmp_path / "released")
    (tmp_path / "rig").mkdir()
    rig, wi = explored(tmp_path / "rig")
    project = project_of(launch(rig, wi))
    events = [e for h in state(rig, project)[1] for e in h["events"]]
    script = ("import json,sys; sys.path.insert(0, sys.argv[1]);"
              "from harness_rewrite.domain import reduce; from harness_rewrite.model import Rejected\n"
              "try:\n reduce(None, json.load(sys.stdin)); print('read')\n"
              "except Rejected as exc: print(exc.code)")
    result = subprocess.run([sys.executable, "-I", "-c", script, str(old)],
                            input=json.dumps(events), capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "journal_reader_upgrade_required"



def test_launch_through_the_cli_binds_the_definition_the_human_was_shown(switching, tmp_path, monkeypatch,  # noqa: F811
                                                                         capsys):
    """#2012 R1 P1-1, P1-2: the native execute interface leaves launch_project without a WI and
    finds the generation through its origin; the Host checks the reply the human answered shows
    the confirmation code of this exact origin and project definition."""
    from tests_rewrite.test_exploratory_control import POLICY, native_execute, say
    from tests_rewrite.test_exploratory_wi import message

    rig, kernel, host, wi, proc, target = switching

    def with_policy(handle):
        return replace(host.authenticate(handle), admission_policy=POLICY)

    owner = Kernel(Path(host.policy["database"]), with_policy, writer_id=kernel._writer_id)
    generation = kernel.inspect(Query(target), host.handle)["work_item"]["generation"]
    host.prepare("start_work", {}, target, generation, (), message(host, "launch-start", "开工"),
                 profile="exploratory")
    started = owner.execute(Command("launch-start", "start_work", {}, target), host.handle)
    assert started["status"] == "local_committed", started["error"]
    the_map = {"based_on": 0, "map": MAP}
    generation = kernel.inspect(Query(target), host.handle)["work_item"]["generation"]
    host.prepare("write_goal_map", the_map, target, generation, (), profile="exploratory")
    mapped = owner.execute(Command("launch-map", "write_goal_map", the_map, target), host.handle)
    assert mapped["status"] == "local_committed", mapped["error"]
    # The definition may cite an earlier launch's code; only the block's code field counts.
    earlier = launching.confirmation_code({**data_for(target), "what": "An earlier try"})
    data = {**data_for(target), "why": f"Stone S2 needs a real split; {earlier} stalled"}
    code_ = launching.confirmation_code(data)
    assert code_ != earlier and code_.startswith("launch-")

    def attempt(request, ref):
        return native_execute(host, "launch_project", data, None, ref, request, tmp_path, monkeypatch, capsys)

    # The first call, without a human reference, returns the preview to show; nothing is written.
    asked = attempt("launch-ask", None)
    assert asked["status"] == "needs_confirmation" and code(asked) == "needs_confirmation", asked
    block = preview_of(asked["error"]["reason"])
    assert block == launching.preview(data) and f"code: {code_}" in block
    assert kernel.inspect(Query(target), host.handle)["result"]["current_observation"]["exploratory"].get(
        "projects") is None
    say(host, f"从 S2 发起这个项目，请确认：\n{block}")
    # Only a reply of the code alone (or 确认/同意/approve and the code) approves.
    for request, answer in (("launch-no", f"不 {code_}"), ("launch-question", f"{code_}?"),
                            ("launch-later", f"先别，{code_}"), ("launch-ok", "可以")):
        refused = attempt(request, message(host, request, answer))
        assert code(refused) == "source_invalid" and code_ in refused["error"]["reason"], (answer, refused)
    # The block the Agent showed differs from this launch in one line.
    say(host, "请确认：\n" + block.replace(f"what: {data['what']}", "what: Something else"))
    changed_ = attempt("launch-changed", message(host, "launch-changed", code_))
    assert code(changed_) == "source_invalid" and "what:" in changed_["error"]["reason"], changed_
    # The code without the block.
    say(host, f"确认码 {code_}")
    bare = attempt("launch-bare", message(host, "launch-bare", code_))
    assert code(bare) == "source_invalid" and "pulse-confirm" in bare["error"]["reason"], bare
    say(host, f"从 S2 发起这个项目，请确认：\n{block}")
    launched = attempt("launch", message(host, "launch-yes", f"  {code_}  "))
    assert launched["status"] == "local_committed", launched
    project = launched["work_item"]["id"]
    assert project != target and project != wi
    current = kernel.inspect(Query(project), host.handle)["result"]["current_observation"]
    assert current["origin"] == {"work_item_id": target, "stone": "S2", "version": 1}


def test_the_kernel_records_the_launch_confirmation_code(tmp_path):
    rig, wi = explored(tmp_path)
    agent = launch(rig, wi, request="agent", source=SourceInput("agent", "native_agent", b"Agent launches"))
    shown = launching.confirmation_code(data_for(wi))
    assert code(agent) == "source_invalid" and shown in agent["error"]["reason"], agent
    project = project_of(launch(rig, wi))
    [launched] = [e for h in state(rig, project)[1] for e in h["events"] if e["kind"] == "ProjectLaunched"]
    assert launched["payload"]["confirmation_code"] == shown


def test_the_write_back_response_reads_its_own_settlement(tmp_path):
    """#2012 R1 P1-3: the write-back's own response shows the project settled."""
    rig, wi = explored(tmp_path)
    project = project_of(launch(rig, wi))
    assert end(rig, project, "end")["status"] == "local_committed"
    written = write_back(rig, wi, 1, [project], "write-back")
    [row] = written["result"]["current_observation"]["exploratory"]["projects"]
    assert row["pending"] is False, row
    assert projects(rig, wi)[project]["pending"] is False


def test_a_late_map_page_does_not_hide_a_new_project(tmp_path):
    """#2012 R1 P1-4: a map write's page published after the first launch redrew the page
    still lists the project."""
    rig, wi = explored(tmp_path)
    views = tmp_path / "views"
    other = rig.client(rig.backend(rig.b))
    other._pages = views
    launched: list[str] = []

    def after_commit(stage):
        if stage == "after_commit" and not launched:
            saved, first = rig.context, rig.kernel
            rig.kernel = other
            launched.append(project_of(launch(rig, wi, version=2, request="launch-between")))
            rig.kernel, rig.context = first, saved

    rig.kernel = Kernel(rig.a.parent / "must-not-exist.sqlite", lambda _: rig.context, storage=rig.ledger,
                        clock=lambda: "2026-10-09T00:00:00Z", pages=views, fault=after_commit)
    assert write(rig, wi, {"based_on": 1, "map": changed(stones__S3__text="Ask Duke later")},
                 "map-2")["status"] == "local_committed"
    [project] = launched
    assert project in (views / (wi + ".html")).read_text()


def test_the_exploratory_view_shows_only_what_its_reader_may_read_of_a_project(tmp_path):
    """#2012 R1 P1-5: a reader of the exploratory WI who cannot read a project sees its stone
    and state, not its summary or termination reason."""
    rig, wi = explored(tmp_path)
    project = project_of(launch(rig, wi))
    assert end(rig, project, "end")["status"] == "local_committed"
    rig.context = replace(rig.context, readable_wis=frozenset({wi}))
    response = rig.kernel.inspect(Query(wi), "native")
    [row] = response["result"]["current_observation"]["exploratory"]["projects"]
    assert (row["id"], row["stone"], row["status"], row["pending"], row["readable"]) == (
        project, "S2", "terminated", True, False)
    assert row["summary"] is None and "reason" not in row["outcome"] and "termination" not in row["outcome"]
    text = json.dumps(response, ensure_ascii=False)
    assert PROJECT["summary"] not in text and "S2 answered without it" not in text
    html = project_page.render(response, as_of="2026-12-05T00:00:00Z", baseline=None)[0]
    assert PROJECT["summary"] not in html and "S2 answered without it" not in html
    rig.context = replace(rig.context, readable_wis=frozenset({"*"}))
    [row] = rig.kernel.inspect(Query(wi), "native")["result"]["current_observation"]["exploratory"]["projects"]
    assert row["summary"] == PROJECT["summary"] and row["outcome"]["reason"] == "S2 answered without it"


@pytest.mark.parametrize("version", [True, 1.0, "1"])
def test_a_launch_version_is_an_integer(tmp_path, version):
    """#2012 R1 P2-1."""
    rig, wi = explored(tmp_path)
    refused = launch(rig, wi, version=version, request="odd-version")
    assert code(refused) == "invalid_input", refused
    assert projects(rig, wi) == {}


def finish(rig, project):
    """Drive a launched standard project to completion through its real entries."""
    from tests_rewrite.test_review import VERIFIER, approve, assign, produce, verify
    from tests_rewrite.test_workflow import Rig as Flow

    flow = Flow.__new__(Flow)
    flow.contexts = {"owner": replace(rig.context, source=None),
                     "verifier": replace(VERIFIER, allowed_intents=rig.context.allowed_intents)}
    flow.kernel = Kernel(rig.a.parent / "must-not-exist.sqlite", flow.contexts.__getitem__, storage=rig.ledger,
                         clock=lambda: "2026-10-10T00:00:00Z")
    flow.wi, flow.counter = project, 0
    candidate = produce(flow)
    assert verify(flow, candidate, assign(flow, candidate))["status"] == "local_committed"
    assert approve(flow, candidate)["status"] == "local_committed"
    done = flow.send("complete", {"candidate_id": candidate}, request="complete-project")
    assert done["status"] == "local_committed", done


def test_a_project_completed_through_its_entries_is_written_back(tmp_path):
    """#2012 R1 P2-2: a standard project completed through its real entries shows completed and
    waiting on the exploratory WI, and the write-back settles it."""
    rig, wi = explored(tmp_path)
    project = project_of(launch(rig, wi))
    holder = rig.context
    finish(rig, project)
    rig.context = holder
    row = projects(rig, wi)[project]
    assert (row["status"], row["pending"]) == ("completed", True)
    assert row["outcome"] == {"kind": "completed", "at": "2026-10-10T00:00:00Z",
                              "request_id": "complete-project"}
    assert write_back(rig, wi, 1, [project], "write-back")["status"] == "local_committed"
    assert projects(rig, wi)[project]["pending"] is False


def test_external_launch_binds_its_confirmed_command(external, tmp_path):  # noqa: F811
    """On an external entry the platform confirmation covers the launch, origin and definition."""
    from harness_rewrite import external_entry
    from harness_rewrite.native_host import NativeHost
    from tests_rewrite.test_exploratory_control import POLICY
    from tests_rewrite.test_external_entry import bind, confirm, launcher

    policy, proc, inputs, data, python, entry = external
    binding_id, _ = bind(data, inputs)
    launcher(proc, python, entry, binding_id)
    host = NativeHost(policy, proc=proc, pid=101)

    def with_policy(handle):
        return replace(host.authenticate(handle), admission_policy=POLICY)

    kernel = Kernel(tmp_path / "external.sqlite", with_policy)
    draft = {**EXPLORE, "owner": "producer"}
    host.prepare("create_draft", draft, None, 0, (), None)
    wi = kernel.execute(Command("external-create", "create_draft", draft), host.handle)["work_item"]["id"]

    def confirmed(intent, target, command, event):
        request_id = external_entry.request_decision(data, binding_id, "producer", "chatgpt_web",
                                                     intent, target, command)
        request = json.loads((external_entry.directory(data, "requests") / (request_id + ".json")).read_text())
        return confirm(inputs, "entry:" + binding_id, {
            "schema": external_entry.CONFIRMATION, "kind": "decision", "request_id": request_id,
            "binding_id": binding_id, "intent": intent, "work_item_id": target,
            "input_digest": request["input_digest"]}, event)

    host.prepare("start_work", {}, wi, 1, (), confirmed("start_work", wi, {}, "cb-start"), profile="exploratory")
    assert kernel.execute(Command("external-start", "start_work", {}, wi), host.handle)["status"] == \
        "local_committed"
    the_map = {"based_on": 0, "map": MAP}
    host.prepare("write_goal_map", the_map, wi, 1, (), profile="exploratory")
    assert kernel.execute(Command("external-map", "write_goal_map", the_map, wi), host.handle)["status"] == \
        "local_committed"
    project = data_for(wi)
    other = confirmed("launch_project", None, {**project, "what": "Something else"}, "cb-other")
    with pytest.raises(Rejected, match="different content"):
        host.prepare("launch_project", project, None, 1, (), other)
    ref = confirmed("launch_project", None, project, "cb-launch")
    host.prepare("launch_project", project, None, 1, (), ref)
    launched = kernel.execute(Command("external-launch", "launch_project", project), host.handle)
    assert launched["status"] == "local_committed", launched
    assert launched["result"]["original_request_result"]["origin"]["work_item_id"] == wi


def test_the_published_exploratory_page_shows_no_project_details(tmp_path):
    """#2012 R2 P1-2: the exploratory page is one shared file; it lists each project's stone,
    link, state, time and write-back, never its summary or the reason it ended, even when a
    session that reads the project published it."""
    rig, wi = explored(tmp_path)
    views = tmp_path / "views"
    rig.kernel = Kernel(rig.a.parent / "must-not-exist.sqlite", lambda _: rig.context, storage=rig.ledger,
                        clock=lambda: "2026-10-09T00:00:00Z", pages=views)
    project = project_of(launch(rig, wi))
    assert end(rig, project, "end")["status"] == "local_committed"
    rig.context = replace(rig.context, readable_wis=frozenset({wi}))
    located = rig.kernel.inspect(Query(wi), "native")["project_page"]
    html = Path(located["path"]).read_text()
    assert project in html and "S2" in html and "已终止" in html and "待写回" in html
    assert PROJECT["summary"] not in html and "S2 answered without it" not in html


@pytest.mark.parametrize("answer,approves", [
    ("{c}", True), ("  {c}\n", True), ("确认 {c}", True), ("同意{c}", True), ("APPROVE {c}", True),
    ("{C}", True), ("不 {c}", False), ("{c}?", False), ("先别，{c}", False), ("确认 {c} 吧", False),
    ("可以", False), ("确认", False),
])
def test_only_an_explicit_reply_of_the_code_approves(answer, approves):
    """#2012 R3 P1-1: the human's whole latest message is the code, optionally after 确认, 同意
    or approve."""
    from harness_rewrite import human_code

    shown = "launch-0123456789ab"
    assert human_code.approves(answer.format(c=shown, C=shown.upper()), shown) is approves
