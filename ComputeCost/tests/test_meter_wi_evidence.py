"""WI 切换点记录（pulse_wi_evidence/v1）的追尾、上送与来源登记。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pulse_compute_cost import wi_evidence  # noqa: E402
from pulse_compute_cost.receipts import reference  # noqa: E402
from pulse_meter import ship, store, tail  # noqa: E402

SID = "a39b518e-ed0f-48ee-ac72-15590995386a"


def record(**fields):
    row = wi_evidence.record(runtime="cc", session_id=SID, agent_id="", call_id="toolu_1", tool="declare",
                             wi="wi_20261015_418", started_at="2026-12-02T17:03:24.436472Z",
                             ended_at="2026-12-02T17:03:24.446472Z", ok=True)
    return {**row, **fields}


class EvidenceTailTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.root = base / "wi-evidence"
        self.db, self.central_db = base / "n" / "node.sqlite", base / "c" / "central.sqlite"
        self.registry = {"sources": [{"kind": "wi_evidence", "node": "n1", "path": str(self.root)}]}

    def append(self, *rows):
        for row in rows:
            self.assertTrue(wi_evidence.append(row, root=self.root))

    def table(self, path, sql="SELECT runtime, session_ref, agent_id, call_id, tool, wi, started_at, ended_at, ok"
                              " FROM wi_evidence ORDER BY started_at, call_id"):
        conn = sqlite3.connect(path)
        try:
            return conn.execute(sql).fetchall()
        finally:
            conn.close()

    def test_records_are_read_as_written_and_reread_is_idempotent(self):
        """写入方的记录原样进库：会话号成会话引用，时间成 UTC 毫秒串，编号规范化，ok 成 0/1；
        不合格式的行不进库、计入诊断；同一文件重读不产生新变更。"""
        self.append(record(),
                    record(runtime="codex", session_id="01a237af", call_id=None, wi="WI_20261015_418",
                           started_at="2026-12-02T16:56:34.049063Z", ended_at="2026-12-02T16:56:34.049063Z"),
                    record(agent_id="a93fc31f93a89fbe9", call_id="toolu_2", tool="work_item", wi=None, ok=False,
                           started_at="2026-12-02T23:15:11.790674Z", ended_at="2026-12-02T23:16:45.489674Z"))
        with (self.root / "2026-12.jsonl").open("a") as handle:
            handle.write('{"schema":"other"}\nnot json\n' + json.dumps(record(tool="read")) + "\n")
        (self.root / "notes.jsonl").write_text(json.dumps(record(call_id="ignored")) + "\n")
        out = tail.run(self.db, self.registry, since=None)
        self.assertEqual(out["diagnostics"], {"wi_evidence_schema_unknown": 1, "wi_evidence_invalid_json": 1,
                                              "wi_evidence_field_invalid": 1})
        self.assertEqual(self.table(self.db), [
            ("codex", reference("native_session", ["codex", "01a237af"]), "", "", "declare", "wi_20261015_418",
             "2026-12-02T16:56:34.049Z", "2026-12-02T16:56:34.049Z", 1),
            ("cc", reference("native_session", ["cc", SID]), "", "toolu_1", "declare", "wi_20261015_418",
             "2026-12-02T17:03:24.436Z", "2026-12-02T17:03:24.446Z", 1),
            ("cc", reference("native_session", ["cc", SID]), "a93fc31f93a89fbe9", "toolu_2", "work_item", "",
             "2026-12-02T23:15:11.790Z", "2026-12-02T23:16:45.489Z", 0)])
        self.assertEqual(tail.run(self.db, self.registry, since=None)["rows_changed"], 0)
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE file_cursors SET parser_version = 0")
        conn.commit()
        conn.close()
        self.assertEqual(tail.run(self.db, self.registry, since=None)["rows_changed"], 0)

    def test_a_record_with_an_out_of_range_time_is_skipped_and_tailing_goes_on(self):
        """回归：JSON 合法但时间越界（换算到 UTC 溢出、时间戳过大、NaN）的记录记 wi_evidence_field_invalid，
        跳过，后面的行照读，游标读到文件尾。"""
        self.root.mkdir(parents=True)
        bad = [record(started_at="0001-01-01T00:00:00+01:00"), record(ended_at="9999-12-31T23:59:59-01:00"),
               record(started_at=1e20), record(started_at=float("nan"))]
        (self.root / "2026-12.jsonl").write_text("".join(json.dumps(r) + "\n" for r in bad + [record()]))
        out = tail.run(self.db, self.registry, since=None)
        self.assertEqual(out["diagnostics"], {"wi_evidence_field_invalid": 4})
        self.assertEqual((out["backlog_bytes"], [r[3] for r in self.table(self.db)]), (0, ["toolu_1"]))

    def test_records_ship_to_the_central_database_and_retract(self):
        """记录随节点批次上送；来源文件里消失的行由墓碑在汇总库删掉。"""
        self.append(record(), record(call_id="toolu_2", wi="wi_20261015_419"))
        tail.run(self.db, self.registry, since=None)
        ship.apply_local(self.db, self.central_db)
        self.assertEqual([r[3] for r in self.table(self.central_db)], ["toolu_1", "toolu_2"])
        path = self.root / "2026-12.jsonl"
        path.write_text(path.read_text().splitlines(keepends=True)[1])        # 文件被改写：只剩第二行
        tail.run(self.db, self.registry, since=None)
        ship.apply_local(self.db, self.central_db)
        self.assertEqual([r[3] for r in self.table(self.central_db)], ["toolu_2"])

    def test_action_and_request_id_are_read_when_present_and_old_records_still_read(self):
        """hook 记录的 action、request_id 进库并随批上送；旧 hook 与声明服务的记录没有这两项，照收，两列记空串；
        类型不对的行计入诊断。旧版汇总库（wi_evidence 没有这两列）打开即补列；只认 v3 批的旧节点上送的
        记录两列记空串。"""
        joined = record(call_id="toolu_2", tool="work_item", action="execute", request_id="req.1")
        self.append(record(), joined, record(call_id="toolu_3", tool="work_item", action="inspect", request_id=None))
        with (self.root / "2026-12.jsonl").open("a") as handle:
            handle.write(json.dumps(record(call_id="bad", action=1)) + "\n")
            handle.write(json.dumps(record(call_id="bad2", request_id=["x"])) + "\n")
        # 旧版汇总库：先按旧表结构建好
        self.central_db.parent.mkdir(parents=True)
        old = sqlite3.connect(self.central_db)
        old.execute("CREATE TABLE wi_evidence(node TEXT NOT NULL, runtime TEXT NOT NULL, record_id TEXT NOT NULL,"
                    " session_ref TEXT NOT NULL, agent_id TEXT NOT NULL DEFAULT '', call_id TEXT NOT NULL DEFAULT '',"
                    " tool TEXT NOT NULL, wi TEXT NOT NULL DEFAULT '', started_at TEXT NOT NULL, ended_at TEXT NOT NULL,"
                    " ok INTEGER NOT NULL, change_seq INTEGER NOT NULL, PRIMARY KEY(node, runtime, record_id))")
        old.commit()
        old.close()
        out = tail.run(self.db, self.registry, since=None)
        self.assertEqual(out["diagnostics"], {"wi_evidence_field_invalid": 2})
        ship.apply_local(self.db, self.central_db)
        sql = "SELECT call_id, action, request_id FROM wi_evidence ORDER BY call_id"
        expected = [("toolu_1", "", ""), ("toolu_2", "execute", "req.1"), ("toolu_3", "inspect", "")]
        self.assertEqual(self.table(self.db, sql), expected)
        self.assertEqual(self.table(self.central_db, sql), expected)
        # 只认 v3 批的旧节点：同一行不带这两列
        import gzip
        head = {"schema": "pulse_meter_batch/v3", "peer": "n1", "db_epoch": "e", "pending_rows": 0}
        row = {"t": "wi_evidence", "node": "n1", "runtime": "cc", "record_id": "old", "session_ref": "r",
               "agent_id": "", "call_id": "toolu_0", "tool": "work_item", "wi": "", "started_at": "2026-12-02T00:00:00.000Z",
               "ended_at": "2026-12-02T00:00:00.000Z", "ok": 1, "change_seq": 99,
               "action": "execute", "request_id": "ignored"}
        data = gzip.compress(("\n".join(json.dumps(r) for r in (head, row)) + "\n").encode())
        ship.receive(self.central_db, data, peer="n1", allowed_peers={"n1"})
        self.assertEqual(self.table(self.central_db, sql)[0], ("toolu_0", "", ""))

    def test_start_known_is_carried_to_the_central_database_and_old_rows_read_as_unknown(self):
        """回归（PR #2006 审核第 2 轮 P1）：hook 记下的 start_known 进库（真记 1，假或没有记 0）并随 v5 批上送；
        类型不对的行计入诊断。旧版汇总库（wi_evidence 没有这一列）打开即补列、旧行记 0；v4 批的旧节点上送的行记 0；
        v5 批里 start_known 不是 0/1 的整批拒收。旧版抽取器读过、记成 0 的行在解析版本升级后重读补上。"""
        at = "2026-12-02T17:03:24.436472Z"
        self.append(record(call_id="zero", tool="work_item", action="inspect", started_at=at, ended_at=at,
                           start_known=True),
                    record(call_id="missing", tool="work_item", action="inspect", started_at=at, ended_at=at,
                           start_known=False),
                    record(call_id="legacy", tool="work_item", action="inspect", started_at=at, ended_at=at))
        with (self.root / "2026-12.jsonl").open("a") as handle:
            handle.write(json.dumps(record(call_id="bad", start_known=1)) + "\n")
        self.central_db.parent.mkdir(parents=True)
        old = sqlite3.connect(self.central_db)
        old.execute("CREATE TABLE wi_evidence(node TEXT NOT NULL, runtime TEXT NOT NULL, record_id TEXT NOT NULL,"
                    " session_ref TEXT NOT NULL, agent_id TEXT NOT NULL DEFAULT '', call_id TEXT NOT NULL DEFAULT '',"
                    " tool TEXT NOT NULL, wi TEXT NOT NULL DEFAULT '', started_at TEXT NOT NULL, ended_at TEXT NOT NULL,"
                    " ok INTEGER NOT NULL, change_seq INTEGER NOT NULL, action TEXT NOT NULL DEFAULT '',"
                    " request_id TEXT NOT NULL DEFAULT '', PRIMARY KEY(node, runtime, record_id))")
        old.execute("INSERT INTO wi_evidence VALUES('n1', 'cc', 'before', 'r', '', 'before', 'work_item', '',"
                    " '2026-12-01T00:00:00.000Z', '2026-12-01T00:00:00.000Z', 1, 1, 'inspect', '')")
        old.commit()
        old.close()
        out = tail.run(self.db, self.registry, since=None)
        self.assertEqual(out["diagnostics"], {"wi_evidence_field_invalid": 1})
        ship.apply_local(self.db, self.central_db)
        sql = "SELECT call_id, start_known FROM wi_evidence ORDER BY call_id"
        expected = [("legacy", 0), ("missing", 0), ("zero", 1)]
        self.assertEqual(self.table(self.db, sql), expected)
        self.assertEqual(self.table(self.central_db, sql), [("before", 0)] + expected)
        import gzip

        def batch(schema, **fields):
            head = {"schema": schema, "peer": "n1", "db_epoch": "e", "pending_rows": 0}
            row = {"t": "wi_evidence", "node": "n1", "runtime": "cc", "record_id": schema, "session_ref": "r",
                   "agent_id": "", "call_id": schema, "tool": "work_item", "wi": "",
                   "started_at": "2026-12-02T00:00:00.000Z", "ended_at": "2026-12-02T00:00:00.000Z", "ok": 1,
                   "change_seq": 99, "action": "inspect", "request_id": "", **fields}
            return gzip.compress(("\n".join(json.dumps(r) for r in (head, row)) + "\n").encode())
        ship.receive(self.central_db, batch("pulse_meter_batch/v4", start_known=1), peer="n1", allowed_peers={"n1"})
        ship.receive(self.central_db, batch(ship.BATCH_SCHEMA, start_known=1), peer="n1", allowed_peers={"n1"})
        with self.assertRaises(ship.ShipError):
            ship.receive(self.central_db, batch(ship.BATCH_SCHEMA, call_id="bad", record_id="bad", start_known=True),
                         peer="n1", allowed_peers={"n1"})
        found = dict(self.table(self.central_db, sql))
        self.assertEqual((found["pulse_meter_batch/v4"], found[ship.BATCH_SCHEMA], "bad" in found), (0, 1, False))
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE wi_evidence SET start_known = 0")
        conn.execute("UPDATE file_cursors SET parser_version = 3")
        conn.commit()
        conn.close()
        self.assertEqual(tail.run(self.db, self.registry, since=None)["rows_changed"], 1)
        self.assertEqual(self.table(self.db, sql), expected)

    def test_an_old_format_resend_never_downgrades_fields_already_recorded_for_the_same_row(self):
        """回归（PR #2006 审核第 3 轮 P1 同类）：同一主键是同一来源行。新格式已入库后，回滚的节点按旧格式重发同一行
        （v4 批没有 start_known，v3 批没有 action、request_id），旧格式补的 0 与空串不覆盖已记下的 1 与非空值；
        同一行首次由旧格式进库时照记 0 与空串，之后新格式到来再补上。"""
        import gzip
        self.central_db.parent.mkdir(parents=True)

        def send(schema, record_id, **fields):
            head = {"schema": schema, "peer": "n1", "db_epoch": "e", "pending_rows": 0}
            row = {"t": "wi_evidence", "node": "n1", "runtime": "cc", "record_id": record_id, "session_ref": "r",
                   "agent_id": "", "call_id": record_id, "tool": "work_item", "wi": "",
                   "started_at": "2026-12-02T00:00:00.000Z", "ended_at": "2026-12-02T00:00:00.000Z", "ok": 1,
                   "change_seq": 1, **fields}
            data = gzip.compress(("\n".join(json.dumps(r) for r in (head, row)) + "\n").encode())
            return ship.receive(self.central_db, data, peer="n1", allowed_peers={"n1"})["applied"]
        full = {"action": "execute", "request_id": "req.1", "start_known": 1}
        self.assertEqual(send(ship.BATCH_SCHEMA, "new_first", **full), {"wi_evidence": 1})
        self.assertEqual(send("pulse_meter_batch/v4", "new_first", action="execute", request_id="req.1"),
                         {"wi_evidence": 0})
        self.assertEqual(send("pulse_meter_batch/v3", "new_first", **full), {"wi_evidence": 0})
        send("pulse_meter_batch/v3", "old_first", **full)
        sql = "SELECT call_id, action, request_id, start_known FROM wi_evidence ORDER BY call_id"
        self.assertEqual(self.table(self.central_db, sql), [("new_first", "execute", "req.1", 1),
                                                            ("old_first", "", "", 0)])
        send(ship.BATCH_SCHEMA, "old_first", **full)
        self.assertEqual(self.table(self.central_db, sql)[1], ("old_first", "execute", "req.1", 1))

    def test_a_parser_upgrade_fills_the_new_fields_of_records_already_read(self):
        """旧抽取器读过的行（两列为空串）在解析版本升级后重读补上，change_seq 前进以便上送。"""
        self.append(record(call_id="toolu_2", tool="work_item", action="execute", request_id="req.1"))
        tail.run(self.db, self.registry, since=None)
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE wi_evidence SET action = '', request_id = ''")
        conn.execute("UPDATE file_cursors SET parser_version = 1")
        conn.commit()
        conn.close()
        self.assertEqual(tail.run(self.db, self.registry, since=None)["rows_changed"], 1)
        self.assertEqual(self.table(self.db, "SELECT action, request_id FROM wi_evidence"), [("execute", "req.1")])

    def test_registry_files_gain_the_evidence_directory_beside_them(self):
        """从文件读来源登记时补上同目录下的 wi-evidence/（生产上即写入方的目录；旧采集器只认既有来源种类，
        不写进 sources.json）；登记里已有 wi_evidence 来源的以登记为准，直接传入的登记原样使用。"""
        path = Path(self.tmp.name) / "sources.json"
        cc = {"id": "cc", "kind": "cc", "node": "n1", "path": "/p"}
        path.write_text(json.dumps({"sources": [cc]}))
        loaded = tail.load_registry(path)
        self.assertEqual(loaded["sources"], [cc, {"id": "wi-evidence", "kind": "wi_evidence",
                                                  "path": str(self.root)}])
        self.assertEqual(wi_evidence.default_root().parent.name, "compute-cost")
        self.assertEqual(tail.registry_node(loaded), "n1")
        path.write_text(json.dumps(self.registry))
        self.assertEqual(tail.load_registry(path), self.registry)
        self.assertIs(tail.load_registry(self.registry), self.registry)
        self.append(record())
        self.assertEqual([(r, p.name) for r, p, _ in tail.enumerate_sources(loaded)],
                         [("wi_evidence", "2026-12.jsonl")])

    def test_a_line_that_cannot_be_encoded_is_counted_and_the_round_reads_on(self):
        """回归（P1，#1972 第 1 轮）：json.loads 收得下、却编不成 UTF-8 的孤立代理项（会话号、WI、调用号里的
        \\ud800）按字段不合计入诊断，同一轮里其后的有效记录照常进库，重跑不再卡住。"""
        self.root.mkdir(parents=True)
        good = json.dumps(record(call_id="toolu_after"))
        bad = [json.dumps(record(**{field: "x"})).replace('"x"', '"\\ud800"')
               for field in ("session_id", "wi", "call_id")]
        (self.root / "2026-12.jsonl").write_text("\n".join(bad + [good]) + "\n")
        out = tail.run(self.db, self.registry, since=None)
        self.assertEqual(out["diagnostics"], {"wi_evidence_field_invalid": 3})
        self.assertEqual(out["backlog_bytes"], 0)
        self.assertEqual(self.table(self.db, "SELECT call_id FROM wi_evidence"), [("toolu_after",)])
        self.assertEqual(tail.run(self.db, self.registry, since=None)["rows_changed"], 0)


class AgySessionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.brain = self.base / "home" / ".gemini/antigravity-cli/brain"
        for name in ("18fa6fab-87e5-43a5-97bc-6da2f575652e", "58eedafd-e6ac-41d7-95c7-b21eabbdb774", "bad name"):
            (self.brain / name).mkdir(parents=True)
        (self.brain / "file-not-dir").write_text("")
        (self.brain / "linked").symlink_to(self.brain / "58eedafd-e6ac-41d7-95c7-b21eabbdb774")

    def test_conversation_directories_become_native_session_ids_and_ship(self):
        """agy 来源下每个对话目录记一行原生会话号（目录名，引用与 Host 用量的会话引用相同）；名字不合、
        文件、链接不收。重跑不产生新变更，随批次上送。"""
        registry = {"sources": [{"kind": "agy", "node": "n1", "path": str(self.brain)}]}
        db, central_db = self.base / "n" / "node.sqlite", self.base / "c" / "central.sqlite"
        tail.run(db, registry, since=None)
        self.assertEqual(tail.run(db, registry, since=None)["rows_changed"], 0)
        ship.apply_local(db, central_db)
        conn = sqlite3.connect(central_db)
        got = conn.execute("SELECT node, runtime, session_ref, session_id FROM native_sessions ORDER BY session_id").fetchall()
        conn.close()
        self.assertEqual(got, [("n1", "agy", reference("native_session", ["agy", s]), s)
                               for s in ("18fa6fab-87e5-43a5-97bc-6da2f575652e", "58eedafd-e6ac-41d7-95c7-b21eabbdb774")])

    def test_a_directory_name_that_is_not_utf8_is_not_collected(self):
        """目录名不是 UTF-8（Linux 上 scandir 给出 surrogateescape 名）时不收。macOS 等卷拒绝建这种名字，
        所以用 scandir 条目模拟，各平台都跑。"""
        real = os.scandir

        class Raw:
            name = os.fsdecode(b"\xff-not-utf8")

            def is_dir(self, follow_symlinks=True):
                return True

        def scandir(path="."):
            return list(real(path)) + ([Raw()] if Path(path) == self.brain else [])
        with patch.object(tail.os, "scandir", scandir):
            notes = {}
            rows = tail.agy_session_rows({"sources": [{"kind": "agy", "path": str(self.brain)}]}, "n1", notes)
        self.assertEqual(notes, {})
        self.assertEqual(sorted(r["session_id"] for _, r in rows),
                         ["18fa6fab-87e5-43a5-97bc-6da2f575652e", "58eedafd-e6ac-41d7-95c7-b21eabbdb774"])

    def test_only_the_accounts_own_registry_gains_its_agy_directory(self):
        """本账户自己的 sources.json 才补上本账户的 agy 对话目录；别处的登记文件（测试、旧副本）不补，
        已登记 agy 来源的以登记为准。"""
        home = self.base / "home"
        own = home / ".local/state/pulse/compute-cost/sources.json"
        own.parent.mkdir(parents=True)
        own.write_text(json.dumps({"sources": []}))
        elsewhere = self.base / "sources.json"
        elsewhere.write_text(json.dumps({"sources": []}))
        with patch.object(store, "home", return_value=home):
            kinds = [(s["kind"], s["path"]) for s in tail.load_registry(own)["sources"]]
            self.assertEqual(kinds, [("wi_evidence", str(own.parent / "wi-evidence")), ("agy", str(self.brain))])
            self.assertEqual([s["kind"] for s in tail.load_registry(elsewhere)["sources"]], ["wi_evidence"])
            own.write_text(json.dumps({"sources": [{"kind": "agy", "path": "/registered"}]}))
            self.assertEqual([s.get("path") for s in tail.load_registry(own)["sources"] if s["kind"] == "agy"],
                             ["/registered"])

    def _run_with_evidence(self, *agy_roots):
        """一个 agy 来源（可多个根）加一个切换点记录来源跑一轮；返回本轮结果与进库的记录、原生会话号。"""
        evidence = self.base / "wi-evidence"
        self.assertTrue(wi_evidence.append(record(), root=evidence))
        registry = {"sources": [{"kind": "agy", "node": "n1", "paths": [str(r) for r in agy_roots]},
                                {"kind": "wi_evidence", "node": "n1", "path": str(evidence)}]}
        db = self.base / "n" / "node.sqlite"
        out = tail.run(db, registry, since=None)
        conn = sqlite3.connect(db)
        try:
            calls = [r[0] for r in conn.execute("SELECT call_id FROM wi_evidence")]
            sessions = [r[0] for r in conn.execute("SELECT session_id FROM native_sessions ORDER BY session_id")]
        finally:
            conn.close()
        return out, calls, sessions

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root reads any directory")
    def test_an_unreadable_agy_directory_is_a_gap_not_a_failed_round(self):
        """回归（P1，第 2 轮）：agy 对话目录的根读不了（无权限）时记诊断、跳过，其他 agy 根与切换点记录照常进库。"""
        locked = self.base / "locked"
        (locked / "0aa1b2c3-87e5-43a5-97bc-6da2f575652e").mkdir(parents=True)
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o700)
        out, calls, sessions = self._run_with_evidence(locked, self.brain)
        self.assertEqual(out["diagnostics"], {"agy_sessions_unreadable": 1})
        self.assertEqual(calls, ["toolu_1"])
        self.assertEqual(sessions, ["18fa6fab-87e5-43a5-97bc-6da2f575652e", "58eedafd-e6ac-41d7-95c7-b21eabbdb774"])

    def test_a_conversation_removed_during_the_scan_is_a_gap_not_a_failed_round(self):
        """回归（P1，第 2 轮）：扫描中条目被删、查条目报 OSError 时记诊断、跳过该条目，其余照常。"""
        real = os.scandir

        class Gone:
            name = "58eedafd-e6ac-41d7-95c7-b21eabbdb774"

            def is_dir(self, follow_symlinks=True):
                raise FileNotFoundError(self.name)

        def scandir(path="."):
            if Path(path) != self.brain:
                return real(path)
            return [e for e in real(path) if e.name != Gone.name] + [Gone()]
        with patch.object(tail.os, "scandir", scandir):
            out, calls, sessions = self._run_with_evidence(self.brain)
        self.assertEqual(out["diagnostics"], {"agy_sessions_unreadable": 1})
        self.assertEqual(calls, ["toolu_1"])
        self.assertEqual(sessions, ["18fa6fab-87e5-43a5-97bc-6da2f575652e"])

    def test_registered_workspace_strings_that_cannot_be_stored_are_skipped(self):
        """同类：登记里编不成 UTF-8 的工作区根或 Agent 不写库，其余照收。"""
        registry = {"sources": [{"workspace_actors": [{"workspace_root": "/w/\ud800", "agent": "a"},
                                                      {"workspace_root": "/w/ok", "agent": "b\ud800"},
                                                      {"workspace_root": "/w/ok", "agent": "c"}]}]}
        self.assertEqual(tail.workspace_rows(registry, "n1"),
                         [("workspaces", {"node": "n1", "workspace_root": "/w/ok", "agent": "c"})])


if __name__ == "__main__":
    unittest.main()
