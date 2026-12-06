"""追尾：按游标逐行读原始记录，交给各 Runtime 的抽取器，幂等写进节点库（合同第 2 节）。

只消费以 \\n 结尾的完整行；inode 变、文件变短、文件头变、parser_version 升，任一发生即从 0 重读。
行与游标在同一事务落盘，中途退出不丢不重。符号链接一律跳过。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import stat
import time
from typing import Any, Callable, Mapping

from . import store

HEAD_BYTES = 4096
RETRACT = "retract:"          # 抽取器产出 ("retract:<表>", 行) 即撤销该行
PATH_FIELD = "__path__"       # 行的来源文件不是当前文件时由抽取器指明
CHUNK_BYTES = 8 * 1024 * 1024
# 10 月及以前不迁移（合同前提 P2）：最后修改早于 11-01（Asia/Shanghai）的文件不会含 11 月事件。
SINCE = "2026-11-01T00:00:00+08:00"
KINDS = ("cc", "codex", "pi", "relay_host", "wi_evidence")
# agy 的对话目录：<账户主目录>/.gemini/antigravity-cli/brain/<对话号>/（内核 agy 来源的 session_root 同此）
AGY_BRAIN = Path(".gemini/antigravity-cli/brain")
AGY_CONVERSATION = re.compile(r"[A-Za-z0-9-]{1,128}")


@dataclass
class FileContext:
    node: str
    path: Path
    runtime: str                      # cc | codex | pi | host | wi_evidence
    source: Mapping[str, Any] = field(default_factory=dict)
    shared: dict[str, Any] = field(default_factory=dict)   # 本轮共享索引（人类输入渠道、Codex 父线程）
    diagnostics: dict[str, int] = field(default_factory=dict)
    conn: Any = None

    def note(self, reason: str) -> None:
        self.diagnostics[reason] = self.diagnostics.get(reason, 0) + 1


def extractor_for(runtime: str):
    import importlib
    return importlib.import_module(f"{__package__}.extract_{runtime}").Extractor


RELAY_PATHS_ENV = "PULSE_RELAY_PATHS"
CRON_JOBS_PATH_ENV = "CRON_JOBS_PATH"


def _relay_path_map(file: str | Path) -> Mapping[str, Any] | None:
    try:
        document = json.loads(Path(file).read_bytes())
    except (OSError, ValueError):
        return None
    paths = document.get("paths") if isinstance(document, Mapping) else None
    return paths if isinstance(paths, Mapping) else None


def cron_jobs_path(env: Mapping[str, str] | None = None) -> Path | None:
    """本机 Relay 的 cron-jobs.json，沿用 Relay/src/config-paths.ts resolveCronJobsPath 的定位顺序：
    设了 $PULSE_RELAY_PATHS 就取其路径图的 cronConfig（受管实例以路径图为准）→ $CRON_JOBS_PATH →
    <PULSE>/data/cron-jobs.json。计量入口（ownermac launchd collect-local、Oracle systemd refresh）的环境里
    没有这两个变量，而两台机器的 Relay 都以 $PULSE_RELAY_PATHS=~/.local/share/pulse/config/relay/paths.json
    运行（11-22 核过），所以变量都没有时先读这张受管路径图，再退到 Relay 的仓内默认。"""
    env = os.environ if env is None else env
    explicit = env.get(RELAY_PATHS_ENV)
    if explicit:
        paths = _relay_path_map(explicit)
        if paths and isinstance(paths.get("cronConfig"), str):
            return Path(paths["cronConfig"])
    if env.get(CRON_JOBS_PATH_ENV):
        return Path(env[CRON_JOBS_PATH_ENV])
    paths = _relay_path_map(store.home() / ".local/share/pulse/config/relay/paths.json")
    if paths and isinstance(paths.get("cronConfig"), str):
        return Path(paths["cronConfig"])
    default = Path(__file__).resolve().parents[2] / "data" / "cron-jobs.json"
    return default if default.exists() else None


def load_registry(registry: str | Path | Mapping[str, Any] | None) -> Mapping[str, Any]:
    """读来源登记。从文件读时补上同目录下的 WI 切换点记录目录 `wi-evidence/`（`wi_evidence` 来源）：
    登记文件 ~/.local/state/pulse/compute-cost/sources.json 与写入方的目录
    （pulse_compute_cost.wi_evidence.default_root）同在一处；旧采集器只认既有来源种类，所以不写进
    sources.json。登记里已有 `wi_evidence` 来源时以登记为准。读的是本账户自己的登记时，再补上本账户的
    agy 对话目录（`agy` 来源，见 agy_session_rows），已登记 `agy` 来源的以登记为准。直接传入的登记原样使用。"""
    if registry is None:
        registry = store.home() / ".local/state/pulse/compute-cost/sources.json"
    if isinstance(registry, Mapping):
        return registry
    document = json.loads(Path(registry).read_bytes())
    sources = document.get("sources") if isinstance(document, Mapping) else None
    if isinstance(sources, list) and not any(isinstance(s, Mapping) and s.get("kind") == "wi_evidence"
                                             for s in sources):
        sources = sources + [{"id": "wi-evidence", "kind": "wi_evidence",
                              "path": str(Path(registry).parent / "wi-evidence")}]
    if isinstance(sources, list) and not any(isinstance(s, Mapping) and s.get("kind") == "agy" for s in sources) \
            and Path(registry) == store.home() / ".local/state/pulse/compute-cost/sources.json":
        # 本账户自己的登记：补上本账户的 agy 对话目录（只读目录名，见 agy_session_rows）
        sources = sources + [{"id": "agy-brain", "kind": "agy", "path": str(store.home() / AGY_BRAIN)}]
    return {**document, "sources": sources} if isinstance(sources, list) else document


JSONL = (".jsonl", ".jsonl.zst")
EVIDENCE_FILE = re.compile(r"[0-9]{4}-[0-9]{2}\.jsonl")    # wi-evidence/<YYYY-MM>.jsonl


def compressed(path: Path) -> bool:
    """Codex 归档会话压缩成 .jsonl.zst（11 月有 hestia 一个 42MB 的会话）；整文件一次读完，不可续读。"""
    return path.name.endswith(".zst")


def _zst_batches(path: Path):
    from compression import zstd
    with zstd.open(path, "rb") as handle:
        batch, size = [], 0
        for line in handle:
            if not line.endswith(b"\n"):
                break
            batch.append(line[:-1])
            size += len(line)
            if size >= CHUNK_BYTES:
                yield batch
                batch, size = [], 0
        yield batch


def _walk(root: Path, accept: Callable[[Path, Path], bool]) -> list[Path]:
    """不跟随符号链接的递归枚举；accept(root, path) 决定是否收。"""
    if not root.exists() or root.is_symlink():
        return []
    if root.is_file():
        return [root]
    found = []
    for directory, dirs, files in os.walk(root, followlinks=False):
        here = Path(directory)
        dirs[:] = sorted(d for d in dirs if not (here / d).is_symlink())
        for name in sorted(files):
            path = here / name
            if name.endswith(JSONL) and not path.is_symlink() and accept(root, path):
                found.append(path)
    return found


def _cc_accept(root: Path, path: Path) -> bool:
    parts = path.relative_to(root).parts
    # <项目>/<会话>.jsonl，或 <项目>/<会话>/subagents/agent-<号>.jsonl
    return len(parts) == 2 or (len(parts) == 4 and parts[2] == "subagents")


def _pi_paths(source: Mapping[str, Any]) -> list[Path]:
    from pulse_compute_cost.source_layout import manifest_paths, pi_files
    roots = manifest_paths(source) or [Path(p) for p in ([source["path"]] if "path" in source else source.get("paths", []))]
    result = []
    for root in roots:
        if root.exists() and not root.is_symlink():
            result.extend(p for p in pi_files(root, source.get("layout"), {"files_invalid": 0, "errors": {}, "excluded_directories": 0}) if not p.is_symlink())
    return result


def enumerate_sources(registry: Mapping[str, Any]) -> list[tuple[str, Path, Mapping[str, Any]]]:
    """(runtime, 文件, 所属登记) 列表，同一文件只出现一次。"""
    result: dict[Path, tuple[str, Path, Mapping[str, Any]]] = {}
    for source in registry.get("sources", []):
        kind = source.get("kind")
        if kind not in KINDS:
            continue
        roots = [Path(p) for p in ([source["path"]] if "path" in source else []) + list(source.get("paths", []))]
        if kind == "codex" and source.get("calendar_root"):
            roots.append(Path(source["calendar_root"]))
        if kind == "cc":
            files = [p for r in roots for p in _walk(r, _cc_accept) if not compressed(p)]
        elif kind == "codex":
            files = [p for r in roots for p in _walk(r, lambda _r, p: p.name.startswith("rollout-"))]
        elif kind == "pi":
            files = _pi_paths(source)
        elif kind == "wi_evidence":
            files = [p for r in roots for p in _walk(r, lambda r, p: p.parent == r and EVIDENCE_FILE.fullmatch(p.name))]
        else:
            files = [p for r in roots for p in _walk(r, lambda r, p: p.parent == r and not compressed(p))]
        runtime = "host" if kind == "relay_host" else kind
        for path in files:
            result.setdefault(path, (runtime, path, source))
        if kind == "cc":
            # 同一 HOME 下的 Codex 会话（如 Relay agent-homes/<agent>/.codex/sessions）没有单独登记：
            # 登记了 <HOME>/.claude/projects 就一并追 <HOME>/.codex/sessions
            for root in roots:
                if root.name == "projects" and root.parent.name == ".claude":
                    sibling = root.parent.parent / ".codex" / "sessions"
                    for path in _walk(sibling, lambda _r, p: p.name.startswith("rollout-")):
                        result.setdefault(path, ("codex", path, {**source, "kind": "codex"}))
    return sorted(result.values(), key=lambda item: str(item[1]))


def _encodable(value: Any) -> bool:
    """能存进库的字符串：JSON 里的孤立代理项（\\ud800）编不成 UTF-8，写库时会让整批失败。"""
    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def workspace_rows(registry: Mapping[str, Any], node: str) -> list[tuple[str, dict[str, Any]]]:
    chosen: dict[str, str] = {}
    for source in registry.get("sources", []):
        for actor in source.get("workspace_actors") or []:
            root, agent = actor.get("workspace_root"), actor.get("agent")
            if _encodable(root) and _encodable(agent) and actor.get("node", node) == node:
                chosen[root] = min(agent, chosen.get(root, agent))
    return [("workspaces", {"node": node, "workspace_root": r, "agent": a}) for r, a in sorted(chosen.items())]


def agy_session_rows(registry: Mapping[str, Any], node: str,
                     diagnostics: dict[str, int] | None = None) -> list[tuple[str, dict[str, Any]]]:
    """agy 会话只有 Relay Host 的用量记录，里面的会话只有哈希引用；内核却以 agy 的对话号认会话（对话目录名，
    Relay 起 agy 时用 --conversation 续接并写会话来源证明）。登记的 agy 来源（对话目录的根）下每个对话目录
    记一行原生会话号，供 holder_claims 接上该会话对内核的写入。只读目录名，不读转写；链接不跟随。

    读不了的根或条目（无权限、扫描中被删等 OSError）记诊断 agy_sessions_unreadable 后跳过，不中断本轮其他来源；
    原生会话号只增不撤，漏掉的下一轮读到再补。"""
    from pulse_compute_cost.receipts import reference
    notes = diagnostics if diagnostics is not None else {}

    def gap() -> None:
        notes["agy_sessions_unreadable"] = notes.get("agy_sessions_unreadable", 0) + 1
    rows = {}
    for source in registry.get("sources", []):
        if source.get("kind") != "agy":
            continue
        for root in [Path(p) for p in ([source["path"]] if "path" in source else []) + list(source.get("paths", []))]:
            try:
                if root.is_symlink() or not root.is_dir():
                    continue
                entries = list(os.scandir(root))
            except OSError:
                gap()
                continue
            for entry in entries:
                if not AGY_CONVERSATION.fullmatch(entry.name):
                    continue
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    gap()
                    continue
                ref = reference("native_session", ["agy", entry.name])
                rows[ref] = {"node": node, "runtime": "agy", "session_ref": ref, "session_id": entry.name}
    return [("native_sessions", rows[ref]) for ref in sorted(rows)]


def registry_node(registry: Mapping[str, Any]) -> str:
    nodes = {s.get("node") for s in registry.get("sources", []) if isinstance(s.get("node"), str)}
    if len(nodes) == 1:
        return nodes.pop()
    return socket.gethostname().split(".")[0]


def _head(path: Path, size: int) -> str:
    with open(path, "rb") as handle:
        return hashlib.sha256(handle.read(min(HEAD_BYTES, size))).hexdigest()


def _since_epoch(since: str | None) -> float | None:
    return datetime.fromisoformat(since).timestamp() if since else None


def _complete_lines(handle, offset: int, limit: int) -> tuple[list[bytes], int]:
    """从 offset 读至多约 limit 字节的完整行；返回 (行列表, 新 offset)。超长行整行读完。"""
    handle.seek(offset)
    data = handle.read(limit)
    end = data.rfind(b"\n")
    while end < 0 and data:
        more = handle.read(limit)
        if not more:
            return [], offset
        data += more
        end = data.rfind(b"\n")
    if end < 0:
        return [], offset
    body = data[:end]
    return body.split(b"\n"), offset + end + 1


def process_file(conn, ctx: FileContext, extractor_cls, deadline: float) -> tuple[int, int, int]:
    """追一个文件；返回 (真变行数, 剩余积压字节, 本文件是否读过)。"""
    try:
        st = ctx.path.lstat()
    except FileNotFoundError:
        return 0, 0, 0
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return 0, 0, 0
    key = str(ctx.path)
    row = conn.execute("SELECT * FROM file_cursors WHERE path=?", (key,)).fetchone()
    version = extractor_cls.version(ctx.shared) if hasattr(extractor_cls, "version") else extractor_cls.PARSER_VERSION
    offset, state = 0, {}
    if row is not None:
        reset = (row["inode"] != st.st_ino or st.st_size < row["offset"] or row["parser_version"] != version
                 or _head(ctx.path, row["size"]) != row["head_sha256"])
        if not reset:
            offset, state = row["offset"], json.loads(row["state"])
            if offset == st.st_size and row["size"] == st.st_size:
                # 上次重读已到文件尾却没完成撤销（旧版本两步提交间中断）：在此补做
                return _recover_reread(conn, key), 0, 0
        else:
            _begin_reread(conn, key)
    changed = 0
    extractor = extractor_cls(ctx, state)
    if compressed(ctx.path):
        batches = list(_zst_batches(ctx.path))
        for index, lines in enumerate(batches):
            final = index == len(batches) - 1
            changed += _commit(conn, ctx, extractor, lines, st, st.st_size if final else 0, version, final=final)
        return changed, 0, 1
    with open(ctx.path, "rb") as handle:
        while offset < st.st_size:
            lines, new_offset = _complete_lines(handle, offset, CHUNK_BYTES)
            if new_offset == offset:
                break
            offset = new_offset
            changed += _commit(conn, ctx, extractor, lines, st, offset, version, final=offset >= st.st_size)
            if time.monotonic() > deadline:
                break
    if offset >= st.st_size:
        changed += _recover_reread(conn, key)         # 空文件重读：没有批次可带撤销
    return changed, max(0, st.st_size - offset), 1


# 撤销：每行记下产生它的来源文件（file_rows）。整文件重读开始时把旧登记改挂到 STALE+路径名下，
# 读完后旧登记里这次不再产生、且没有别的文件产生的行从事实表删除并记墓碑（retractions，随批上送，汇总库删行）。
# 文件被删除不撤销：用量确实发生过，只是原始记录没了。
STALE = "\x00stale:"


def _begin_reread(conn, key: str) -> None:
    conn.execute("BEGIN IMMEDIATE")
    for registrations in store.FILE_ROW_TABLES:
        if conn.execute(f"SELECT 1 FROM {registrations} WHERE path=? LIMIT 1", (STALE + key,)).fetchone():
            # 上一次重读没读完：丢掉半截新登记
            conn.execute(f"DELETE FROM {registrations} WHERE path=?", (key,))
        else:
            conn.execute(f"UPDATE {registrations} SET path=? WHERE path=?", (STALE + key, key))
    conn.execute("COMMIT")


def _has_stale(conn, key: str) -> bool:
    return any(conn.execute(f"SELECT 1 FROM {table} WHERE path=? LIMIT 1", (STALE + key,)).fetchone()
               for table in store.FILE_ROW_TABLES)


def _recover_reread(conn, key: str) -> int:
    if not _has_stale(conn, key):
        return 0
    with store.transaction(conn) as writer:
        return _finish_reread(conn, writer, key)


def _finish_reread(conn, writer, key: str) -> int:
    """在调用方的事务里完成重读：撤销旧登记里不再产生的行，与文件尾游标同一事务提交。"""
    retracted = 0
    for registrations in store.FILE_ROW_TABLES:
        stale = conn.execute(
            f"SELECT table_name, row_key FROM {registrations} s WHERE path=? AND NOT EXISTS("
            f"SELECT 1 FROM {registrations} n WHERE n.path=? AND n.table_name=s.table_name"
            " AND n.row_key=s.row_key)", (STALE + key, key)).fetchall()
        conn.execute(f"DELETE FROM {registrations} WHERE path=?", (STALE + key,))
        for table, row_key in stale:
            if conn.execute(f"SELECT 1 FROM {registrations} WHERE table_name=? AND row_key=?"
                            " AND substr(path, 1, 1) <> ? LIMIT 1", (table, row_key, STALE[0])).fetchone():
                continue  # 别的文件仍产生这一行
            retracted += writer.retract(table, json.loads(row_key))
    return retracted


def sweep_orphans(conn) -> int:
    """旧库升级后的一次性清扫：所有文件已按新规则重读并登记来源后，没有任何来源文件的行撤销。"""
    if store.meta(conn, "orphan_sweep") != "pending" or \
            conn.execute("SELECT 1 FROM file_cursors WHERE parser_version = -1 LIMIT 1").fetchone():
        return 0                                                        # 还有文件没按新规则重读
    with store.transaction(conn) as writer:
        retracted = 0
        for table in store.RETRACTABLE:
            for row in conn.execute(f"SELECT {', '.join(store.KEYS[table])} FROM {table}").fetchall():
                values = list(row)
                key = store.row_key(table, dict(zip(store.KEYS[table], values)))
                if not conn.execute(f"SELECT 1 FROM {store.file_row_table(table)} WHERE table_name=? AND row_key=? LIMIT 1",
                                    (table, key)).fetchone():
                    retracted += writer.retract(table, values)
        conn.execute("UPDATE meta SET value='done' WHERE key='orphan_sweep'")
    return retracted


def _commit(conn, ctx: FileContext, extractor, lines: list[bytes], st, offset: int, version: int,
            *, final: bool = False) -> int:
    """抽一批行，与游标在同一事务落盘；读到文件尾的那一批连同重读撤销一起提交。"""
    items: list[tuple[str, dict[str, Any]]] = []
    for line in lines:
        if line.strip() and extractor.wants(line):
            items.extend(extractor.feed(line))
    size = st.st_size if compressed(ctx.path) else max(st.st_size, offset)
    with store.transaction(conn) as writer:
        changed = 0
        for table, row in items:
            if table.startswith(RETRACT):
                # 抽取器要求撤销的行（迟到计数使后继增量重算）：删行记墓碑，并去掉它的来源登记
                table = table[len(RETRACT):]
                changed += writer.retract(table, [row.get(c, store.DEFAULTS.get(c)) for c in store.KEYS[table]])
                conn.execute(f"DELETE FROM {store.file_row_table(table)} WHERE table_name=? AND row_key=?",
                             (table, store.row_key(table, row)))
                continue
            if table == "wi_claims":
                row = {**row, "parser_version": version}
            changed += writer.put(table, row)
            if table in store.RETRACTABLE:
                conn.execute(f"INSERT OR IGNORE INTO {store.file_row_table(table)}"
                             "(path, table_name, row_key) VALUES(?,?,?)",
                             (row.get(PATH_FIELD) or str(ctx.path), table, store.row_key(table, row)))
        if hasattr(extractor, "flush"):
            extractor.flush(conn)
        conn.execute(
            "INSERT INTO file_cursors(path, runtime, inode, size, offset, head_sha256, parser_version, state, updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET runtime=excluded.runtime,"
            " inode=excluded.inode, size=excluded.size, offset=excluded.offset, head_sha256=excluded.head_sha256,"
            " parser_version=excluded.parser_version, state=excluded.state, updated_at=excluded.updated_at",
            (str(ctx.path), ctx.runtime, st.st_ino, size, offset, _head(ctx.path, size), version,
             json.dumps(extractor.state(), separators=(",", ":")), store.utc_now()))
        if final and _has_stale(conn, str(ctx.path)):
            changed += _finish_reread(conn, writer, str(ctx.path))
    return changed


def current_version(runtime: str, shared: dict[str, Any]) -> int:
    cls = extractor_for(runtime)
    return cls.version(shared) if hasattr(cls, "version") else cls.PARSER_VERSION


def _pending_bytes(conn, path: Path, version: int | None = None) -> int:
    """本文件尚未按当前规则读完的字节数。游标的解析版本与当前不同（升版本、owner 映射变了）即整份待重读，
    计全长（空文件计 1），使积压非 0、发布端不判完整。"""
    try:
        st = path.lstat()
    except FileNotFoundError:
        return 0
    row = conn.execute("SELECT offset, inode, parser_version FROM file_cursors WHERE path=?", (str(path),)).fetchone()
    if row is None or row["inode"] != st.st_ino or st.st_size < row["offset"] \
            or (version is not None and row["parser_version"] != version):
        return max(st.st_size, 1) if row is not None else st.st_size
    return st.st_size - row["offset"]


# 切换点记录写下后，会话记录要等下一轮追尾才进 wi_claims：更晚的记录本轮不对账。
EVIDENCE_SETTLE_SECONDS = 600
POINTER_FIELDS = ("schema", "runtime", "session_id", "call_id", "wi", "declared_at")


def evidence_reconciliation(conn, node: str, root, *, now: float | None = None) -> dict[str, int]:
    """对账（只记录，不阻断）：本节点 CC 声明的切换点记录（wi_evidence，本月与上月）与会话指针，不一致的条数。

    - 每条已落定的声明记录按 call_id 核 wi_claims：没有同号主张，或成败、WI、子代理号对不上，记一条。
    - 每个会话（session_id 为 UUID）按声明时刻取最新一次已落定的 ok 主线声明：指针须存在，schema、运行时、
      会话都对，且 call_id、WI 与声明时刻同属它，或同属它之后（宽限期内）的某次 ok 主线声明；否则记一条。
      指针缺失、落后、被改写都在这里显出。
    已落定＝结束超过 EVIDENCE_SETTLE_SECONDS：之前会话记录可能还没追上，指针也可能正在切换。"""
    from pulse_compute_cost import wi_evidence

    root = Path(root)
    now = time.time() if now is None else now
    cutoff = datetime.fromtimestamp(now - EVIDENCE_SETTLE_SECONDS, timezone.utc)
    this = datetime.fromtimestamp(now, timezone.utc)
    months = {this.strftime("%Y-%m"), (this.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")}
    checked = mismatched = 0
    # 会话 → ok 主线声明 [(声明时刻, call_id, wi, ended_at 原文, 已落定)]
    main: dict[str, list[tuple[datetime, str, Any, str, bool]]] = {}

    for month in sorted(months):
        try:
            lines = (root / f"{month}.jsonl").read_bytes().splitlines()
        except FileNotFoundError:
            continue
        for raw in lines:
            try:
                row = json.loads(raw)
                ended = datetime.fromisoformat(row["ended_at"].replace("Z", "+00:00"))
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
            if row.get("runtime") != "cc" or row.get("tool") != "declare" or not isinstance(row.get("call_id"), str) \
                    or not row["call_id"]:
                continue
            settled = ended <= cutoff
            if row.get("ok") is True and row.get("agent_id") == "" and isinstance(row.get("session_id"), str):
                wi = row.get("wi") if isinstance(row.get("wi"), str) else None
                main.setdefault(row["session_id"], []).append((ended, row["call_id"], wi, row["ended_at"], settled))
            if not settled:
                continue
            checked += 1
            found = conn.execute("SELECT status, wi, agent_id FROM wi_claims WHERE node=? AND runtime='cc' AND claim_id=?",
                                 (node, row["call_id"])).fetchone()
            want = "accepted" if row.get("ok") is True else "rejected"
            if found is None or found[0] != want or found[2] != row.get("agent_id") \
                    or (want == "accepted" and found[1] != store.claim_wi(row.get("wi"))):
                mismatched += 1
    for session, calls in sorted(main.items()):
        path = wi_evidence.current_path(root, "cc", session)
        latest = max((call[0] for call in calls if call[4]), default=None)
        if path is None or latest is None:
            continue
        checked += 1
        try:
            pointer = json.loads(path.read_bytes())
        except (OSError, ValueError):
            pointer = None
        current = {(call, wi, at) for ended, call, wi, at, _ in calls if ended >= latest}
        # 字段全须是字符串：类型坏的指针只记该会话一条，不让整轮对账抛错。
        if not isinstance(pointer, dict) or not all(isinstance(pointer.get(key), str) for key in POINTER_FIELDS) \
                or pointer.get("schema") != wi_evidence.CURRENT_SCHEMA \
                or pointer.get("runtime") != "cc" or pointer.get("session_id") != session \
                or (pointer.get("call_id"), pointer.get("wi"), pointer.get("declared_at")) not in current:
            mismatched += 1
    return {"wi_evidence_checked": checked, "wi_evidence_mismatched": mismatched}


def run(node_db, registry, *, deadline_seconds: float = 90, since: str | None = SINCE,
        evidence_root=None) -> dict[str, Any]:
    """一轮追尾。返回 rows_changed、backlog_bytes、backlog_files，另附 files_seen、files_read、diagnostics；
    给了 evidence_root（wi_evidence 的根目录）时另附 evidence_reconciliation 的两项计数。"""
    started = time.monotonic()
    deadline = started + deadline_seconds if deadline_seconds is not None else float("inf")
    registry = load_registry(registry)
    node = registry_node(registry)
    floor = _since_epoch(since)
    with store.single_instance(node_db):
        conn = store.connect(node_db, node=node)
        node = store.meta(conn, "node") or node
        try:
            diagnostics: dict[str, int] = {}
            changed = sum(store.write_rows(conn, workspace_rows(registry, node)
                                           + agy_session_rows(registry, node, diagnostics)).values())
            files = enumerate_sources(registry)
            if floor is not None:
                # 启动记录不受下限约束：累计计数的基线可能在 10 月的文件里
                files = [f for f in files if f[0] == "host" or _mtime(f[1]) >= floor]
            # 启动记录按写入先后读（每个文件是一个 Relay 进程的流，互不交错），累计计数才能按时间取差
            files.sort(key=lambda f: (f[0] != "host", _mtime(f[1]) if f[0] == "host" else 0, str(f[1])))
            # Codex 子代理线程上溯根线程要按会话号找父文件；用全部登记的 Codex 文件（不受时间下限约束）
            shared: dict[str, Any] = {"codex_files": [p for r, p, _ in enumerate_sources(registry) if r == "codex"],
                                      "cron_jobs_path": cron_jobs_path()}
            backlog_bytes = backlog_files = files_read = 0
            for runtime, path, source in files:
                if files_read and time.monotonic() > deadline:   # 每轮至少推进一个文件
                    pending = _pending_bytes(conn, path, current_version(runtime, shared))
                else:
                    ctx = FileContext(node, path, runtime, source, shared, diagnostics, conn)
                    rows, pending, read = process_file(conn, ctx, extractor_for(runtime), deadline)
                    changed += rows
                    files_read += read
                if pending:
                    backlog_bytes += pending
                    backlog_files += 1
            if backlog_bytes == 0:
                changed += sweep_orphans(conn)
            reconciled: dict[str, int] = {}
            if evidence_root is not None:
                try:
                    reconciled = evidence_reconciliation(conn, node, evidence_root)
                except Exception:
                    diagnostics["wi_evidence_reconciliation_failed"] = 1
            conn.execute("BEGIN IMMEDIATE")
            for key, value in (("backlog_bytes", backlog_bytes), ("backlog_files", backlog_files)):
                conn.execute("INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                             (key, str(value)))
            conn.execute("COMMIT")
        finally:
            conn.close()
    return {"rows_changed": changed, "backlog_bytes": backlog_bytes, "backlog_files": backlog_files,
            "files_seen": len(files), "files_read": files_read, "diagnostics": diagnostics, **reconciled,
            "seconds": round(time.monotonic() - started, 3)}


def _mtime(path: Path) -> float:
    try:
        return path.lstat().st_mtime
    except FileNotFoundError:
        return 0.0


def backlog(node_db, registry, *, since: str | None = SINCE) -> dict[str, int]:
    registry = load_registry(registry)
    floor = _since_epoch(since)
    conn = store.connect(node_db, node=registry_node(registry))
    try:
        total = files = 0
        shared: dict[str, Any] = {"cron_jobs_path": cron_jobs_path()}
        for _runtime, path, _source in enumerate_sources(registry):
            if floor is not None and _runtime != "host" and _mtime(path) < floor:
                continue
            pending = _pending_bytes(conn, path, current_version(_runtime, shared))
            if pending:
                total += pending
                files += 1
        return {"backlog_bytes": total, "backlog_files": files}
    finally:
        conn.close()
