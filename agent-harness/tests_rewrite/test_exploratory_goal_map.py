"""Exploratory WI slice 3: the goal map, its versions and their differences on the project page.

Spec: agent-harness/project-specs/harness-exploratory-wi-design.md, section 12. Each test
name is the anchor a section of that spec cites.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import json

import pytest

from harness_rewrite import Command, Query, SourceInput, goal_map, project_page
from harness_rewrite.guide import GUIDES
from tests_rewrite.test_default_affiliation import state
from tests_rewrite.test_exploratory_wi import code, create, ledger, start
from tests_rewrite.test_production_ledger import git
from tests_rewrite.test_workflow import DEFINITION

MAP = {
    "stones": [
        {"id": "S1", "text": "Read the cost of one week", "purpose": "build_base", "status": "stood",
         "round": 1, "falsifies": False, "refs": ["wi_20261201_001"], "result": "Cost is readable"},
        {"id": "S2", "text": "Split cost by WI", "purpose": "explore_deeper", "status": "active",
         "round": 2, "falsifies": True, "refs": ["Stats/README.md", "wi_20261201_002"]},
        {"id": "S3", "text": "Ask Duke which split he reads", "purpose": "get_out", "status": "candidate",
         "round": 2, "falsifies": False, "refs": []},
    ],
    "edges": [
        {"from": "S1", "to": "S2", "note": "Readable cost opened the split"},
        {"from": "S1", "to": "S3", "note": "A reader exists"},
    ],
    "next_steps": [
        {"stone": "S2", "text": "Split one week by WI and compare with the bill"},
        {"stone": "S3", "text": "Not now: S2 answers first"},
    ],
    "log": [
        {"round": 1, "text": "Chose S1: no cost was readable"},
        {"round": 2, "text": "Chose S2: S1 stood"},
    ],
}


def write(rig, wi, data, request="map", actor="producer", session=None):
    rig.context = replace(rig.context, actor=actor, source=SourceInput(
        "native-map", "native_agent", b"Goal map"), **({"session": session} if session else {}))
    return rig.kernel.execute(Command(request, "write_goal_map", data, wi), "native")


def started(tmp_path):
    rig = ledger(tmp_path)
    wi = create(rig)["work_item"]["id"]
    assert start(rig, wi)["status"] == "local_committed"
    return rig, wi


def page(rig, wi):
    response = rig.kernel.inspect(Query(wi), "native")
    return project_page.render(response, as_of="2026-12-05T00:00:00Z", baseline=None)[0]


def changed(**edits):
    """MAP with `stones.S2.status="sank"`-style edits."""
    value = deepcopy(MAP)
    for path, new in edits.items():
        part, key, field = path.split("__")
        items = value[part]
        item = next(i for i in items if (i.get("id") or i.get("stone") or f"{i.get('from')}{i.get('to')}") == key)
        if new is None:
            item.pop(field)
        else:
            item[field] = new
    return value


def test_two_written_versions_read_back_and_the_page_lists_both(tmp_path):
    rig, wi = started(tmp_path)
    first = write(rig, wi, {"based_on": 0, "map": MAP}, "map-1")
    assert first["status"] == "local_committed", first
    answered = first["result"]["original_request_result"]
    assert (answered["version"], answered["changes"]) == (1, ["首版"])
    second = write(rig, wi, {"based_on": 1, "map": changed(stones__S2__status="stood")}, "map-2")
    answered = second["result"]["original_request_result"]
    assert (answered["version"], answered["changes"]) == (2, ["石头 S2 状态：active → stood"])
    maps = rig.kernel.inspect(Query(wi), "native")["result"]["current_observation"]["exploratory"]["goal_maps"]
    assert [(m["version"], m["author"]) for m in maps] == [(1, "producer"), (2, "producer")]
    assert maps[0]["map"] == MAP and maps[1]["map"]["stones"][1]["status"] == "stood"
    text = page(rig, wi)
    assert 'data-pane="map"' in text and 'id="map"' in text and 'id="work"' not in text
    assert "当前第 2 版" in text
    for version in (1, 2):
        assert f'<details id="map-v{version}">' in text
    v1 = text.split('<details id="map-v1">')[1].split("</details>")[0]
    v2 = text.split('<details id="map-v2">')[1].split("</details>")[0]
    assert "原样" in v1 and "首版" in v1 and "Split cost by WI" in v1
    assert "与第 1 版对照" in v2 and "石头 S2 状态：active → stood" in v2


@pytest.mark.parametrize("edit,line", [
    ({"stones__S2__text": "Split cost by Agent"}, "石头 S2 石头：Split cost by WI → Split cost by Agent"),
    ({"stones__S2__purpose": "survive"}, "石头 S2 目的：explore_deeper → survive"),
    ({"stones__S2__status": "sank"}, "石头 S2 状态：active → sank"),
    ({"stones__S2__round": 3}, "石头 S2 轮次：2 → 3"),
    ({"stones__S2__falsifies": False}, "石头 S2 证伪：是 → 否"),
    ({"stones__S2__refs": ["Stats/README.md", "wi_20261201_003"]},
     "石头 S2 出处：+wi_20261201_003；-wi_20261201_002"),
    ({"stones__S2__result": "Split works"}, "石头 S2 结果：（无） → Split works"),
    ({"stones__S1__result": None}, "石头 S1 结果：Cost is readable → （无）"),
    ({"edges__S1S2__note": "The split needs readable cost"},
     "连线 S1→S2 说明：Readable cost opened the split → The split needs readable cost"),
    ({"next_steps__S2__text": "Split two weeks"},
     "下一步 S2：Split one week by WI and compare with the bill → Split two weeks"),
])
def test_every_stone_and_edge_field_change_is_reported(edit, line):
    assert goal_map.diff(goal_map.validate(MAP), goal_map.validate(changed(**edit))) == [line]


def test_additions_removals_and_log_changes_are_reported():
    after = deepcopy(MAP)
    after["stones"].append({"id": "S4", "text": "t", "purpose": "p", "status": "candidate",
                            "round": 3, "falsifies": False, "refs": []})
    after["stones"] = [s for s in after["stones"] if s["id"] != "S3"]
    after["edges"] = [MAP["edges"][0], {"from": "S2", "to": "S4", "note": "n"}]
    after["next_steps"] = [MAP["next_steps"][0], {"stone": "S4", "text": "Try S4"}]
    after["log"] = [MAP["log"][0], {"round": 3, "text": "Chose S4"}]
    assert goal_map.diff(goal_map.validate(MAP), goal_map.validate(after)) == [
        "石头 S4 新增", "石头 S3 删除", "连线 S2→S4 新增", "连线 S1→S3 删除",
        "下一步 S4 新增", "下一步 S3 删除",
        "日志新增：第 3 轮 · Chose S4", "日志删除：第 2 轮 · Chose S2: S1 stood",
    ]


def test_reordering_only_is_marked_and_an_equal_map_says_so():
    before = goal_map.validate(MAP)
    after = deepcopy(MAP)
    for part in ("stones", "edges", "next_steps", "log"):
        after[part].reverse()
    after["stones"][1]["refs"].reverse()
    assert goal_map.diff(before, goal_map.validate(after)) == [
        "石头 S2 出处仅调序", "石头顺序调整", "连线仅调序", "下一步仅调序", "日志仅调序"]
    reordered = deepcopy(MAP)
    reordered["stones"].reverse()
    assert goal_map.diff(before, goal_map.validate(reordered)) == ["石头仅调序"]
    assert goal_map.diff(before, goal_map.validate(deepcopy(MAP))) == ["与上一版原文相同"]


def test_a_write_on_a_stale_version_is_refused(tmp_path):
    rig, wi = started(tmp_path)
    assert write(rig, wi, {"based_on": 0, "map": MAP}, "map-1")["status"] == "local_committed"
    before = git(rig.remote, "rev-parse", "main")
    for based_on in (0, 2):
        refused = write(rig, wi, {"based_on": based_on, "map": MAP}, f"stale-{based_on}")
        assert code(refused) == "domain_conflict", refused
        assert refused["error"]["reason"].startswith(f"The goal map is at version 1, not {based_on}: "
                                                     "read the latest version")
    assert git(rig.remote, "rev-parse", "main") == before


@pytest.mark.parametrize("edit,reason", [
    ({"stones__S2__status": "done"}, "stone S2: status must be one of candidate, active, stood"),
    ({"stones__S2__round": 0}, "stone S2: round must be a positive integer"),
    ({"stones__S2__falsifies": "yes"}, "stone S2: falsifies must be true or false"),
    ({"stones__S2__text": " "}, "stone S2: text must be nonempty text"),
    ({"stones__S2__purpose": None}, "stone S2: missing field purpose"),
    ({"stones__S2__refs": ["a", "a"]}, "stone S2: refs repeat a source"),
    ({"stones__S3__id": "S2"}, "stone S2: id appears 2 times"),
    ({"edges__S1S2__to": "S9"}, "edge S1→S9: S9 is not a stone of this map"),
    ({"edges__S1S3__to": "S2"}, "edge S1→S2: appears 2 times"),
    ({"edges__S1S2__to": "S1"}, "edge S1→S1: an edge joins two different stones"),
    ({"edges__S1S2__note": None}, "edge S1→S2: missing field note"),
    ({"next_steps__S3__stone": "S7"}, "next step for S7: S7 is not a stone of this map"),
    ({"next_steps__S3__stone": "S2"}, "next step for S2: a stone has one next step"),
])
def test_an_invalid_map_names_the_stone_or_edge(tmp_path, edit, reason):
    rig, wi = started(tmp_path)
    refused = write(rig, wi, {"based_on": 0, "map": changed(**edit)})
    assert code(refused) == "invalid_input", refused
    assert refused["error"]["reason"].startswith(reason), refused["error"]["reason"]
    assert "goal_maps" not in state(rig, wi)[0]["exploratory"]


def test_map_text_renders_as_plain_text(tmp_path):
    rig, wi = started(tmp_path)
    hostile = changed(stones__S2__text='<script>alert("x")</script>',
                      edges__S1S2__note="<img src=x onerror=alert(1)>",
                      next_steps__S2__text="<b>bold</b>")
    hostile["log"][0]["text"] = "</details><a href='javascript:x'>go</a>"
    assert write(rig, wi, {"based_on": 0, "map": hostile})["status"] == "local_committed"
    text = page(rig, wi)
    for raw in ('<script>alert("x")</script>', "<img src=x", "<b>bold</b>", "<a href='javascript:x'>"):
        assert raw not in text
    assert "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;" in text
    assert "&lt;img src=x onerror=alert(1)&gt;" in text and "&lt;b&gt;bold&lt;/b&gt;" in text


def test_only_the_holder_of_started_exploratory_work_writes_its_map(tmp_path):
    rig = ledger(tmp_path)
    draft = create(rig)["work_item"]["id"]
    refused = write(rig, draft, {"based_on": 0, "map": MAP}, "draft")
    assert code(refused) == "domain_conflict" and "started, active exploratory work" in refused[
        "error"]["reason"]
    assert start(rig, draft)["status"] == "local_committed"
    other = write(rig, draft, {"based_on": 0, "map": MAP}, "other", session="private-other-session")
    assert code(other) == "authority_denied", other
    rig.context = replace(rig.context, source=SourceInput("std", "native_agent", b"standard"))
    standard = rig.kernel.execute(Command("std", "create_lightweight", DEFINITION), "native")["work_item"]["id"]
    refused = write(rig, standard, {"based_on": 0, "map": MAP}, "std-map")
    assert code(refused) == "domain_conflict" and refused["error"]["reason"] == "Only exploratory work has a goal map"


def test_goal_map_versions_replay_from_the_journal(tmp_path):
    from harness_rewrite.domain import reduce

    rig, wi = started(tmp_path)
    write(rig, wi, {"based_on": 0, "map": MAP}, "map-1")
    write(rig, wi, {"based_on": 1, "map": changed(stones__S3__status="active")}, "map-2")
    current, history = state(rig, wi)
    events = [e for h in history for e in h["events"]]
    assert [e["kind"] for e in events if e["kind"] == "GoalMapWritten"] == ["GoalMapWritten"] * 2
    assert reduce(None, events)["exploratory"]["goal_maps"] == current["exploratory"]["goal_maps"]


def test_the_goal_map_guide_example_executes(tmp_path):
    rig, wi = started(tmp_path)
    example = json.loads(json.dumps(GUIDES["write_goal_map"]["example"]).replace("<WI>", wi))
    assert example["intent"] == "write_goal_map" and "human_input_ref" not in example
    written = write(rig, wi, example["input"])
    assert written["status"] == "local_committed", written


def test_the_page_names_a_new_goal_map_version_since_the_last_page(tmp_path):
    rig, wi = started(tmp_path)
    write(rig, wi, {"based_on": 0, "map": MAP}, "map-1")
    response = rig.kernel.inspect(Query(wi), "native")
    _, first = project_page.render(response, as_of="2026-12-05T00:00:00Z", baseline=None)
    assert first["goal_map"] == 1
    write(rig, wi, {"based_on": 1, "map": changed(stones__S3__status="active")}, "map-2")
    response = rig.kernel.inspect(Query(wi), "native")
    _, second = project_page.render(response, as_of="2026-12-05T00:00:00Z", baseline=first)
    assert "摸索图：第 1 版 → 第 2 版" in second["changes"]


def test_only_the_holder_session_writes_after_it_delegates_its_scope(tmp_path):
    rig, wi = started(tmp_path)
    holder = rig.context.session
    helper = {**rig.context.principal(), "session": "private-helper-session"}
    rig.context = replace(rig.context, source=SourceInput("grant", "native_agent", b"Delegate"))
    granted = rig.kernel.execute(Command("grant", "grant_scope", {
        "principal": helper, "resources": state(rig, wi)[0]["resources"], "intents": ["checkpoint"]}, wi), "native")
    assert granted["status"] == "local_committed", granted
    delegated = write(rig, wi, {"based_on": 0, "map": MAP}, "delegate", session="private-helper-session")
    assert code(delegated) == "authority_denied", delegated
    held = write(rig, wi, {"based_on": 0, "map": MAP}, "holder", session=holder)
    assert held["status"] == "local_committed", held


@pytest.mark.parametrize("part,index,field,value,reason", [
    ("edges", 0, "to", ["S2"], "edge #1: to must be a stone id"),
    ("edges", 0, "from", {"id": "S1"}, "edge #1: from must be a stone id"),
    ("next_steps", 0, "stone", {"id": "S2"}, "next step #1: stone must be a stone id"),
    ("next_steps", 1, "stone", ["S3"], "next step #2: stone must be a stone id"),
])
def test_a_malformed_reference_is_refused_as_invalid_input(tmp_path, part, index, field, value, reason):
    rig, wi = started(tmp_path)
    data = deepcopy(MAP)
    data[part][index][field] = value
    refused = write(rig, wi, {"based_on": 0, "map": data})
    assert code(refused) == "invalid_input", refused
    assert refused["error"]["reason"].startswith(reason), refused["error"]["reason"]


def test_reordering_beside_additions_is_reported():
    before = deepcopy(MAP)
    before["stones"][1]["refs"] = ["a", "b"]
    after = deepcopy(before)
    after["stones"][1]["refs"] = ["b", "a", "c"]
    after["log"] = [MAP["log"][1], MAP["log"][0], {"round": 3, "text": "Chose S3"}]
    assert goal_map.diff(goal_map.validate(before), goal_map.validate(after)) == [
        "石头 S2 出处：+c", "石头 S2 出处顺序调整", "日志新增：第 3 轮 · Chose S3", "日志顺序调整"]
    repeated = deepcopy(MAP)
    repeated["log"] = [MAP["log"][0], MAP["log"][0], MAP["log"][1]]
    once = deepcopy(MAP)
    once["log"] = [MAP["log"][1], MAP["log"][0]]
    assert goal_map.diff(goal_map.validate(repeated), goal_map.validate(once)) == [
        "日志删除：第 1 轮 · Chose S1: no cost was readable", "日志顺序调整"]
    assert goal_map.diff(goal_map.validate(once), goal_map.validate(repeated)) == [
        "日志新增：第 1 轮 · Chose S1: no cost was readable", "日志顺序调整"]


def test_concurrent_writes_on_one_version_conflict_then_name_the_latest(tmp_path):
    """Two ledger clients write on version 0; the later one first gets the ledger conflict."""
    rig, wi = started(tmp_path)
    other = rig.client(rig.backend(rig.b))
    first_kernel = rig.kernel

    def race(stage):
        if stage == "before_push":
            rig.ledger.fault = lambda _: None
            saved, rig.kernel = rig.context, other
            assert write(rig, wi, {"based_on": 0, "map": MAP}, "competing")["status"] == "local_committed"
            rig.kernel, rig.context = first_kernel, saved

    rig.ledger.fault = race
    raced = write(rig, wi, {"based_on": 0, "map": changed(stones__S3__status="active")}, "original")
    assert code(raced) == "ledger_conflict", raced
    assert raced["error"]["reason"] == "A decision dependency changed; retry the same original request"
    retried = write(rig, wi, {"based_on": 0, "map": changed(stones__S3__status="active")}, "original")
    assert code(retried) == "domain_conflict", retried
    assert retried["error"]["reason"].startswith("The goal map is at version 1, not 0")
    maps = state(rig, wi)[0]["exploratory"]["goal_maps"]
    assert [m["version"] for m in maps] == [1] and maps[0]["map"] == MAP


def test_the_goal_map_guide_states_its_limits_and_conflicts():
    guide = GUIDES["write_goal_map"]
    assert "64 KiB" in guide["required"]["map"]
    reasons = [r["reason"] for r in guide["rejections"]]
    assert "A decision dependency changed; retry the same original request" in reasons
