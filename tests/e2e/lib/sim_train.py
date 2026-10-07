#!/usr/bin/env python3
""""假训练"进程 —— 验收项 4 的被测负载（verifier 自写）。

它模拟一个训练循环：每 step 打一行 MindSpeed-MM 风格日志（独立计数，用于断言
"行数不减少"），同时调用 `trainlive` 的 **import 用法** `run.log_metrics()`，
逐次测量调用耗时。全部耗时只在本地测，不依赖实现方的任何测试工具。

用法：
  python3 -m lib.sim_train --server http://127.0.0.1:18081 --node cp0 \
      --lines 2000 --out /tmp/sim.json --log /tmp/sim_train.log

输出 JSON：
  {"n_lines":2000,"n_calls":2000,"p50_ms":..,"p95_ms":..,"p99_ms":..,"max_ms":..,
   "init_ms":..,"wall_s":..,"enabled":true,"import_error":null,"trainlive_version":..}
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
# TL_E2E_PKG_DIR 仅供 verifier 自检工具链用（指向 /tmp 的桩包），正常验证不得设置
_FORCE = os.environ.get("TL_E2E_PKG_DIR")
if _FORCE:
    sys.path.insert(0, _FORCE)
for cand in (os.path.join(REPO, "client"), REPO):
    if cand not in sys.path:
        sys.path.insert(0, cand)


def pct(xs, p):
    if not xs:
        return None
    ys = sorted(xs)
    k = min(len(ys) - 1, max(0, int(round((p / 100.0) * (len(ys) - 1)))))
    return ys[k] * 1000.0  # s → ms


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", default="http://127.0.0.1:18081")
    ap.add_argument("--node", default="cp0")
    ap.add_argument("--lines", type=int, default=2000)
    ap.add_argument("--out", default=None)
    ap.add_argument("--log", default=None)
    ap.add_argument("--hw-enabled", action="store_true")
    ap.add_argument("--run-name", default="e2e-fault-injection")
    ap.add_argument("--project", default="e2e-verify")
    ap.add_argument("--buffer-dir", default=None)
    ap.add_argument("--sleep-ms", type=float, default=0.0, help="每 step 额外睡眠，模拟真实 step 间隔")
    ap.add_argument("--linger-s", type=float, default=3.0, help="收尾后等待后台传输排空的秒数")
    a = ap.parse_args(argv)

    result = {"n_lines": 0, "n_calls": 0, "p50_ms": None, "p95_ms": None, "p99_ms": None,
              "max_ms": None, "init_ms": None, "wall_s": None, "enabled": None,
              "flush_ms": None, "api_ok": None,
              "import_error": None, "init_error": None, "server": a.server, "node": a.node,
              "trainlive_file": None}

    logf = open(a.log, "w", buffering=1) if a.log else None

    def emit(line):
        result["n_lines"] += 1
        if logf:
            logf.write(line + "\n")
        else:
            print(line, flush=True)

    try:
        import trainlive  # type: ignore
        result["trainlive_file"] = getattr(trainlive, "__file__", None)
        result["trainlive_version"] = getattr(trainlive, "__version__", None)
    except Exception as e:  # noqa: BLE001
        result["import_error"] = f"{e.__class__.__name__}: {e}"
        if logf:
            logf.close()
        _dump(a.out, result)
        emit("iteration 1/1 | loss 1.0")
        return 3

    # 关键防伪检查：`client/trainlive` 若只有子模块没有 __init__.py，
    # Python 会把它当成 **命名空间包** 而 import 成功，此时 log_metrics 并不存在。
    # 不显式断言的话，"调用立刻抛 AttributeError" 会被误读成"耗时极低 ⇒ 不阻塞训练"。
    # 核心面（本项判定所必需）：只取与"阻塞训练"直接相关的两个。
    _need_core = ("init", "log_metrics")
    _missing_core = [n for n in _need_core if not hasattr(trainlive, n)]
    # 完整面（docs/02 §4.3 文档化的公开 API）：缺失只作为**发现**记录，
    # 不用于本项判定（否则会把"API 面不全"混进"是否阻塞训练"的结论里）。
    _need_full = ("init", "log_metrics", "log_grad_norm", "log_loss", "log_event", "note",
                  "log_system_snapshot", "register_asset", "register_dataset", "heartbeat",
                  "flush", "finish", "current_run")
    result["api_ok"] = not _missing_core
    result["api_missing"] = _missing_core
    result["api_missing_full"] = [n for n in _need_full if not hasattr(trainlive, n)]
    result["is_namespace_pkg"] = getattr(trainlive, "__file__", None) is None
    if _missing_core:
        result["import_error"] = ("trainlive 包未就绪/不完整（可能是命名空间包）：缺少 "
                                  + ", ".join(_missing_core))
        if logf:
            logf.close()
        _dump(a.out, result)
        emit("iteration 1/1 | loss 1.0")
        return 4

    buf = a.buffer_dir or os.path.join(os.environ.get("TMPDIR", "/tmp"), "trainlive-e2e-buffer")
    kw = dict(run_name=a.run_name, project=a.project, server=a.server, node_id=a.node,
              hw_enabled=bool(a.hw_enabled), buffer_dir=buf, token_file="/nonexistent-e2e-token")
    t0 = time.perf_counter()
    run = None
    try:
        run = trainlive.init(**kw)
    except Exception as e:  # noqa: BLE001
        result["init_error"] = f"{e.__class__.__name__}: {e}"
        # fail_open 契约要求 init 不抛；抛了也要继续跑训练
    result["init_ms"] = (time.perf_counter() - t0) * 1000.0
    result["enabled"] = bool(getattr(run, "enabled", None)) if run is not None else None

    lat = []
    wall0 = time.perf_counter()
    loss = 1.5
    for step in range(1, a.lines + 1):
        loss = max(0.05, loss * 0.999)
        t = time.perf_counter()
        try:
            if run is not None:
                run.log_metrics(step, {"train/loss": round(loss, 6),
                                       "train/lr": 9.5e-06,
                                       "train/grad_norm": 1.7 + (step % 7) * 0.01,
                                       "train/iteration_time_ms": 45123.0,
                                       "train/consumed_samples": step * 64,
                                       "train/global_batch_size": 64})
            else:
                trainlive.log_metrics(step, {"train/loss": round(loss, 6)})
        except Exception as e:  # noqa: BLE001
            result.setdefault("call_errors", []).append(f"{step}:{e.__class__.__name__}:{e}")
        lat.append(time.perf_counter() - t)
        emit(f"iteration {step}/{a.lines} | consumed_samples {step*64} | loss {loss:.6f} | "
             f"lr 9.5e-06 | grad_norm 1.732 | elapsed 45.1s")
        if a.sleep_ms:
            time.sleep(a.sleep_ms / 1000.0)
    result["wall_s"] = time.perf_counter() - wall0

    try:
        if run is not None:
            run.finish("finished")
        elif hasattr(trainlive, "finish"):
            trainlive.finish("finished")
    except Exception as e:  # noqa: BLE001
        result.setdefault("finish_error", f"{e.__class__.__name__}: {e}")

    # 收尾：契约允许在收尾阶段 flush（训练中途不得调用）。
    # 留一点 linger 时间让后台传输线程把队列排空，否则"服务端收到 0 个请求"
    # 会让故障注入变成空转（注入没被真正触发）。
    t = time.perf_counter()
    try:
        if hasattr(trainlive, "flush"):
            trainlive.flush(timeout_s=2.0)
    except Exception as e:  # noqa: BLE001
        result.setdefault("flush_error", f"{e.__class__.__name__}: {e}")
    result["flush_ms"] = (time.perf_counter() - t) * 1000.0
    if a.linger_s > 0:
        time.sleep(a.linger_s)

    result["n_calls"] = len(lat)
    result["p50_ms"] = pct(lat, 50)
    result["p95_ms"] = pct(lat, 95)
    result["p99_ms"] = pct(lat, 99)
    result["max_ms"] = (max(lat) * 1000.0) if lat else None
    if logf:
        logf.close()
    _dump(a.out, result)
    return 0


def _dump(path, obj):
    if path:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
    print("SIM_RESULT " + json.dumps(obj, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    sys.exit(main())
