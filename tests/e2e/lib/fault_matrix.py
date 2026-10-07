#!/usr/bin/env python3
"""验收项 4 的故障矩阵执行器 —— 5 类故障 × 同一份假训练负载。

判定标准（来自 docs/01 §11.3-6 与 docs/02 §4.3 契约 2）：
  · 每个故障场景下，"假训练"打印的日志行数 == 基线行数（不减少）
  · `log_metrics` 调用侧 p99 < 5 ms
  · 被注入进程正常退出（不挂死）
任一不满足 ⇒ 该项不通过。

用法：
  python3 -m lib.fault_matrix --lines 2000 --json artifacts/item4.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lib import faultinject, httpc, procs  # noqa: E402

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run_scenario(name, mode, *, lines, delay=30.0, start_server=True, timeout=300,
                 sleep_ms=0.0):
    ctl = None
    httpd = None
    port = procs.free_port()
    ctl_port = procs.free_port()
    url_scheme = "https" if mode == "tls" else "http"
    base = f"{url_scheme}://127.0.0.1:{port}"
    if start_server:
        httpd, ctl, port, ctl_port = faultinject.serve(
            mode, port=port, ctl_port=port and ctl_port, slow_s=delay, hang_s=600.0,
            cert=procs.artifact(f"fi-{mode}.crt"), key=procs.artifact(f"fi-{mode}.key"))
        base = f"{url_scheme}://127.0.0.1:{port}"
        if not procs.wait_port("127.0.0.1", port, timeout=10):
            return {"scenario": name, "mode": mode, "error": "fault server 未就绪"}
    else:
        # 连接拒绝：端口上什么都没有
        if procs.wait_port("127.0.0.1", port, timeout=0.3):
            return {"scenario": name, "mode": mode, "error": "端口意外被占用"}

    out = procs.artifact(f"sim-{name}.json")
    log = procs.artifact(f"sim-{name}-train.log")
    buf = os.path.join("/tmp", f"tl-e2e-buf-{name}")
    cmd = [sys.executable, "-m", "lib.sim_train", "--server", base, "--node", "cp0",
           "--lines", str(lines), "--out", out, "--log", log, "--buffer-dir", buf,
           "--run-name", f"e2e-{name}", "--sleep-ms", str(sleep_ms), "--linger-s", "6"]
    # 让客户端把批量等待压到 1 s，保证在整个运行窗口内**反复**打到注入服务端
    # （否则 1 秒内跑完 2000 步只会发 0–2 个请求，故障注入的覆盖太弱）
    env_send = {"PYTHONPATH": HERE, "TRAINLIVE_METRIC_MAX_WAIT_S": "1",
                "TRAINLIVE_HW_MAX_WAIT_S": "1"}
    t0 = time.time()
    p = procs.Proc(cmd, name=f"sim-{name}", env=env_send)
    rc = p.wait_exit(timeout=timeout)
    hung = rc is None
    if hung:
        p.kill9()
    wall = time.time() - t0
    res = {}
    if os.path.exists(out):
        try:
            res = json.load(open(out, encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            res = {"parse_error": str(e)}
    n_lines_file = 0
    if os.path.exists(log):
        with open(log, "rb") as f:
            n_lines_file = sum(1 for _ in f)
    stats = {}
    if ctl is not None:
        try:
            r = httpc.get(f"http://127.0.0.1:{ctl_port}/__ctl/stats", timeout=3)
            stats = r.json() if r.status == 200 else {}
        except Exception:  # noqa: BLE001
            stats = {}
    if httpd is not None:
        httpd.shutdown()
        ctl.shutdown()
    return {"scenario": name, "mode": mode, "server_url": base, "rc": rc,
            "process_hung": hung, "wall_s": round(wall, 2),
            "n_lines_file": n_lines_file, "server_requests": stats.get("requests"),
            "server_connections": stats.get("connections"),
            "sim": res, "sim_log": p.log()[-2000:]}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--lines", type=int, default=2000)
    ap.add_argument("--json", default=None)
    ap.add_argument("--only", default=None, help="只跑某个场景名")
    ap.add_argument("--sleep-ms", type=float, default=4.0, help="每 step 额外睡眠，拉长运行窗口让批量反复发送")
    a = ap.parse_args(argv)

    scenarios = [
        ("baseline-ok", "ok", True, 0.0),
        ("f1-http500", "500", True, 0.0),
        ("f2-read-timeout", "hang", True, 0.0),
        ("f3-cert-error", "tls", True, 0.0),
        ("f4-conn-refused", "refused", False, 0.0),
        ("f5-very-slow", "slow", True, 30.0),
    ]
    rows, t_all = [], time.time()
    for name, mode, start, delay in scenarios:
        if a.only and a.only != name:
            continue
        print(f"\n=== [{name}] 注入 mode={mode} start_server={start} ===", flush=True)
        r = run_scenario(name, mode, lines=a.lines, delay=delay, start_server=start,
                         sleep_ms=a.sleep_ms)
        rows.append(r)
        sim = r.get("sim") or {}
        print(json.dumps({k: r[k] for k in ("scenario", "rc", "process_hung", "n_lines_file",
                                            "server_requests", "server_connections", "wall_s")
                          if k in r}, ensure_ascii=False))
        print("   sim: " + json.dumps({k: sim.get(k) for k in
                                       ("n_lines", "n_calls", "p50_ms", "p95_ms", "p99_ms", "max_ms",
                                        "init_ms", "import_error", "call_errors")}, ensure_ascii=False)[:400])
    base = next((r for r in rows if r["scenario"] == "baseline-ok"), None)
    base_lines = (base or {}).get("n_lines_file")
    summary = []
    for r in rows:
        sim = r.get("sim") or {}
        lines_ok = (r.get("n_lines_file") == base_lines) if base_lines else None
        p99 = sim.get("p99_ms")
        p99_ok = (p99 is not None and p99 < 5.0)
        # 防伪：调用若抛异常，耗时会假性变低；必须要求全部调用真正成功
        calls_ok = (sim.get("n_calls") == sim.get("n_lines")
                    and not sim.get("call_errors") and sim.get("api_ok") is True)
        conns = r.get("server_connections")
        injected = (conns is None) or (conns > 0)   # refused 场景本就连不上
        passed = bool(lines_ok and p99_ok and calls_ok and injected
                      and not r.get("process_hung") and not sim.get("import_error"))
        summary.append({"scenario": r["scenario"], "n_lines": r.get("n_lines_file"),
                        "lines_equal_baseline": lines_ok, "p99_ms": p99, "p99_lt_5ms": p99_ok,
                        "calls_all_succeeded": calls_ok, "n_call_errors": len(sim.get("call_errors") or []),
                        "api_ok": sim.get("api_ok"), "process_hung": r.get("process_hung"),
                        "server_connections": conns, "injection_exercised": injected,
                        "api_missing_full": sim.get("api_missing_full"),
                        "pass": passed})
    report = {"baseline_lines": base_lines, "total_wall_s": round(time.time() - t_all, 1),
              "criteria": {"p99_ms_lt": 5.0, "lines_must_equal_baseline": True},
              "summary": summary, "raw": rows}
    print("\n" + "=" * 72)
    print("验收项 4 汇总（判定：行数不减少 且 p99 < 5 ms 且 全部调用成功 且 进程不挂死）")
    print(f"{'场景':<18}{'行数':>6}{'=基线':>7}{'p99(ms)':>9}{'<5ms':>6}{'调用OK':>7}{'挂死':>6}{'结论':>8}")
    for s in summary:
        p99s = f"{s['p99_ms']:.3f}" if s["p99_ms"] is not None else "None"
        print(f"{s['scenario']:<18}{str(s['n_lines']):>6}{str(s['lines_equal_baseline']):>7}"
              f"{p99s:>9}{str(s['p99_lt_5ms']):>6}{str(s['calls_all_succeeded']):>7}"
              f"{str(s['process_hung']):>6}{('通过' if s['pass'] else '不通过'):>8}")
    ok = all(s["pass"] for s in summary) and bool(summary)
    print(f"\n结论: {'通过 ✅' if ok else '不通过 ❌'}")
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        print(f"[json] {a.json}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
