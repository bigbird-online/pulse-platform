"""WI 切换点记录抽取（`pulse_wi_evidence/v1`，写入方见 pulse_compute_cost/wi_evidence.py）。

每行是声明服务或 CC hook 在一次 WI 调用当时写下的一条记录，自带会话、线程身份、调用区间与结果；
这里只做校验与规范化，不推断。字段不全或不合格式的行不进库，计入诊断。
CC hook 的记录另带 action（declare 或 pulse_work_item 的动作）与 request_id（execute 发给内核的请求号，
其余调用为 null），视图按 (会话, request_id) 把内核写入接到发出它的那次调用；没有这两项的记录（旧 hook、
声明服务）照收，两列记空串。CC hook 的记录还带 start_known（CC 给了调用耗时，0 毫秒也算，即 started_at 是真实开始），
进库记 1；为 false 或没有这一项（旧 hook、声明服务）记 0，视图据此区分 0 毫秒调用与开始未知（views.sql t_thread_writes）。

同一目录里还有子会话的父会话记录（`pulse_session_parent/v1`，写入方见 pulse_compute_cost/session_parent.py）：
每个父会话一行进 session_parents（子会话、父会话的引用与父会话的 runtime），同一子会话每轮重写的同一行幂等。
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from pulse_compute_cost.receipts import reference
from pulse_compute_cost import session_parent
from pulse_compute_cost.wi_evidence import RUNTIMES, SCHEMA, SESSION_ID, TOOLS

from .store import claim_wi, utc_text


class Extractor:
    # 2：收 action、request_id 两列；升版让节点重读旧文件，补上 hook 已写下的这两项
    # 3：收父会话记录（pulse_session_parent/v1）；旧版抽取器把它记 schema_unknown 跳过，升版重读补上
    # 4：收 start_known；升版让节点重读，补上旧版抽取器读过、记成 0 的新 hook 记录
    PARSER_VERSION = 4

    def __init__(self, ctx, state: dict[str, Any]):
        self.ctx = ctx

    def state(self) -> dict[str, Any]:
        return {}

    def wants(self, line: bytes) -> bool:
        return True

    def feed(self, line: bytes) -> list[tuple[str, dict[str, Any]]]:
        try:
            row = json.loads(line)
        except ValueError:
            self.ctx.note("wi_evidence_invalid_json")
            return []
        if isinstance(row, dict) and row.get("schema") == session_parent.SCHEMA:
            return self._parents(row)
        if not isinstance(row, dict) or row.get("schema") != SCHEMA:
            self.ctx.note("wi_evidence_schema_unknown")
            return []
        runtime, tool, session, agent = row.get("runtime"), row.get("tool"), row.get("session_id"), row.get("agent_id")
        started, ended = utc_text(row.get("started_at")), utc_text(row.get("ended_at"))
        call, wi = row.get("call_id"), row.get("wi")
        action, request, known = row.get("action"), row.get("request_id"), row.get("start_known")
        if (runtime not in RUNTIMES or tool not in TOOLS or not isinstance(session, str) or not session
                or not isinstance(agent, str) or started is None or ended is None or started > ended
                or not isinstance(row.get("ok"), bool) or not (call is None or isinstance(call, str))
                or not (wi is None or isinstance(wi, str)) or not (action is None or isinstance(action, str))
                or not (request is None or isinstance(request, str))
                or not (known is None or isinstance(known, bool))):
            self.ctx.note("wi_evidence_field_invalid")
            return []
        # json.loads 收下的孤立代理项（如 "\ud800"）编不成 UTF-8，进库时会让整批写入失败、游标卡在这一行：
        # 记录与规范化结果里的字符串都须能编码，否则按字段不合计入诊断，游标照常前进。
        try:
            out = {
                "node": self.ctx.node, "runtime": runtime,
                "record_id": hashlib.sha256(json.dumps(row, sort_keys=True, ensure_ascii=False,
                                                       separators=(",", ":")).encode()).hexdigest()[:32],
                "session_ref": reference("native_session", [runtime, session]), "agent_id": agent,
                "call_id": call or "", "tool": tool, "wi": "" if wi is None else claim_wi(wi),
                "started_at": started, "ended_at": ended, "ok": 1 if row["ok"] else 0,
                "action": action or "", "request_id": request or "", "start_known": 1 if known else 0}
            for value in out.values():
                if isinstance(value, str):
                    value.encode("utf-8")
        except UnicodeEncodeError:
            self.ctx.note("wi_evidence_field_invalid")
            return []
        return [("wi_evidence", out)]

    def _parents(self, row: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        """子会话（Codex）与环境里的每个父会话各一行；任一字段不合格式整条不收，计入诊断。"""
        child, parents = row.get("session_id"), row.get("parents")
        if (row.get("runtime") != "codex" or not isinstance(child, str) or SESSION_ID.fullmatch(child) is None
                or utc_text(row.get("observed_at")) is None or not isinstance(parents, list) or not parents
                or any(not isinstance(p, dict) or p.get("runtime") not in RUNTIMES
                       or not isinstance(p.get("session_id"), str) or SESSION_ID.fullmatch(p["session_id"]) is None
                       or p["session_id"] == child for p in parents)):
            self.ctx.note("session_parent_field_invalid")
            return []
        scope = reference("native_session", ["codex", child])
        return [("session_parents", {"node": self.ctx.node, "runtime": "codex", "session_ref": scope,
                                     "parent_ref": reference("native_session", [p["runtime"], p["session_id"]]),
                                     "parent_runtime": p["runtime"]}) for p in parents]
