"""Codex rollout 抽取：累计用量取差、分叉拷贝段只更新基线、回合声明（合同第 2 节 Codex）。"""
from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

from pulse_compute_cost.receipts import reference

from . import turns
from .extract_cc import count
from .extract_subcalls import Subcalls
from .store import claim_wi, utc_text

KEYS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens")
ZERO = [0, 0, 0, 0]
MCP_DECLARE = re.compile(
    r'\s*text\(\s*await\s+tools\.mcp__pulse_request_purpose__declare_session_wi\(\s*\{\s*"?wi"?\s*:\s*"([^"]+)"\s*\}\s*\)\s*\)\s*;')
SESSION_SUFFIX = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$")


def counter(value: object) -> list[int] | None:
    """累计计数四项；CLI 协议没有写缓存一类，缺省记 0；其余缺失即无法取差。"""
    if not isinstance(value, dict):
        return None
    result = [count(value.get(k)) for k in KEYS]
    if result[2] is None and value.get("cache_write_input_tokens") is None:
        result[2] = 0
    return None if any(v is None for v in result) else result


def session_suffix(path: Path) -> str | None:
    match = SESSION_SUFFIX.search(path.name.removesuffix(".zst").removesuffix(".jsonl"))
    return match[1] if match else None


def _declaration(payload: dict[str, Any]) -> tuple[str, str] | None:
    """首条语句即声明的 exec，或直接的 MCP 调用；返回 (声明的原样 WI, 方式 'mcp' 或 'command')。"""
    kind, name = payload.get("type"), payload.get("name")
    if kind == "custom_tool_call" and name == "exec" and isinstance(payload.get("input"), str):
        match = MCP_DECLARE.match(payload["input"])
        if match:
            return match[1], "mcp"
        from pulse_compute_cost.native_request_purpose import _declaration_command, _leading_declaration_command
        command = _leading_declaration_command(payload)
        fields = _declaration_command(command) if command else None
        return (fields["purpose"], "command") if fields else None
    if kind == "function_call" and isinstance(name, str) and name.endswith("declare_session_wi"):
        try:
            arguments = json.loads(payload.get("arguments") or "{}")
        except ValueError:
            return None
        wi = arguments.get("wi") if isinstance(arguments, dict) else None
        return (wi, "mcp") if isinstance(wi, str) else None
    return None


def _texts(output: object) -> list[str]:
    if isinstance(output, str):
        return [output]
    if isinstance(output, list):
        return [b["text"] for b in output if isinstance(b, dict) and isinstance(b.get("text"), str)]
    return []


TRANSPORT = "codex_session_wi/v1"
# 输出过长时 Codex 在打印值前加的提示行，打印值从其后的空行之后开始
TRUNCATION = re.compile(r"Warning: truncated output \(original token count: \d+\)\nTotal output lines: \d+\n\n")


def _without_truncation_notice(text: str) -> str:
    match = TRUNCATION.match(text)
    return text[match.end():] if match else text


def _mcp_result(value: object) -> dict[str, Any] | None:
    """打印出的 MCP 结果对象：直接的，或包在 {"status": "fulfilled", "value": …} 里的；
    直接调用工具时输出只有确认本身（schema 为 codex_session_wi/v1）。"""
    if isinstance(value, dict) and value.get("schema") == TRANSPORT:
        return {"structuredContent": value}
    if isinstance(value, dict) and "structuredContent" not in value and isinstance(value.get("value"), dict):
        value = value["value"]
    return value if isinstance(value, dict) and ("structuredContent" in value or "isError" in value) else None


RECEIPT_KEYS = {"chunk_id", "exit_code", "output", "wall_time_seconds"}


def _text_block(block: object) -> str | None:
    """原生输出块：恰好 type、text 两个键，type 为 input_text 或 text。"""
    if (isinstance(block, dict) and set(block) == {"type", "text"} and block["type"] in ("input_text", "text")
            and isinstance(block["text"], str)):
        return block["text"]
    return None


def _command_result(wi: str, output: object) -> bool | None:
    """命令声明的结果在固定首槽：输出列表第 1 块是原生框架文字，第 2 块是首条命令的完成回执。

    布局与 native_request_purpose._leading_exec_texts 相同：两块都须是原生文字块；框架块不能是
    JSON 值（打印出的 JSON 不是框架）；回执去掉 Codex 截断提示后须是完整的完成回执封装
    （chunk_id 非空、exit_code 整数、output 文字、wall_time_seconds 数值，另只许 original_token_count）。
    回执可读时：退出码 0 且打印的声明确认里 purpose 与声明相同为接受，否则为拒绝；
    布局或封装不符（未知布局）时返回 None，声明保持未确认。
    """
    from pulse_compute_cost.native_request_purpose import DECLARATION_SCHEMA, MAX_BYTES
    if not isinstance(output, list) or len(output) < 2:
        return None
    frame, first = _text_block(output[0]), _text_block(output[1])
    if frame is None or first is None:
        return None
    try:
        json.loads(frame)
    except ValueError:
        pass
    else:
        return None
    first = _without_truncation_notice(first)
    if len(first) > MAX_BYTES:
        return None
    try:
        result = json.loads(first)
    except ValueError:
        return None
    if (not isinstance(result, dict) or not RECEIPT_KEYS <= set(result) <= RECEIPT_KEYS | {"original_token_count"}
            or not isinstance(result["chunk_id"], str) or not result["chunk_id"]
            or type(result["exit_code"]) is not int or not isinstance(result["output"], str)
            or type(result["wall_time_seconds"]) not in (int, float)):
        return None
    if result["exit_code"] != 0:
        return False
    for line in _without_truncation_notice(result["output"]).splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict) and value.get("schema") == DECLARATION_SCHEMA and value.get("purpose") == wi:
            return True
    return False


def _accepted(how: str, wi: str, output: object) -> bool | None:
    """声明是否被登记服务接受：只看声明调用自己的结果，不看同一脚本里其后命令的退出码。

    MCP：声明是脚本首条语句，第一个 MCP 结果即它的结果；须非错误、schema 为 codex_session_wi/v1、
    wi 与声明逐字相同（服务拒绝时返回 isError 与 explicit_wi_required 等原因）。
    命令：见 _command_result；首槽读不懂时返回 None（未确认）。
    """
    if how == "command":
        return _command_result(wi, output)
    for text in _texts(output):
        text = _without_truncation_notice(text)
        for piece in (text, *text.splitlines()):
            try:
                result = _mcp_result(json.loads(piece))
            except ValueError:
                continue
            if result is not None:
                break
        else:
            continue
        content = result.get("structuredContent")
        return (result.get("isError") is not True and isinstance(content, dict)
                and content.get("schema") == TRANSPORT and content.get("wi") == wi)
    return False


# 回合首条用户消息之前 Codex 注入的上下文，不是请求本身
CONTEXT_PREFIXES = ("<environment_context>", "# AGENTS.md instructions", "<user_instructions>", "<permissions")


def _first_meta(path: Path) -> dict[str, Any] | None:
    from compression import zstd
    opener = zstd.open if path.name.endswith(".zst") else open
    try:
        with opener(path, "rb") as handle:
            row = json.loads(handle.readline())
    except (OSError, ValueError):
        return None
    return row.get("payload") if isinstance(row, dict) and row.get("type") == "session_meta" else None


def _spawn_parent(payload: dict[str, Any]) -> str | None:
    """子代理线程（thread_spawn）的发起线程；界面里的普通分叉不算。"""
    source = payload.get("source")
    spawn = source.get("subagent", {}).get("thread_spawn") if isinstance(source, dict) \
        and isinstance(source.get("subagent"), dict) else None
    parent = payload.get("parent_thread_id") or (spawn or {}).get("parent_thread_id")
    return parent if isinstance(parent, str) and parent else None


def root_session(ctx, parent: str) -> str:
    """沿 parent_thread_id 上溯到根线程；父文件找不到就停在已知的最上层。"""
    shared = ctx.shared
    if "codex_by_session" not in shared:
        index: dict[str, Path] = {}
        for path in shared.get("codex_files", []):
            sid = session_suffix(path)
            if sid:
                index.setdefault(sid, path)
        shared["codex_by_session"] = index
    roots = shared.setdefault("codex_roots", {})
    current, seen = parent, set()
    while current not in seen and len(seen) < 8:
        seen.add(current)
        if current in roots:
            current = roots[current]
            break
        path = shared["codex_by_session"].get(current)
        meta = _first_meta(path) if path else None
        upper = _spawn_parent(meta) if meta else None
        if not upper:
            break
        current = upper
    for sid in seen:
        roots[sid] = current
    return current


class Extractor:
    # 4：声明是否被接受只看声明自己的结果（此前同一脚本里其后命令退出码 0 也算接受）；WI 规范写法
    # 5：重读转写，补齐工具结果里的子会话证据
    # 8：重读转写，补认 codex 启动前的 stdin 提示行
    PARSER_VERSION = 8

    def __init__(self, ctx, state: dict[str, Any]):
        self.ctx = ctx
        self.subcalls = Subcalls(ctx, state.get("subcalls", {}))
        self.session: str | None = state.get("session")
        self.parent: str | None = state.get("parent")
        self.cwd = state.get("cwd")
        self.model = state.get("model")
        self.turn = state.get("turn", "")
        self.base: list[int] = state.get("base", list(ZERO))
        self.copy = bool(state.get("copy"))
        self.pending: dict[str, dict[str, Any]] = state.get("pending", {})
        self.root: str | None = state.get("root")          # 子代理线程所属的根线程；主线程为 None
        self.origin: dict[str, Any] | None = state.get("origin")   # 等待首条用户消息的回合

    def state(self) -> dict[str, Any]:
        return {"session": self.session, "parent": self.parent, "cwd": self.cwd, "model": self.model,
                "turn": self.turn, "base": self.base, "copy": self.copy, "pending": self.pending,
                "root": self.root, "origin": self.origin, "subcalls": self.subcalls.pending}

    def wants(self, line: bytes) -> bool:
        return ((self.origin is not None and b'"user"' in line) or b'"session_meta"' in line or b'"turn_context"' in line
                or b'"token_count"' in line or b'"task_started"' in line or b"declare" in line
                or ((b"codex" in line or b"write_stdin" in line) and (b'"function_call"' in line or b'"custom_tool_call"' in line))
                or ((self.pending or self.subcalls.codex_tools.calls) and b"_output" in line))

    # 分叉拷贝段：子会话自己的 session_meta 之后紧跟父会话的 session_meta 与（压缩过的）历史。
    # 实测（11 月 3 个分叉文件）拷贝段的时间戳与序号被改写、内容被压缩，逐行哈希比对
    # （_copied_parent_positions）只能对上 0–8 行；改为按 ID 时序判定：Codex 的会话与回合 ID
    # 都是按时间递增的 UUIDv7，拷贝段里的回合早于子会话创建，子会话自己的第一个回合
    # （turn_id 大于子会话 ID）开始即拷贝段结束。拷贝段内的累计计数只更新基线，不出事件。
    def feed(self, line: bytes) -> list[tuple[str, dict[str, Any]]]:
        try:
            row = json.loads(line)
        except ValueError:
            self.ctx.note("codex_invalid_json")
            return []
        payload = row.get("payload") if isinstance(row, dict) else None
        if not isinstance(payload, dict):
            return []
        kind = row.get("type")
        if kind == "session_meta":
            sid = payload.get("id") or payload.get("session_id")
            if self.session is None and isinstance(sid, str):
                self.session = sid
                self.cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else self.cwd
                parent = payload.get("forked_from_id") or payload.get("parent_thread_id")
                self.parent = parent if isinstance(parent, str) else None
                spawn = _spawn_parent(payload)
                self.root = root_session(self.ctx, spawn) if spawn else None
                originator = payload.get("originator")
                if not self.root and isinstance(originator, str) and originator:
                    # Codex App（"Codex Desktop"）与命令行 exec（多为 Relay 启动）；子代理线程归根线程，不单记
                    return [("session_entrypoints", {
                        "node": self.ctx.node, "runtime": "codex",
                        "session_ref": reference("native_session", ["codex", sid]),
                        "entrypoint": "codex_app" if originator == "Codex Desktop" else
                                      "codex_exec" if originator == "codex_exec" else "codex:" + originator[:40],
                        "source": "codex_originator"})]
            elif isinstance(sid, str) and sid != self.session and sid == self.parent:
                self.copy = True
            return []
        if kind == "turn_context":
            if isinstance(payload.get("model"), str):
                self.model = payload["model"]
            if isinstance(payload.get("cwd"), str) and not self.copy:
                self.cwd = payload["cwd"]
            return []
        if kind == "event_msg" and payload.get("type") == "task_started":
            turn = payload.get("turn_id")
            out: list[tuple[str, dict[str, Any]]] = []
            if isinstance(turn, str):
                if self.copy and turn > (self.session or ""):
                    self.copy = False
                if not self.copy:
                    out.extend(self._close_origin())
                    attribution = payload.get("turn_attribution") if isinstance(payload.get("turn_attribution"), dict) else {}
                    if self.root:
                        # 子代理线程的回合由根线程的某个回合发起：沿用那个回合（同 CC 子代理沿用发起回合）
                        parent_turn = attribution.get("parent_turn_id")
                        self.turn = parent_turn if isinstance(parent_turn, str) and parent_turn else turn
                    else:
                        self.turn = turn
                        self.origin = {"turn": turn, "trigger": attribution.get("turn_trigger"),
                                       "at": utc_text(row.get("timestamp")) or "1970-01-01T00:00:00.000Z"}
                        if self.origin["trigger"] in turns.CODEX_HUMAN_TRIGGERS:
                            out.extend(self._close_origin(""))
            return out
        if (kind == "response_item" and payload.get("type") == "message" and payload.get("role") == "user"
                and self.origin is not None and not self.copy):
            text = turns.message_text(payload.get("content"))
            if not text.lstrip().startswith(CONTEXT_PREFIXES):
                return self._close_origin(text)
            return []
        if kind == "event_msg" and payload.get("type") == "token_count":
            return self._usage(row, payload, bool(self.copy))
        if kind == "response_item" and not self.copy:
            return self._claims(row, payload) + self.subcalls.codex(row, payload, self._own())
        return []

    def _own(self) -> str:
        return self.session or session_suffix(self.ctx.path) or self.ctx.path.stem

    def _session(self) -> str:
        """事件所属会话：子代理线程记在根线程名下，自己的线程号记 agent_id。"""
        return self.root or self._own()

    def _agent(self) -> str:
        return self._own() if self.root else ""

    def _close_origin(self, text: str | None = None) -> list[tuple[str, dict[str, Any]]]:
        """回合起点来源：首条用户消息（或回合结束仍没有用户消息时为空正文）交 turns.classify 判定。"""
        origin, self.origin = self.origin, None
        if origin is None:
            return []
        return [("turn_origins", {
            "node": self.ctx.node, "runtime": "codex",
            "session_ref": reference("native_session", ["codex", self._session()]), "turn_id": origin["turn"],
            "origin": turns.classify(text, trigger=origin.get("trigger")), "occurred_at": origin["at"]})]

    def _usage(self, row, payload, copied) -> list[tuple[str, dict[str, Any]]]:
        info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
        total = counter(info.get("total_token_usage"))
        if total is None:
            if info.get("total_token_usage") is not None:
                self.ctx.note("codex_counter_invalid")
            return []
        delta = [a - b for a, b in zip(total, self.base)]
        if any(d < 0 for d in delta):
            if total == counter(info.get("last_token_usage")):
                delta = list(total)           # 计数器从 0 重新开始
            else:
                self.ctx.note("codex_counter_decrease")
                self.base = total
                return []
        self.base = total
        if copied or not any(delta):
            return []
        uncached = delta[0] - delta[1] - delta[2]
        if uncached < 0:
            self.ctx.note("codex_input_split_negative")
        session, own = self._session(), self._own()
        occurred = utc_text(row.get("timestamp"))
        if occurred is None:
            self.ctx.note("codex_usage_without_time")
            return []
        return [("usage_events", {
            "node": self.ctx.node, "runtime": "codex", "event_id": own + ":" + "-".join(map(str, total)),
            "request_id": "", "source": "native", "granularity": "request", "session_id": session,
            "session_ref": reference("native_session", ["codex", session]), "agent_id": self._agent(),
            "turn_id": self.turn, "occurred_at": occurred, "model": self.model, "cwd": self.cwd,
            "input_uncached": uncached if uncached >= 0 else None, "cache_read": delta[1],
            "cache_write": delta[2], "output": delta[3], "final": 1})]

    def _claims(self, row, payload) -> list[tuple[str, dict[str, Any]]]:
        call = payload.get("call_id")
        if payload.get("type") in ("custom_tool_call_output", "function_call_output") and call in self.pending:
            claim = self.pending.pop(call)
            how, declared = claim.pop("how", "mcp"), claim.pop("declared", claim["wi"])
            verdict = _accepted(how, declared, payload.get("output"))
            claim["status"] = "pending" if verdict is None else "accepted" if verdict else "rejected"
            return [("wi_claims", claim)]
        declaration = _declaration(payload)
        if declaration is None or not isinstance(call, str):
            return []
        declared, how = declaration
        session = self._session()
        # 子代理线程自己的声明只管它自己（scope=subagent），不改写发起回合的归属
        claim = {"node": self.ctx.node, "runtime": "codex", "claim_id": call,
                 "scope": "subagent" if self.root else "turn",
                 "session_ref": reference("native_session", ["codex", session]), "turn_id": self.turn,
                 "agent_id": self._agent(), "wi": claim_wi(declared), "status": "pending",
                 "occurred_at": utc_text(row.get("timestamp")) or "1970-01-01T00:00:00.000Z"}
        self.pending[call] = dict(claim, how=how, declared=declared)
        return [("wi_claims", claim)]
