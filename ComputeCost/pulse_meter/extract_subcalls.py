"""从成对的原生工具调用和结果抽取 codex exec 的父子关系。"""
from pulse_compute_cost.receipts import reference
from pulse_compute_cost.runtime_subcalls import CodexToolLaunches, UUID, _codex_child_session, _command_spec

from .store import utc_text


class Subcalls:
    def __init__(self, ctx, pending):
        self.ctx = ctx
        self.pending = pending
        self.codex_tools = CodexToolLaunches(pending) if ctx.runtime == "codex" else None

    def _remember(self, call, session, stamp, commands, kind, owner=None):
        started = utc_text(stamp)
        if isinstance(call, str) and isinstance(session, str) and UUID.fullmatch(session) and started and commands:
            self.pending[call] = {
                "session": session, "started": started, "commands": commands, "kind": kind, "owner": owner,
            }

    def _result(self, call, session, stamp, output, kind, owner=None):
        pending = self.pending.get(call) if isinstance(call, str) else None
        ended = utc_text(stamp)
        if (not pending or pending["session"] != session or ended is None or ended < pending["started"]
                or kind != pending["kind"] or owner != pending["owner"]):
            return []
        del self.pending[call]
        runtime = self.ctx.runtime
        children = {_codex_child_session(output, spec, kind, index)
                    for index, spec in pending["commands"]}
        return [("session_tool_parents", {
            "node": self.ctx.node, "runtime": "codex",
            "session_ref": reference("native_session", ["codex", child]),
            "parent_ref": reference("native_session", [runtime, session]),
            "parent_runtime": runtime, "started_at": pending["started"],
        }) for child in sorted(children - {None}) if runtime != "codex" or child != session]

    def cc(self, row, message, session):
        out = []
        blocks = message.get("content")
        for block in blocks if isinstance(blocks, list) else []:
            if not isinstance(block, dict):
                continue
            if row["type"] == "assistant" and block.get("type") == "tool_use" and block.get("name") == "Bash":
                args = block.get("input")
                if isinstance(args, dict) and args.get("run_in_background") in (None, False):
                    spec = _command_spec(args.get("command"))
                    if spec and spec[0] == "codex" and isinstance(row.get("uuid"), str):
                        self._remember(block.get("id"), session, row.get("timestamp"),
                                       [(None, spec)], "tool_result", row["uuid"])
            elif row["type"] == "user" and block.get("type") == "tool_result":
                out.extend(self._result(block.get("tool_use_id"), session, row.get("timestamp"),
                                        block.get("content"), "tool_result", row.get("sourceToolAssistantUUID")))
        return out

    def codex(self, row, payload, session):
        if not isinstance(session, str) or not UUID.fullmatch(session):
            return []
        return [("session_tool_parents", {
            "node": self.ctx.node, "runtime": "codex",
            "session_ref": reference("native_session", ["codex", child]),
            "parent_ref": reference("native_session", ["codex", session]),
            "parent_runtime": "codex", "started_at": started,
        }) for child, _, _, started, _ in self.codex_tools.feed(payload, utc_text(row.get("timestamp")), session)
                if child != session]
