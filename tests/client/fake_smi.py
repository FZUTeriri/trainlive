#!/usr/bin/env python3
"""测试用假 `npu-smi`（模拟真实输出与 watch 的长驻行为）。

环境变量：
- `FAKE_SMI_FIXTURES`：fixture 目录
- `FAKE_SMI_MODE`：`ok`（默认）/ `fail`（权限失败，stderr 打印 -8005）/ `slow`
- `FAKE_SMI_PIDFILE`：把自身 pid 追加进去（用于断言"无僵尸进程"）
- `FAKE_SMI_SLEEP`：watch 模式下读满后继续常驻的秒数（默认 60）
"""

import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
FIX = os.environ.get("FAKE_SMI_FIXTURES") or os.path.join(HERE, "fixtures")


def _read(name: str) -> str:
    """读 fixture 的**数据部分**（跳过以 `#` 开头的说明注释行）。"""
    with open(os.path.join(FIX, name), "r", encoding="utf-8", errors="replace") as fh:
        lines = [ln for ln in fh.read().splitlines() if not ln.startswith("#")]
    return "\n".join(lines) + "\n"


def main() -> int:
    args = sys.argv[1:]
    mode = os.environ.get("FAKE_SMI_MODE", "ok")
    pidfile = os.environ.get("FAKE_SMI_PIDFILE")
    if pidfile:
        try:
            with open(pidfile, "a") as fh:
                fh.write("%d %s\n" % (os.getpid(), " ".join(args)))
        except Exception:
            pass
    if mode == "fail":
        sys.stderr.write("DrvMngGetConsoleLogLevel failed. (ret=4)\n"
                         "dcmi module initialize failed. ret is -8005\n")
        return 255
    if args[:2] == ["info", "watch"]:
        # 长驻滚动命令：打印表头 + 8 卡后**永不退出**（模拟真实 watch）
        sys.stdout.write(_read("npu_watch_8cards.txt"))
        sys.stdout.flush()
        time.sleep(float(os.environ.get("FAKE_SMI_SLEEP", "60")))
        return 0
    if args[:1] == ["info"] and "-t" in args and "usages" in args:
        sys.stdout.write(_read("npu_smi_usages_i0.txt"))
        return 0
    if args[:1] == ["info"] and "-t" in args and "board" in args:
        sys.stdout.write(_read("npu_smi_board_i0.txt"))
        return 0
    if args[:1] == ["info"] and "-t" in args and "topo" in args:
        sys.stdout.write("NPU0\tX\tHCCS\nNPU1\tHCCS\tX\n")
        return 0
    if args[:1] == ["info"]:
        sys.stdout.write(_read("npu_smi_info_8cards.txt"))
        return 0
    sys.stderr.write("unexpected args: %s\n" % args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
