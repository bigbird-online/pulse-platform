"""Codex notify 里的父会话记录入口：只改 config.toml 的 notify 一项，原有程序接在后面照常运行。"""

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


install = load("notify_install", ROOT / "Stats/request_purpose.py")
COMPUTER_USE = ["/Users/owner/.codex/computer-use/Codex Computer Use.app/Contents/MacOS/SkyComputerUseClient",
                "turn-ended"]


class NotifyInstallationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.revision = "a" * 40
        self.runtime = self.home / ".local/share/pulse/stats/releases" / self.revision
        self.python = self.home / ".local/share/coevolution/python-env/bin/python"
        self.python.parent.mkdir(parents=True)
        self.python.write_text("fixture")
        inventory = {}
        for name in (install.NOTIFY_SCRIPT, "ComputeCost/pulse_compute_cost/session_parent.py"):
            path = self.runtime / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((ROOT / name).read_bytes())
            inventory[name] = hashlib.sha256(path.read_bytes()).hexdigest()
        (self.runtime / ".stats-files.json").write_text(json.dumps(inventory))
        (self.runtime / ".stats-source-revision").write_text(self.revision)
        self.selector = self.home / ".local/share/pulse/stats/current"
        self.selector.symlink_to(self.runtime)
        self.config = self.home / ".codex/config.toml"
        self.config.parent.mkdir()
        self.running = []                                        # 本账户在跑的 Codex（桩）：默认没有
        stub = patch.object(install, "_codex_pids", lambda: list(self.running))
        stub.start()
        self.addCleanup(stub.stop)
        self.entry = self.home / install.NOTIFY_ENTRY
        self.head = [str(self.python), "-I", "-B", str(self.entry)]

    def write(self, raw: bytes):
        self.config.write_bytes(raw)
        return raw

    def apply(self):
        return install.install_notify(self.home, self.runtime, self.python, self.revision,
                                      expected_config_sha256=hashlib.sha256(self.config.read_bytes()).hexdigest())

    def remove(self):
        return install.uninstall_notify(self.home, self.python,
                                        expected_config_sha256=hashlib.sha256(self.config.read_bytes()).hexdigest())

    def test_without_a_previous_program_the_recorder_is_the_notify_program(self):
        original = self.write(b'# keep\nmodel = "m"\n\n[mcp_servers.other]\ncommand = "x"\n')
        result = self.apply()
        self.assertTrue(result["changed"])
        after = self.config.read_bytes()
        self.assertEqual(tomllib.loads(after.decode())["notify"], self.head)
        self.assertTrue(after.endswith(original))
        self.assertNotIn(self.revision.encode(), after)          # 固定入口，换版、回退都不用重装
        self.assertEqual(self.entry.read_bytes(), (ROOT / install.NOTIFY_SCRIPT).read_bytes())
        self.assertFalse(self.apply()["changed"])                # 幂等
        self.remove()
        self.assertEqual(self.config.read_bytes(), original)
        self.assertTrue(self.entry.is_file())                    # 卸载前启动的 Codex 还在用它

    def test_a_previous_program_keeps_running_after_the_recorder(self):
        line = ('notify = ' + json.dumps(COMPUTER_USE) + '\n').encode()
        original = self.write(b'model = "m"\n' + line + b'[tui]\nx = 1\n')
        self.apply()
        parsed = tomllib.loads(self.config.read_text())
        self.assertEqual(parsed["notify"], [*self.head, "--then", *COMPUTER_USE])
        self.assertEqual({k: v for k, v in parsed.items() if k != "notify"}, {"model": "m", "tui": {"x": 1}})
        self.assertFalse(self.apply()["changed"])
        self.remove()
        self.assertEqual(self.config.read_bytes(), original)

    def test_reviewed_bytes_and_unusual_settings_are_never_overwritten(self):
        self.write(b'model = "m"\n')
        with self.assertRaisesRegex(ValueError, "changed after review"):
            install.install_notify(self.home, self.runtime, self.python, self.revision,
                                   expected_config_sha256="0" * 64)
        for raw, message in ((b'notify = [\n  "a",\n  "b",\n]\n', "single-line"),
                             (b'notify = "one-string"\n', "program list"),
                             (b'notify = []\n', "program list")):
            before = self.write(raw)
            with self.assertRaisesRegex(ValueError, message):
                self.apply()
            self.assertEqual(self.config.read_bytes(), before)
        other = [str(self.python), "-B", str(self.home / "elsewhere" / install.NOTIFY_SCRIPT)]
        before = self.write(('notify = ' + json.dumps(other) + '\n').encode())
        with self.assertRaisesRegex(ValueError, "configured differently"):
            self.apply()
        with self.assertRaisesRegex(ValueError, "not configured here"):
            self.remove()
        self.assertEqual(self.config.read_bytes(), before)

    def test_only_the_selected_intact_release_is_installed(self):
        self.write(b'model = "m"\n')
        original = (self.runtime / install.NOTIFY_SCRIPT).read_bytes()
        (self.runtime / install.NOTIFY_SCRIPT).write_text("changed")
        with self.assertRaisesRegex(ValueError, "integrity differs"):
            self.apply()
        (self.runtime / install.NOTIFY_SCRIPT).write_bytes(original)
        self.selector.unlink()
        self.selector.symlink_to(self.home)
        with self.assertRaisesRegex(ValueError, "selected runtime"):
            self.apply()
        self.assertEqual(self.config.read_bytes(), b'model = "m"\n')


    def run_entry(self, *args):
        """像 Codex 那样运行装好的固定入口（-I：不带脚本目录与用户 site），本轮 JSON 追加在末尾。"""
        return subprocess.run([sys.executable, "-I", "-B", str(self.entry), *args], capture_output=True, text=True,
                              timeout=30, env={k: v for k, v in os.environ.items()
                                               if k not in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID")})

    def test_a_stats_rollback_still_hands_every_turn_to_the_previous_program(self):
        """回归：Stats 回退到没有记录器的版本（或记录器坏了、选择器没了）后，运行中的 Codex 仍按启动时的参数调用
        固定入口：入口还在，原有程序照常收到同一个 JSON，退出码为 0。"""
        line = ('notify = ' + json.dumps(COMPUTER_USE) + '\n').encode()
        self.write(b'model = "m"\n' + line)
        self.apply()
        out = self.home / "chained.json"
        program = self.home / "previous.py"
        program.write_text("import json, sys\n"
                           f"open({str(out)!r}, 'w').write(json.dumps(sys.argv[1:]))\n")
        body = json.dumps({"type": "agent-turn-complete", "thread-id": "01a240b0-e49a-7900-980f-4ad0487dfef1"})
        old = self.home / ".local/share/pulse/stats/releases" / ("b" * 40)
        (old / "ComputeCost/pulse_compute_cost").mkdir(parents=True)
        (old / "ComputeCost/pulse_compute_cost/__init__.py").write_text("")
        broken = self.home / ".local/share/pulse/stats/releases" / ("c" * 40)
        (broken / "ComputeCost/pulse_compute_cost").mkdir(parents=True)
        (broken / "ComputeCost/pulse_compute_cost/__init__.py").write_text("")
        (broken / "ComputeCost/pulse_compute_cost/session_parent.py").write_text("raise SystemExit(2)\n")
        for name, target in (("pre-recorder release", old), ("broken recorder", broken), ("no selection", None)):
            with self.subTest(name):
                self.selector.unlink(missing_ok=True)
                if target is not None:
                    self.selector.symlink_to(target)
                out.unlink(missing_ok=True)
                result = self.run_entry("--then", sys.executable, str(program), "turn-ended", body)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(out.read_text()), ["turn-ended", body])

    def two_writers(self):
        """审核者的两个写者：先把 model 从 old 改成 new，再只改 tui.x，各自整份原子写回。"""
        self.write(b'model = "new"\n[tui]\nx = 1\n')
        self.write(b'model = "new"\n[tui]\nx = 2\n')

    def test_a_running_codex_refuses_and_every_write_stays(self):
        """回归：Codex 在跑（两个写者在我们读过之后各写一次）：拒绝、提示重试，不写，两处改动都在；入口文件已就位。"""
        original = self.write(b'model = "old"\n[tui]\nx = 1\n')

        def running():
            self.two_writers()
            return [4242]
        with patch.object(install, "_codex_pids", running), self.assertRaisesRegex(RuntimeError, "retry"):
            install.install_notify(self.home, self.runtime, self.python, self.revision,
                                   expected_config_sha256=hashlib.sha256(original).hexdigest())
        self.assertEqual(tomllib.loads(self.config.read_text()), {"model": "new", "tui": {"x": 2}})

    def test_with_codex_idle_the_install_keeps_earlier_writes(self):
        """同样两次写入发生在审核之前、Codex 已退出：一次写入成功，两处改动都在。"""
        self.write(b'model = "old"\n[tui]\nx = 1\n')
        self.two_writers()
        result = self.apply()
        self.assertTrue(result["changed"])
        self.assertEqual(tomllib.loads(self.config.read_text()), {"notify": self.head, "model": "new", "tui": {"x": 2}})
        self.assertEqual(result["configuration_sha256"], hashlib.sha256(self.config.read_bytes()).hexdigest())

    def test_a_codex_that_starts_during_the_write_is_reported_not_repaired(self):
        original = self.write(b'model = "m"\n')
        calls = []

        def starting():
            calls.append(1)
            return [] if len(calls) == 1 else [4242]
        with patch.object(install, "_codex_pids", starting):
            result = install.install_notify(self.home, self.runtime, self.python, self.revision,
                                            expected_config_sha256=hashlib.sha256(original).hexdigest())
        self.assertEqual((len(calls), result["changed"], result["codex_started_during_install"]), (2, True, [4242]))
        self.assertEqual(tomllib.loads(self.config.read_text())["notify"], self.head)   # 写了一次，不再改

    def leftovers(self):
        return sorted(p.name for p in self.config.parent.iterdir() if p.name != "config.toml")

    def during_hold(self, action):
        """在认领（改名移走）与发布（link）之间执行 action：_publish_claimed 里对认领字节的那次编辑。"""
        real, calls = install._notify_edit, []

        def edit(raw, decide):
            calls.append(1)
            if len(calls) == 2:
                action()
            return real(raw, decide)
        return patch.object(install, "_notify_edit", edit)

    def test_a_writer_during_the_hold_keeps_its_file_and_the_install_fails(self):
        """回归：认领期间另一个写者新建了 config.toml：发布用的 link 不覆盖，它的文件留着，安装报失败，
        认领的副本与临时文件都删掉。"""
        original = self.write(b'model = "old"\n[tui]\nx = 1\n')
        self.assertFalse(self.config.with_name("config.toml.pulse-install-%d" % os.getpid()).exists())
        with self.during_hold(lambda: self.config.write_bytes(b'model = "new"\n')), \
                self.assertRaisesRegex(RuntimeError, "its file is kept"):
            install.install_notify(self.home, self.runtime, self.python, self.revision,
                                   expected_config_sha256=hashlib.sha256(original).hexdigest())
        self.assertEqual(self.config.read_bytes(), b'model = "new"\n')
        self.assertEqual(self.leftovers(), [])

    def test_two_writers_just_before_the_claim_both_survive(self):
        """回归（第 3 轮审核）：两个写者在最后一次检查之后、认领之前各写一次：认领到的正是它们的文件，
        notify 改在它上面，两处改动都在。"""
        original = self.write(b'model = "old"\n[tui]\nx = 1\n')

        calls = []

        def idle_then_writers():
            if not calls:
                self.two_writers()
            calls.append(1)
            return []
        with patch.object(install, "_codex_pids", idle_then_writers):
            result = install.install_notify(self.home, self.runtime, self.python, self.revision,
                                            expected_config_sha256=hashlib.sha256(original).hexdigest())
        self.assertTrue(result["changed"])
        self.assertEqual(tomllib.loads(self.config.read_text()), {"notify": self.head, "model": "new", "tui": {"x": 2}})
        self.assertEqual(self.leftovers(), [])

    def test_a_claim_that_differs_from_review_is_put_back(self):
        """认领到的 notify 与审过的不同：原样放回（不覆盖），报错，不留认领副本。"""
        original = self.write(b'model = "m"\n')
        theirs = b'notify = ["other"]\nmodel = "m"\n'

        def idle_then_writer():
            self.write(theirs)
            return []
        with patch.object(install, "_codex_pids", idle_then_writer), \
                self.assertRaisesRegex(ValueError, "changed after review"):
            install.install_notify(self.home, self.runtime, self.python, self.revision,
                                   expected_config_sha256=hashlib.sha256(original).hexdigest())
        self.assertEqual(self.config.read_bytes(), theirs)
        self.assertEqual(self.leftovers(), [])

    def test_a_failed_claim_never_overwrites_a_newer_file(self):
        """认领期间出错、又有写者新建了 config.toml：不覆盖它，认领的副本留在认领路径，错误里写明路径。"""
        original = self.write(b'model = "m"\n')
        held = self.config.with_name("config.toml.pulse-install-%d" % os.getpid())

        def writer_then_failure():
            self.config.write_bytes(b'model = "new"\n')
            raise ValueError("boom")
        with self.during_hold(writer_then_failure), self.assertRaisesRegex(RuntimeError, str(held)):
            install.install_notify(self.home, self.runtime, self.python, self.revision,
                                   expected_config_sha256=hashlib.sha256(original).hexdigest())
        self.assertEqual((self.config.read_bytes(), held.read_bytes()), (b'model = "new"\n', original))
        self.assertEqual(self.leftovers(), [held.name])

    def test_an_equal_value_with_other_spacing_and_a_comment_is_untouched(self):
        """回归：notify 的值已对、只是空白不同又带行内注释：按解析出的值判已装好，原字节不动，不看摘要、不查进程。"""
        spaced = "notify=[ " + " , ".join(json.dumps(item) for item in [*self.head, "--then", *COMPUTER_USE]) + " ]"
        before = self.write(('model = "m"\n' + spaced + '   # recorder first\n[tui]\nx = 1\n').encode())

        def never():
            raise AssertionError("Codex need not be checked")
        with patch.object(install, "_codex_pids", never):
            result = install.install_notify(self.home, self.runtime, self.python, self.revision,
                                            expected_config_sha256="0" * 64)
        self.assertFalse(result["changed"])
        self.assertEqual(self.config.read_bytes(), before)

    def test_already_installed_is_left_alone_even_while_codex_runs(self):
        """已装好（notify 指向固定入口、原程序接在后面）：不看审核摘要、不查 Codex、不写。"""
        line = ('notify = ' + json.dumps([*self.head, "--then", *COMPUTER_USE]) + '\n').encode()
        before = self.write(b'model = "m"\n' + line)
        mtime = self.config.stat().st_mtime_ns

        def never():
            raise AssertionError("Codex need not be checked")
        with patch.object(install, "_codex_pids", never):
            result = install.install_notify(self.home, self.runtime, self.python, self.revision,
                                            expected_config_sha256="0" * 64)
        self.assertFalse(result["changed"])
        self.assertEqual((self.config.read_bytes(), self.config.stat().st_mtime_ns), (before, mtime))

    def sky_wrapped(self, inner):
        """Computer Use 重写后的 notify：自己在前，原值整串作 `--previous-notify` 的 JSON 数组。"""
        return [*COMPUTER_USE, "--previous-notify", json.dumps(inner)]

    def test_a_recorder_wrapped_by_computer_use_counts_as_installed(self):
        """回归（wi_20261127_089 审计 A2，ownermac）：Computer Use 把 `[记录器, --then, Sky, turn-ended]` 包进自己的
        `--previous-notify`，每轮转交给它，记录器照常运行：算已装上，不再包一层。原值里记录器之后又接 Sky，
        Sky 每轮跑两次：安装去掉里面那一次，外层照常转交记录器；卸载换回 Sky 本身。"""
        wrapped = self.sky_wrapped([*self.head, "--then", *COMPUTER_USE])
        original = self.write(b'model = "m"\n' + ('notify = ' + json.dumps(wrapped) + '\n').encode())
        result = self.apply()
        self.assertTrue(result["changed"])
        once = self.sky_wrapped(self.head)
        self.assertEqual(tomllib.loads(self.config.read_text())["notify"], once)
        self.assertFalse(self.apply()["changed"])                # 幂等：不重装、不再包
        self.remove()
        self.assertEqual(tomllib.loads(self.config.read_text())["notify"], COMPUTER_USE)
        self.assertNotEqual(self.config.read_bytes(), original)

    def test_a_wrapped_recorder_before_another_program_is_left_alone(self):
        """包在里面的记录器之后接的不是外层程序：已装好，原样不动；卸载把里面换回那个程序。"""
        other = ["/usr/local/bin/other-notify", "--flag"]
        wrapped = self.sky_wrapped([*self.head, "--then", *other])
        before = self.write(('notify = ' + json.dumps(wrapped) + '\n').encode())
        self.assertFalse(self.apply()["changed"])
        self.assertEqual(self.config.read_bytes(), before)
        self.remove()
        self.assertEqual(tomllib.loads(self.config.read_text())["notify"], self.sky_wrapped(other))
        stranger = self.sky_wrapped(["/usr/bin/python3", "/elsewhere/codex-notify.py"])
        self.write(('notify = ' + json.dumps(stranger) + '\n').encode())
        with self.assertRaisesRegex(ValueError, "not configured here"):
            self.remove()

if __name__ == "__main__":
    unittest.main()
