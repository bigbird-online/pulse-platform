"""子会话的父会话记录（`pulse_session_parent/v1`）。

Agent 在自己的会话里起的 `codex exec` 是另一个原生会话，自己往往不声明 WI。父子之间靠运行时写进子进程环境的
会话号相连，不按时间推断：
- CC 给它的 Bash 工具设 `CLAUDE_CODE_SESSION_ID`（本会话号；子代理的 Bash 也是主会话号）；
- Codex 给它的 shell 工具设 `CODEX_THREAD_ID`（本线程号）。
codex exec 继承这些变量；Codex 每轮结束调用 config.toml 的 `notify` 程序，进程同样继承，参数末项是本轮的
JSON，其中 `thread-id` 是子会话自己的会话号。Codex 不给 notify 进程设它自己的 `CODEX_THREAD_ID`，Relay
服务进程里也没有这两个变量（两台节点 12-04 实测），所以 Relay 直接起的会话不写记录。

notify 入口（runtime/codex-notify.py，装成发布目录之外的固定文件）每轮调 record_turn 写一行：子会话号与环境里的父会话号。两个变量都有（如 CC 起的 Codex
又起 codex exec）时两个都记，归属时判不出哪个是直接父会话，按未知处理。记录与 WI 切换点记录同放
wi-evidence/<YYYY-MM>.jsonl（同一把文件锁、同一个追尾来源），按 schema 区分。写失败只返回 False，不影响 Codex。
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path

from . import wi_evidence
from .wi_evidence import SESSION_ID

SCHEMA = "pulse_session_parent/v1"
# 父会话号所在的环境变量：(父会话的 runtime, 变量名)
PARENT_ENV = (("cc", "CLAUDE_CODE_SESSION_ID"), ("codex", "CODEX_THREAD_ID"))


def parents_from_env(env, child) -> list[dict[str, str]]:
    """环境里合格的父会话号；等于子会话自己的不算。"""
    found = []
    for runtime, name in PARENT_ENV:
        value = env.get(name)
        if isinstance(value, str) and SESSION_ID.fullmatch(value) and value != child:
            found.append({"runtime": runtime, "session_id": value})
    return found


def record(*, session_id, parents, observed_at):
    """一条记录：子会话（Codex）与它的父会话。子会话号不合格式、或没有父会话时为 None，不写。"""
    if not isinstance(session_id, str) or SESSION_ID.fullmatch(session_id) is None or not parents:
        return None
    return {"schema": SCHEMA, "runtime": "codex", "session_id": session_id, "parents": list(parents),
            "observed_at": observed_at}


def append(row, root=None) -> bool:
    """整行追加，或什么都不写；失败返回 False，不抛出。"""
    try:
        folder = Path(root) if root is not None else wi_evidence.default_root()
        return wi_evidence._append_line(folder, row, row["observed_at"])
    except Exception:
        return False


def record_turn(payload, env, root=None) -> bool:
    """notify 一轮的 JSON（Codex 追加在参数末尾）：本轮结束（agent-turn-complete）且环境里有父会话号时写一行。
    写了返回 True；不是本轮结束、没有父会话、写失败都返回 False，不抛出。"""
    try:
        event = json.loads(payload)
        if not isinstance(event, dict) or event.get("type") != "agent-turn-complete":
            return False
        child = event.get("thread-id")
        row = record(session_id=child, parents=parents_from_env(env, child),
                     observed_at=wi_evidence.utc_text(datetime.now(timezone.utc)))
        return row is not None and append(row, root=root)
    except Exception:
        return False
