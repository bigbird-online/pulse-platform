"""WI switch points written by the declaration server and the CC hook."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from pulse_compute_cost import mcp_request_purpose as m
from pulse_compute_cost import wi_evidence

ROOT = "00000000-0000-4000-8000-000000000001"
CHILD = "00000000-0000-4000-8000-000000000002"
TURN = "00000000-0000-4000-8000-000000000003"
AT = "2026-12-02T01:02:03.000000Z"
WI = "wi_20261127_089"
HOOK = Path(__file__).resolve().parents[1] / "runtime" / "cc-wi-evidence-hook.py"


def codex_call(wi=WI, thread=ROOT):
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "declare_session_wi", "arguments": {"wi": wi},
        "_meta": {"callId": "call-1", "sessionId": ROOT, "threadId": thread,
                  "x-codex-turn-metadata": {"session_id": ROOT, "thread_id": thread, "turn_id": TURN}}}}


def load_hook():
    spec = importlib.util.spec_from_file_location("cc_wi_evidence_hook", HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def hook_input(tool="mcp__pulse-request-purpose__declare_session_wi", agent=None, **extra):
    event = {"session_id": "cc-session", "transcript_path": "/x.jsonl", "cwd": "/w",
             "hook_event_name": "PostToolUse", "tool_name": tool,
             "tool_input": {"wi": WI}, "tool_response": [{"type": "text", "text": json.dumps(m.cc_transport(WI, request=True))}],
             "tool_use_id": "toolu_1", "duration_ms": 1500, **extra}
    if agent is not None:
        event["agent_id"] = agent
    return event


def rows(folder):
    return [json.loads(line) for path in sorted(Path(folder).glob("*.jsonl"))
            for line in path.read_text().splitlines()]


def evidence_row(call="toolu_1", ended=AT):
    return wi_evidence.record(runtime="cc", session_id="cc-session", agent_id="", call_id=call, tool="declare",
                              wi=WI, started_at=ended, ended_at=ended, ok=True)


class AppendTests(unittest.TestCase):
    def test_a_short_write_leaves_no_partial_line_for_the_next_append(self):
        with tempfile.TemporaryDirectory() as folder:
            # A file size limit makes the write come up short (110 bytes of a longer line).
            program = (
                "import json, resource, sys; resource.setrlimit(resource.RLIMIT_FSIZE, (110, resource.RLIM_INFINITY)); "
                "from pulse_compute_cost import wi_evidence; "
                "print(wi_evidence.append(json.loads(sys.argv[1]), sys.argv[2]))"
            )
            limited = subprocess.run([sys.executable, "-c", program, json.dumps(evidence_row("short")), folder],
                                     capture_output=True, text=True, timeout=30)
            self.assertEqual(limited.stdout.strip(), "False", limited.stderr)
            self.assertTrue(wi_evidence.append(evidence_row("next"), folder))
            self.assertEqual([r["call_id"] for r in rows(folder)], ["next"])

    def test_an_unterminated_tail_from_a_killed_writer_is_cut_before_appending(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertTrue(wi_evidence.append(evidence_row("first"), folder))
            path = Path(folder) / "2026-12.jsonl"
            with path.open("ab") as handle:
                handle.write(b'{"schema":"pulse_wi_evidence/v1","runti')
            self.assertTrue(wi_evidence.append(evidence_row("second"), folder))
            self.assertEqual([r["call_id"] for r in rows(folder)], ["first", "second"])
            path.write_bytes(b'{"half')
            self.assertTrue(wi_evidence.append(evidence_row("third"), folder))
            self.assertEqual([r["call_id"] for r in rows(folder)], ["third"])


class CodexDeclarationTests(unittest.TestCase):
    def test_accepted_declaration_writes_a_main_thread_record(self):
        written = []
        result = m.handle(codex_call(), clock=lambda: AT, evidence=written.append)
        self.assertFalse(result["isError"])
        self.assertEqual(written, [{
            "schema": "pulse_wi_evidence/v1", "runtime": "codex", "session_id": ROOT, "agent_id": "",
            "call_id": "call-1", "tool": "declare", "wi": WI, "started_at": AT, "ended_at": AT, "ok": True}])

    def test_spawned_thread_is_a_sub_agent_of_the_root_session(self):
        written = []
        m.handle(codex_call(thread=CHILD), clock=lambda: AT, evidence=written.append)
        self.assertEqual((written[0]["session_id"], written[0]["agent_id"]), (ROOT, CHILD))

    def test_refused_or_cc_calls_write_nothing(self):
        written = []
        m.handle(codex_call(wi="later"), clock=lambda: AT, evidence=written.append)
        cc = codex_call()
        del cc["params"]["_meta"]
        m.handle(cc, clock=lambda: AT, host="cc", evidence=written.append)
        self.assertEqual(written, [])

    def test_a_failed_write_leaves_the_ack_unchanged(self):
        def broken(_row):
            raise OSError("read-only")
        plain = m.handle(codex_call(), clock=lambda: AT)
        self.assertEqual(m.handle(codex_call(), clock=lambda: AT, evidence=broken), plain)

    def test_the_server_appends_to_the_monthly_file(self):
        with tempfile.TemporaryDirectory() as folder:
            out = io.StringIO()
            with patch.object(wi_evidence, "default_root", return_value=Path(folder)), \
                    patch("pulse_compute_cost.native_request_purpose.utc_now", return_value=AT):
                m.serve(io.BytesIO((json.dumps(codex_call()) + "\n").encode()), out)
            self.assertFalse(json.loads(out.getvalue())["result"]["isError"])
            self.assertEqual([r["wi"] for r in rows(folder)], [WI])
            self.assertTrue((Path(folder) / "2026-12.jsonl").is_file())


class CcHookTests(unittest.TestCase):
    hook = load_hook()

    def run_hook(self, event, root):
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            status = self.hook.main(io.StringIO(json.dumps(event)), root)
        self.assertEqual((status, stdout.getvalue()), (0, ""))

    def test_main_thread_declaration_starts_when_the_call_started(self):
        with tempfile.TemporaryDirectory() as folder:
            self.run_hook(hook_input(), folder)
            [row] = rows(folder)
        self.assertEqual({k: row[k] for k in ("runtime", "session_id", "agent_id", "call_id", "tool", "wi", "ok")},
                         {"runtime": "cc", "session_id": "cc-session", "agent_id": "", "call_id": "toolu_1",
                          "tool": "declare", "wi": WI, "ok": True})
        started, ended = (datetime.fromisoformat(row[k].replace("Z", "+00:00")) for k in ("started_at", "ended_at"))
        self.assertEqual((ended - started).total_seconds(), 1.5)

    def test_start_known_says_whether_cc_gave_the_duration_even_when_it_is_zero(self):
        """回归（PR #2006 审核第 2 轮 P1）：0 毫秒调用与缺 duration_ms 的调用起止都相等，只有 start_known 分得开：
        给了耗时（含 0）为真，缺或不是非负整数为假。"""
        cases = [(1500, True), (0, True), (None, False), (-1, False), (1.5, False), (True, False)]
        with tempfile.TemporaryDirectory() as folder:
            for duration, _ in cases:
                event = hook_input()
                event.pop("duration_ms")
                self.run_hook({**event, **({"duration_ms": duration} if duration is not None else {})}, folder)
            found = rows(folder)
        self.assertEqual([r["start_known"] for r in found], [known for _, known in cases])
        self.assertEqual([r["started_at"] == r["ended_at"] for r in found], [False, True, True, True, True, True])

    def test_sub_agent_calls_carry_their_agent_id(self):
        with tempfile.TemporaryDirectory() as folder:
            self.run_hook(hook_input(agent="a1b2c3"), folder)
            self.run_hook(hook_input("mcp__pulse__pulse_work_item", agent="a1b2c3",
                                     tool_input={"action": "execute", "work_item_id": WI}), folder)
            found = rows(folder)
        self.assertEqual([(r["agent_id"], r["tool"], r["wi"]) for r in found],
                         [("a1b2c3", "declare", WI), ("a1b2c3", "work_item", WI)])

    def test_other_tools_and_error_results(self):
        with tempfile.TemporaryDirectory() as folder:
            self.run_hook(hook_input("Bash"), folder)
            self.run_hook(hook_input(tool_response={"isError": True}), folder)
            self.assertEqual([r["ok"] for r in rows(folder)], [False])

    def test_ok_follows_the_declaration_ack(self):
        refused = json.dumps({"status": "refused", "reason": "explicit_wi_required"})
        cases = [
            (hook_input(), True),
            # The server refused the call; CC hands an MCP error to PostToolUseFailure.
            (hook_input(hook_event_name="PostToolUseFailure", error="explicit_wi_required", tool_response=None), False),
            (hook_input(tool_response=[{"type": "text", "text": refused}]), False),
            (hook_input(tool_response={"content": [{"type": "text", "text": refused}], "isError": True}), False),
            # An ack for another WI is not this declaration's.
            (hook_input(tool_input={"wi": "none"}), False),
        ]
        with tempfile.TemporaryDirectory() as folder:
            for event, _ in cases:
                self.run_hook(event, folder)
            self.assertEqual([r["ok"] for r in rows(folder)], [ok for _, ok in cases])

    def test_ok_reads_only_the_bridge_outcome_line(self):
        # Results from the real bridge are covered by Relay/tests/cc-work-item-core.test.ts.
        def call(*blocks, event="PostToolUse"):
            return hook_input("mcp__pulse__pulse_work_item", hook_event_name=event,
                              tool_input={"action": "resume", "work_item_id": WI},
                              tool_response=[{"type": "text", "text": b} for b in blocks])
        cases = [
            (call("status: unknown", 'pulse_call: {"call_status":"ok","kernel_status":"read_only"}'), True),
            (call("status: local_committed", 'pulse_call: {"call_status":"failed","kernel_status":"unknown"}'), False),
            # No outcome line: not ok, whatever the brief says.
            (call("status: local_committed request_id: r1"), False),
            (call("path: result page 0/0", "pulse_call: not json"), False),
            (call('pulse_call: {"call_status":"ok"}', event="PostToolUseFailure"), False),
        ]
        with tempfile.TemporaryDirectory() as folder:
            for event, _ in cases:
                self.run_hook(event, folder)
            self.assertEqual([r["ok"] for r in rows(folder)], [ok for _, ok in cases])

    def test_the_record_carries_the_action_the_sent_request_id_and_the_resolved_wi(self):
        """request_id 与 WI 取自桥的 pulse_call 行（发给内核的请求号、内核解析出的 WI，缺则取参数）；
        声明记 action declare、request_id null；缺 pulse_call 行时 request_id 为 null、WI 取参数。"""
        child = "wi_20261204_001"
        def call(arguments, line):
            return hook_input("mcp__pulse__pulse_work_item", tool_input=arguments,
                              tool_response=[{"type": "text", "text": "status: x"}, {"type": "text", "text": line}])
        cases = [
            (call({"action": "execute", "intent": "create_child"},
                  'pulse_call: {"call_status":"ok","request_id":"req.child","work_item_id":"%s"}' % child),
             ("execute", "req.child", child)),
            (call({"action": "inspect", "work_item_id": WI}, 'pulse_call: {"call_status":"ok","work_item_id":"%s"}' % WI),
             ("inspect", None, WI)),
            (call({"action": "execute", "work_item_id": WI}, "no outcome line"), ("execute", None, WI)),
            (call({"work_item_id": WI}, 'pulse_call: {"call_status":"ok"}'), ("unknown", None, WI)),
            (hook_input(), ("declare", None, WI)),
        ]
        with tempfile.TemporaryDirectory() as folder:
            for event, _ in cases:
                self.run_hook(event, folder)
            self.assertEqual([(r["action"], r["request_id"], r["wi"]) for r in rows(folder)], [e for _, e in cases])

    def test_an_unwritable_root_or_bad_input_still_exits_zero(self):
        with tempfile.TemporaryDirectory() as folder:
            blocker = Path(folder) / "file"
            blocker.write_text("")
            self.run_hook(hook_input(), blocker / "wi-evidence")
            stdout = io.StringIO()
            with patch("sys.stdout", stdout):
                self.assertEqual(self.hook.main(io.StringIO("not json"), folder), 0)
            self.assertEqual(rows(folder), [])

    def test_concurrent_appends_keep_whole_lines(self):
        now = datetime(2026, 12, 2, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as folder:
            def write(n):
                row = self.hook.evidence(hook_input(tool_use_id=f"toolu_{n}", tool_input={"wi": WI + "x" * 4000}), now)
                return wi_evidence.append(row, folder)
            with ThreadPoolExecutor(16) as pool:
                self.assertTrue(all(pool.map(write, range(200))))
            self.assertEqual(sorted(r["call_id"] for r in rows(folder)), sorted(f"toolu_{n}" for n in range(200)))



class CurrentPointerTests(unittest.TestCase):
    """The session's current WI: moved by accepted main-thread declarations only, as a whole file."""
    hook = load_hook()
    SESSION = "4f0c2a8e-1b2c-4d3e-8f90-123456789abc"

    def declare(self, folder, wi=WI, call="toolu_1", **extra):
        event = hook_input(session_id=self.SESSION, tool_use_id=call, tool_input={"wi": wi},
                           tool_response=[{"type": "text", "text": json.dumps(m.cc_transport(wi, request=True))}])
        event.update(extra)
        self.hook.main(io.StringIO(json.dumps(event)), folder)

    def current(self, folder, session=SESSION):
        path = wi_evidence.current_path(folder, "cc", session)
        return json.loads(path.read_text()) if path and path.is_file() else None

    def test_each_accepted_main_declaration_replaces_the_pointer(self):
        with tempfile.TemporaryDirectory() as folder:
            self.declare(folder)
            first = self.current(folder)
            self.assertEqual({k: first[k] for k in ("schema", "runtime", "session_id", "wi", "call_id")},
                             {"schema": "pulse_wi_current/v1", "runtime": "cc", "session_id": self.SESSION,
                              "wi": WI, "call_id": "toolu_1"})
            self.declare(folder, wi="none", call="toolu_2")
            self.assertEqual((self.current(folder)["wi"], self.current(folder)["call_id"]), ("none", "toolu_2"))
            # Only the pointer and its session lock are left: no temporary file.
            self.assertEqual(sorted(p.name for p in (Path(folder) / "current" / "cc").iterdir()),
                             [f".{self.SESSION}.lock", f"{self.SESSION}.json"])

    def test_sub_agent_failed_and_work_item_calls_leave_it(self):
        with tempfile.TemporaryDirectory() as folder:
            self.declare(folder)
            self.declare(folder, wi="wi_20261127_090", call="toolu_2", agent_id="a1b2c3")
            self.declare(folder, wi="wi_20261127_091", call="toolu_3", hook_event_name="PostToolUseFailure")
            self.hook.main(io.StringIO(json.dumps(hook_input(
                "mcp__pulse__pulse_work_item", session_id=self.SESSION, tool_use_id="toolu_4",
                tool_input={"action": "execute", "work_item_id": "wi_20261127_092"},
                tool_response=[{"type": "text", "text": 'pulse_call: {"call_status":"ok"}'}]))), folder)
            self.assertEqual(self.current(folder)["call_id"], "toolu_1")
            self.assertEqual(len(rows(folder)), 4)     # every call is still recorded

    def test_a_session_id_that_is_no_uuid_names_no_file(self):
        with tempfile.TemporaryDirectory() as folder:
            for session in ("cc-session", "../" + self.SESSION, self.SESSION + "/x", ""):
                self.assertIsNone(wi_evidence.current_path(folder, "cc", session))
            self.hook.main(io.StringIO(json.dumps(hook_input(session_id="../escape"))), folder)
            self.assertEqual(len(rows(folder)), 1)
            self.assertFalse((Path(folder) / "current").exists())

    def test_a_failed_replacement_leaves_no_pointer_rather_than_the_old_one(self):
        """WI then none, the second rename fails: the record lands, the old WI is not left as current."""
        with tempfile.TemporaryDirectory() as folder:
            self.declare(folder)
            with patch("pulse_compute_cost.wi_evidence.os.replace", side_effect=OSError("injected")), \
                    self.assertLogs("pulse_compute_cost.wi_evidence", "WARNING") as logged:
                self.declare(folder, wi="none", call="toolu_2")
            self.assertEqual([r["call_id"] for r in rows(folder)], ["toolu_1", "toolu_2"])
            self.assertIsNone(self.current(folder))
            self.assertIn("wi_current_write_failed", logged.output[0])
            # No temporary file left.
            self.assertEqual([p.name for p in (Path(folder) / "current" / "cc").iterdir()], [f".{self.SESSION}.lock"])
            # The next declaration writes it again.
            self.declare(folder, wi="none", call="toolu_3")
            self.assertEqual(self.current(folder)["call_id"], "toolu_3")

    def test_a_failed_record_leaves_no_pointer_either(self):
        with tempfile.TemporaryDirectory() as folder:
            self.declare(folder)
            with patch("pulse_compute_cost.wi_evidence.os.write", side_effect=OSError("injected")):
                self.declare(folder, wi="none", call="toolu_2")
            self.assertEqual([r["call_id"] for r in rows(folder)], ["toolu_1"])
            self.assertIsNone(self.current(folder))

    def test_a_first_pointer_that_fails_is_written_by_the_next_declaration(self):
        with tempfile.TemporaryDirectory() as folder:
            with patch("pulse_compute_cost.wi_evidence.os.replace", side_effect=OSError("injected")):
                self.declare(folder)
            self.assertIsNone(self.current(folder))     # Relay reminds, the guard blocks: declare again
            self.declare(folder, call="toolu_2")
            self.assertEqual((self.current(folder)["wi"], self.current(folder)["call_id"]), (WI, "toolu_2"))

    def test_a_pointer_that_cannot_move_keeps_the_record(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "current").write_text("")        # a file where the directory goes
            row = wi_evidence.record(runtime="cc", session_id=self.SESSION, agent_id="", call_id="toolu_1",
                                     tool="declare", wi=WI, started_at=AT, ended_at=AT, ok=True)
            with self.assertLogs("pulse_compute_cost.wi_evidence", "WARNING"):
                self.assertTrue(wi_evidence.append(row, folder))
            self.assertEqual([r["call_id"] for r in rows(folder)], ["toolu_1"])

    def row(self, wi, call, at):
        return wi_evidence.record(runtime="cc", session_id=self.SESSION, agent_id="", call_id=call,
                                  tool="declare", wi=wi, started_at=at, ended_at=at, ok=True)

    def test_a_read_only_pointer_directory_keeps_the_record_and_logs_the_stale_pointer(self):
        with tempfile.TemporaryDirectory() as folder:
            self.declare(folder)
            directory = Path(folder) / "current" / "cc"
            directory.chmod(0o500)
            try:
                with self.assertLogs("pulse_compute_cost.wi_evidence", "WARNING") as logged:
                    self.declare(folder, wi="none", call="toolu_2")
            finally:
                directory.chmod(0o700)
            self.assertEqual([r["call_id"] for r in rows(folder)], ["toolu_1", "toolu_2"])
            # Neither written nor removed, and both failures are on the log, not swallowed.
            self.assertEqual(self.current(folder)["call_id"], "toolu_1")
            self.assertTrue(any("wi_current_write_failed" in line for line in logged.output))
            self.assertTrue(any("wi_current_drop_failed" in line for line in logged.output))

    def test_a_session_lock_that_fails_touches_nothing_and_keeps_the_record(self):
        with tempfile.TemporaryDirectory() as folder:
            self.declare(folder)
            # The month file's lock succeeds; the session lock after it fails.
            with patch("pulse_compute_cost.wi_evidence.fcntl.flock", side_effect=[None, OSError("injected")]) as flock, \
                    self.assertLogs("pulse_compute_cost.wi_evidence", "WARNING") as logged:
                self.declare(folder, wi="none", call="toolu_2")
            self.assertEqual(flock.call_count, 2)
            self.assertEqual([r["call_id"] for r in rows(folder)], ["toolu_1", "toolu_2"])
            self.assertEqual(self.current(folder)["call_id"], "toolu_1")      # stale, never removed outside the lock
            self.assertIn("wi_current_lock_failed", logged.output[0])

    def test_a_late_older_writer_cannot_rebuild_a_pointer_a_newer_one_removed(self):
        """a: the older WI record lands, its pointer update waits; the newer none lands but its rename fails."""
        with tempfile.TemporaryDirectory() as folder:
            older = self.row(WI, "toolu_1", "2026-12-31T23:59:59.000000Z")
            newer = self.row("none", "toolu_2", "2027-01-01T00:00:01.000000Z")
            self.assertTrue(wi_evidence._append_line(Path(folder), older))     # pointer update still pending
            with patch("pulse_compute_cost.wi_evidence.os.replace", side_effect=OSError("injected")), \
                    self.assertLogs("pulse_compute_cost.wi_evidence", "WARNING"):
                self.assertTrue(wi_evidence.append(newer, folder))
            self.assertIsNone(self.current(folder))
            wi_evidence._move_current(wi_evidence.current_path(folder, "cc", self.SESSION), older, True)
            self.assertIsNone(self.current(folder))                            # the older writer gave up
            self.assertTrue(wi_evidence.append(self.row(WI, "toolu_3", "2027-01-01T00:00:02.000000Z"), folder))
            self.assertEqual(self.current(folder)["call_id"], "toolu_3")

    def test_an_older_writer_whose_session_lock_fails_leaves_the_newer_pointer(self):
        """b: the newer pointer is in place; the older writer cannot lock and must not remove it."""
        with tempfile.TemporaryDirectory() as folder:
            self.assertTrue(wi_evidence.append(self.row("none", "toolu_2", "2027-01-01T00:00:01.000000Z"), folder))
            with patch("pulse_compute_cost.wi_evidence.fcntl.flock", side_effect=[None, OSError("injected")]), \
                    self.assertLogs("pulse_compute_cost.wi_evidence", "WARNING"):
                self.assertTrue(wi_evidence.append(self.row(WI, "toolu_1", "2026-12-31T23:59:59.000000Z"), folder))
            self.assertEqual((self.current(folder)["wi"], self.current(folder)["call_id"]), ("none", "toolu_2"))

    def test_an_older_declaration_from_another_month_never_overwrites_a_newer_pointer(self):
        with tempfile.TemporaryDirectory() as folder:
            newer = self.row("none", "toolu_2", "2027-01-01T00:00:01.000000Z")
            older = self.row(WI, "toolu_1", "2026-12-31T23:59:59.000000Z")
            self.assertTrue(wi_evidence.append(newer, folder))
            self.assertTrue(wi_evidence.append(older, folder))       # recorded late, in the earlier month's file
            self.assertEqual(sorted(p.name for p in Path(folder).glob("*.jsonl")), ["2026-12.jsonl", "2027-01.jsonl"])
            self.assertEqual((self.current(folder)["wi"], self.current(folder)["call_id"]), ("none", "toolu_2"))
            # An older declaration whose record failed does not remove it either.
            with patch("pulse_compute_cost.wi_evidence.os.write", side_effect=OSError("injected")):
                self.assertFalse(wi_evidence.append(self.row(WI, "toolu_0", "2026-12-31T23:00:00.000000Z"), folder))
            self.assertEqual(self.current(folder)["call_id"], "toolu_2")
            # A later one moves it.
            self.assertTrue(wi_evidence.append(self.row(WI, "toolu_3", "2027-01-01T00:00:02.000000Z"), folder))
            self.assertEqual(self.current(folder)["call_id"], "toolu_3")


if __name__ == "__main__":
    unittest.main()
