"""子会话的父会话记录（pulse_session_parent/v1）：notify 入口、抽取、上送。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from pulse_compute_cost import session_parent, wi_evidence  # noqa: E402
from pulse_compute_cost.receipts import reference  # noqa: E402
from pulse_meter import ship, store, tail  # noqa: E402

CC = "919d0f59-f182-4db1-9e24-8ffa205834ae"
PARENT_CODEX = "01a240b0-a598-7b72-9fc8-af995fdaed43"
CHILD = "01a240b0-e49a-7900-980f-4ad0487dfef1"
SCRIPT = ROOT / "runtime/codex-notify.py"


def payload(thread=CHILD, kind="agent-turn-complete"):
    return json.dumps({"type": kind, "thread-id": thread, "turn-id": "01a240b0-887e-7d92-bc5a-72fe35fac9f3",
                       "cwd": "/tmp", "client": "codex_exec", "input-messages": ["x"],
                       "last-assistant-message": "OK"})


class ParentsFromEnvTest(unittest.TestCase):
    def test_runtime_variables_name_the_parent(self):
        self.assertEqual(session_parent.parents_from_env({"CLAUDE_CODE_SESSION_ID": CC}, CHILD),
                         [{"runtime": "cc", "session_id": CC}])
        self.assertEqual(session_parent.parents_from_env({"CODEX_THREAD_ID": PARENT_CODEX}, CHILD),
                         [{"runtime": "codex", "session_id": PARENT_CODEX}])
        both = session_parent.parents_from_env({"CLAUDE_CODE_SESSION_ID": CC, "CODEX_THREAD_ID": PARENT_CODEX}, CHILD)
        self.assertEqual([p["runtime"] for p in both], ["cc", "codex"])

    def test_no_parent_from_missing_malformed_or_own_ids(self):
        for env in ({}, {"CLAUDE_CODE_SESSION_ID": "not-a-session"}, {"CODEX_THREAD_ID": CHILD},
                    {"CLAUDE_CODE_SESSION_ID": ""}):
            self.assertEqual(session_parent.parents_from_env(env, CHILD), [], env)
        self.assertIsNone(session_parent.record(session_id=CHILD, parents=[], observed_at="2026-12-04T11:00:00Z"))
        self.assertIsNone(session_parent.record(session_id="x", parents=[{"runtime": "cc", "session_id": CC}],
                                                observed_at="2026-12-04T11:00:00Z"))


class NotifyEntryTest(unittest.TestCase):
    """runtime/codex-notify.py 作为独立进程运行，像 Codex 调用 notify 那样把 JSON 追加在参数末尾。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / "wi-evidence"

    def run_entry(self, *args, env=None):
        code = ("import runpy, sys\n"
                "from pathlib import Path\n"
                f"sys.path.insert(0, {str(ROOT)!r})\n"
                "from pulse_compute_cost import wi_evidence\n"
                f"wi_evidence.default_root = lambda: Path({str(self.root)!r})\n"
                f"sys.argv = [{str(SCRIPT)!r}, *sys.argv[1:]]\n"
                f"runpy.run_path({str(SCRIPT)!r}, run_name='__main__')\n")
        clean = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID")}
        return subprocess.run([sys.executable, "-I", "-B", "-c", code, *args], env={**clean, **(env or {})},
                              capture_output=True, text=True, timeout=30)

    def lines(self):
        files = sorted(self.root.glob("*.jsonl"))
        return [json.loads(line) for f in files for line in f.read_text().splitlines()]

    def test_a_child_of_a_cc_session_is_recorded_once_per_turn(self):
        result = self.run_entry(payload(), env={"CLAUDE_CODE_SESSION_ID": CC})
        self.assertEqual(result.returncode, 0, result.stderr)
        [row] = self.lines()
        self.assertEqual({k: row[k] for k in ("schema", "runtime", "session_id", "parents")},
                         {"schema": session_parent.SCHEMA, "runtime": "codex", "session_id": CHILD,
                          "parents": [{"runtime": "cc", "session_id": CC}]})
        self.assertIsNotNone(store.utc_text(row["observed_at"]))

    def test_a_session_without_parent_variables_or_another_event_writes_nothing(self):
        self.assertEqual(self.run_entry(payload()).returncode, 0)
        self.assertEqual(self.run_entry(payload(kind="approval-requested"),
                                        env={"CLAUDE_CODE_SESSION_ID": CC}).returncode, 0)
        self.assertEqual(self.run_entry("not json", env={"CLAUDE_CODE_SESSION_ID": CC}).returncode, 0)
        self.assertEqual(self.run_entry().returncode, 0)
        self.assertEqual(self.lines(), [])

    def test_the_previous_notify_program_still_runs_with_the_same_payload(self):
        """--then 之后是原有的 notify 程序：记录之后照常运行，收到同一个 JSON；记录写不进去也照样运行。"""
        out = self.base / "chained.json"
        program = self.base / "previous.py"
        program.write_text("import json, sys\n"
                           f"open({str(out)!r}, 'w').write(json.dumps(sys.argv[1:]))\n")
        body = payload()
        result = self.run_entry("--then", sys.executable, str(program), "turn-ended", body,
                                env={"CLAUDE_CODE_SESSION_ID": CC})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(out.read_text()), ["turn-ended", body])
        self.assertEqual(len(self.lines()), 1)
        out.unlink()
        month = next(self.root.glob("*.jsonl"))
        month.chmod(0o400)
        self.addCleanup(month.chmod, 0o600)
        result = self.run_entry("--then", sys.executable, str(program), "turn-ended", body,
                                env={"CLAUDE_CODE_SESSION_ID": CC})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(out.read_text()), ["turn-ended", body])
        self.assertEqual(len(self.lines()), 1)


class ParentTailTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.root = base / "wi-evidence"
        self.db, self.central_db = base / "n" / "node.sqlite", base / "c" / "central.sqlite"
        self.registry = {"sources": [{"kind": "wi_evidence", "node": "n1", "path": str(self.root)}]}

    def append(self, parents, child=CHILD, at="2026-12-04T11:00:23.504422Z"):
        row = session_parent.record(session_id=child, parents=parents, observed_at=at)
        self.assertTrue(session_parent.append(row, root=self.root))

    def parents(self, path):
        conn = sqlite3.connect(path)
        try:
            return conn.execute("SELECT node, runtime, session_ref, parent_ref, parent_runtime FROM session_parents"
                                " ORDER BY parent_runtime").fetchall()
        finally:
            conn.close()

    def test_records_become_one_row_per_parent_and_turns_are_idempotent(self):
        """每轮重写同一条：一行；两个父会话：两行；坏记录不进库、计入诊断；与 WI 切换点记录同一文件照常读。"""
        self.append([{"runtime": "cc", "session_id": CC}])
        self.append([{"runtime": "cc", "session_id": CC}], at="2026-12-04T11:05:00Z")
        other = "01a240b6-523c-70d1-b29f-9acfeff1ec38"
        self.append([{"runtime": "cc", "session_id": CC}, {"runtime": "codex", "session_id": PARENT_CODEX}],
                    child=other)
        self.assertTrue(wi_evidence.append(wi_evidence.record(
            runtime="cc", session_id=CC, agent_id="", call_id="toolu_1", tool="declare", wi="wi_20261127_089",
            started_at="2026-12-04T10:00:00Z", ended_at="2026-12-04T10:00:00Z", ok=True), root=self.root))
        bad = [{"schema": session_parent.SCHEMA, "runtime": "codex", "session_id": CHILD, "parents": [],
                "observed_at": "2026-12-04T11:00:00Z"},
               {"schema": session_parent.SCHEMA, "runtime": "codex", "session_id": CHILD,
                "parents": [{"runtime": "pi", "session_id": CC}], "observed_at": "2026-12-04T11:00:00Z"},
               {"schema": session_parent.SCHEMA, "runtime": "codex", "session_id": CHILD,
                "parents": [{"runtime": "codex", "session_id": CHILD}], "observed_at": "2026-12-04T11:00:00Z"},
               {"schema": session_parent.SCHEMA, "runtime": "codex", "session_id": CHILD,
                "parents": [{"runtime": "cc", "session_id": CC}], "observed_at": "later"}]
        with (self.root / "2026-12.jsonl").open("a") as handle:
            handle.writelines(json.dumps(row) + "\n" for row in bad)
        out = tail.run(self.db, self.registry, since=None)
        self.assertEqual(out["diagnostics"], {"session_parent_field_invalid": 4})
        child, sibling = reference("native_session", ["codex", CHILD]), reference("native_session", ["codex", other])
        cc, codex = reference("native_session", ["cc", CC]), reference("native_session", ["codex", PARENT_CODEX])
        self.assertEqual(sorted(self.parents(self.db)), sorted([
            ("n1", "codex", child, cc, "cc"), ("n1", "codex", sibling, cc, "cc"),
            ("n1", "codex", sibling, codex, "codex")]))
        conn = sqlite3.connect(self.db)
        self.assertEqual(conn.execute("SELECT count(*) FROM wi_evidence").fetchone()[0], 1)
        conn.close()
        self.assertEqual(tail.run(self.db, self.registry, since=None)["rows_changed"], 0)

    def test_an_upgraded_reader_rereads_records_the_old_one_skipped(self):
        """旧版抽取器把父会话记录记 schema_unknown 跳过、游标已过；升版后整文件重读补上。"""
        self.append([{"runtime": "cc", "session_id": CC}])
        from pulse_meter import extract_wi_evidence
        with patch.object(extract_wi_evidence.Extractor, "PARSER_VERSION", 2), \
                patch.object(extract_wi_evidence.Extractor, "_parents",
                             lambda self, row: self.ctx.note("wi_evidence_schema_unknown") or []):
            self.assertEqual(tail.run(self.db, self.registry, since=None)["diagnostics"],
                             {"wi_evidence_schema_unknown": 1})
        self.assertEqual(self.parents(self.db), [])
        tail.run(self.db, self.registry, since=None)
        self.assertEqual(len(self.parents(self.db)), 1)

    def test_rows_ship_to_the_central_database_and_retract_with_their_file(self):
        self.append([{"runtime": "cc", "session_id": CC}])
        tail.run(self.db, self.registry, since=None)
        ship.apply_local(self.db, self.central_db)
        self.assertEqual(self.parents(self.central_db), self.parents(self.db))
        (self.root / "2026-12.jsonl").write_text("")
        tail.run(self.db, self.registry, since=None)
        self.assertEqual(self.parents(self.db), [])
        ship.apply_local(self.db, self.central_db)
        self.assertEqual(self.parents(self.central_db), [])
        self.assertIn("session_parents", store.RETRACTABLE)


if __name__ == "__main__":
    unittest.main()
