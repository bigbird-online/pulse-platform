#!/usr/bin/env python3
"""Codex 的 notify 程序：记下本会话的父会话，再交给原有的 notify 程序。

install_notify 把本文件装成发布目录之外的固定文件 ~/.local/share/pulse/codex-notify.py，config.toml 指向它：
    notify = [<python>, "-I", "-B", <本文件>]                         没有原有程序
    notify = [<python>, "-I", "-B", <本文件>, "--then", <原有程序及参数>]  接着运行原有程序
Codex 把本轮的 JSON 追加为最后一个参数，原有程序收到同一个 JSON。

运行中的 Codex 启动时已读定 notify 的参数，之后改 config.toml 管不到它；所以本文件放在固定路径、只用标准库，
不随 Stats 换版或回退而消失。记录本身（pulse_compute_cost.session_parent.record_turn）从所选 Stats 版本
（同目录下 stats/current/ComputeCost）读：回退到没有记录器的版本、记录器缺失或出错，都只是不记，原有程序照常运行。
"""
import os
from pathlib import Path
import sys

RECORDER = Path(__file__).resolve().parent / "stats/current/ComputeCost"


def _record(payload):
    try:
        sys.path.insert(0, str(RECORDER))
        from pulse_compute_cost import session_parent
        session_parent.record_turn(payload, os.environ)
    except BaseException:
        pass


def main(argv):
    if not argv:
        return 0
    payload = argv[-1]
    _record(payload)
    chain = argv[1:-1] if argv[0] == "--then" else []
    if chain:
        try:
            os.execvp(chain[0], [*chain, payload])
        except OSError:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
