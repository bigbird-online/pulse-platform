"""request_compact: offered only with --request-compact, a one-line note, an ack that says nothing else."""

import json
from pathlib import Path
import subprocess
import sys
import unittest

from pulse_compute_cost import mcp_request_purpose as m

NOW = "2026-01-01T00:00:00Z"


def call(arguments, name=m.COMPACT_TOOL):
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": arguments}}


def tools(**options):
    return [t["name"] for t in m.handle({"method": "tools/list", "params": {}}, clock=lambda: NOW, **options)["tools"]]


class RequestCompactTests(unittest.TestCase):
    def test_listed_only_with_the_switch_in_cc_host_mode(self):
        self.assertEqual(tools(host="cc"), [m.TOOL])
        self.assertEqual(tools(host="cc", compact=True), [m.TOOL, m.COMPACT_TOOL])
        self.assertEqual(m.CC_COMPACT_TOOL, "mcp__pulse-request-purpose__request_compact")

    def test_description_says_one_line_and_the_limit(self):
        [tool] = [t for t in m.handle({"method": "tools/list", "params": {}}, clock=lambda: NOW,
                                      host="cc", compact=True)["tools"] if t["name"] == m.COMPACT_TOOL]
        self.assertIn("一行", tool["description"])
        self.assertIn("2000", tool["description"])
        self.assertEqual(tool["inputSchema"]["properties"]["note"]["maxLength"], 2000)
        self.assertFalse(tool["inputSchema"]["additionalProperties"])

    def test_without_the_switch_a_call_is_refused(self):
        result = m.handle(call({"note": "x"}), clock=lambda: NOW, host="cc")
        self.assertTrue(result["isError"])
        self.assertEqual(result["structuredContent"]["reason"], "compact_entry_unavailable")

    def test_accepts_one_line_or_no_note_and_acks_only_accepted(self):
        for arguments in ({}, {"note": ""}, {"note": "保留 PR 号与下一步"}, {"note": "字" * 2000}):
            result = m.handle(call(arguments), clock=lambda: NOW, host="cc", compact=True)
            self.assertFalse(result["isError"], (arguments, result))
            self.assertEqual(result["content"], [{"type": "text", "text": "已受理"}])

    def test_omitted_arguments_read_as_an_empty_object(self):
        omitted = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": m.COMPACT_TOOL}}
        for message in (omitted, call({})):
            result = m.handle(message, clock=lambda: NOW, host="cc", compact=True)
            self.assertFalse(result["isError"], result)
            self.assertEqual(result["content"], [{"type": "text", "text": "已受理"}])
        for arguments in (None, [], "note", 0):
            self.assertTrue(m.handle(call(arguments), clock=lambda: NOW, host="cc", compact=True)["isError"], arguments)

    def test_counts_the_note_in_code_points_outside_the_bmp(self):
        accepted = m.handle(call({"note": "\U0001F600" * 2000}), clock=lambda: NOW, host="cc", compact=True)
        self.assertFalse(accepted["isError"], accepted)
        refused = m.handle(call({"note": "\U0001F600" * 2001}), clock=lambda: NOW, host="cc", compact=True)
        self.assertTrue(refused["isError"])

    def test_refuses_line_breaks_control_characters_overlong_and_other_arguments(self):
        for arguments in ({"note": "第一行\n第二行"}, {"note": "a\rb"}, {"note": "a b"}, {"note": "a\x00b"},
                          {"note": "a\tb"}, {"note": "a\x7fb"}, {"note": "字" * 2001}, {"note": 3},
                          {"note": "x", "wi": "none"}, None):
            result = m.handle(call(arguments), clock=lambda: NOW, host="cc", compact=True)
            self.assertTrue(result["isError"], arguments)
            self.assertNotIn("已受理", json.dumps(result, ensure_ascii=False))

    def test_the_declaration_tool_is_unchanged_with_the_switch(self):
        declared = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": m.TOOL, "arguments": {"wi": "none"}}}
        result = m.handle(declared, clock=lambda: NOW, host="cc", compact=True)
        self.assertEqual(result["structuredContent"], m.cc_transport("none", request=True))

    def test_real_stdio_switch_needs_cc_host(self):
        script = Path(__file__).resolve().parents[1] / "runtime/codex-mcp-request-purpose.py"
        listing = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
        out = subprocess.run([sys.executable, str(script), "--host", "cc", "--request-compact"],
                             input=json.dumps(listing) + "\n" + json.dumps(call({"note": "x"})) + "\n",
                             text=True, capture_output=True, check=True, timeout=15)
        listed, called = (json.loads(line) for line in out.stdout.splitlines())
        self.assertEqual([t["name"] for t in listed["result"]["tools"]], [m.TOOL, m.COMPACT_TOOL])
        self.assertEqual(called["result"]["content"], [{"type": "text", "text": "已受理"}])
        refused = subprocess.run([sys.executable, str(script), "--request-compact"],
                                 input="", text=True, capture_output=True, timeout=15)
        self.assertNotEqual(refused.returncode, 0)


if __name__ == "__main__":
    unittest.main()
