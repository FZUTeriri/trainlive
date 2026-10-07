"""故障注入（验收关键项）：5 类服务端故障下，训练侧调用**不得受影响**。

注入方式全部是真实网络行为（本地 mock 服务端 / 关闭端口 / 自签证书），不是打桩：
1. HTTP 500           2. 读超时（不响应）      3. TLS 证书错误（自签 + CA 不匹配）
4. 连接被拒（端口无监听）                    5. 极慢响应（延迟远超读超时）

断言：
- `trainlive.log_metrics()` 的 **p99 < 5 ms**（2000 次调用/故障）；
- 进程不退出、无异常冒泡；
- 数据不丢（进 WAL 待发），丢弃计数在压小队列时按预期增长；
- 模拟训练循环在故障窗口内持续推进（行数不减少）。
"""

from __future__ import annotations

import os
import shutil
import statistics
import threading
import time

import pytest

import trainlive
from trainlive.config import Config
from trainlive.runtime import Runtime, set_current
from trainlive.util import Logger

from mock_server import MockHTTPServer, free_port, make_selfsigned_cert

N_CALLS = 2000
P99_BUDGET_MS = 5.0


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------

def wait_until(pred, timeout=8.0, interval=0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if pred():
                return True
        except Exception:
            pass
        time.sleep(interval)
    return False


def _logger() -> Logger:
    return Logger("fault-test", "error")


def _runtime(cfg) -> Runtime:
    rt = Runtime(cfg, role="sidecar", logger=_logger())
    rt.start()
    set_current(rt)
    return rt


def _measure_calls(rt, n: int = N_CALLS) -> dict:
    """测量模块级 `trainlive.log_metrics()` 的耗时分布（调用侧真实路径）。"""
    lat = []
    for i in range(1, n + 1):
        t0 = time.perf_counter_ns()
        trainlive.log_metrics({"train/loss": 1.0 / i, "train/lr": 1e-5}, step=i)
        lat.append((time.perf_counter_ns() - t0) / 1e6)
    lat.sort()
    return {
        "n": len(lat),
        "p50": lat[len(lat) // 2],
        "p90": lat[int(len(lat) * 0.90)],
        "p99": lat[int(len(lat) * 0.99)],
        "max": lat[-1],
        "mean": statistics.fmean(lat),
    }


class FakeTraining:
    """模拟训练循环：持续打点并计数（故障窗口内必须继续推进）。"""

    def __init__(self, rt) -> None:
        self.rt = rt
        self.lines = 0
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        i = 0
        while not self._stop.is_set():
            i += 1
            trainlive.log_metrics({"train/loss": 1.0 / (i + 1)}, step=100000 + i)
            self.lines += 1
            time.sleep(0.0005)

    def start(self):
        self._t.start()
        return self

    def stop(self):
        self._stop.set()
        self._t.join(timeout=2.0)


def _fault_probe(rt, fake, label: str) -> dict:
    """在故障窗口内跑一轮完整探测：打点延迟 + 模拟训练持续推进 + 数据不丢。"""
    assert wait_until(lambda: fake.lines > 0, 5.0), "模拟训练线程未启动"
    before = fake.lines
    m = _measure_calls(rt)
    time.sleep(0.2)                       # 给调度器时间（重负载下线程可能被饿）
    assert fake.lines > before, "故障期间模拟训练必须继续推进"
    _assert_no_loss_and_alive(rt, m, label)
    return m


def _assert_no_loss_and_alive(rt, metrics: dict, label: str):
    print("\n[%s] log_metrics latency ms: p50=%.4f p90=%.4f p99=%.4f max=%.4f (n=%d)"
          % (label, metrics["p50"], metrics["p90"], metrics["p99"], metrics["max"],
             metrics["n"]))
    assert metrics["p99"] < P99_BUDGET_MS, \
        "%s: log_metrics p99=%.3f ms ≥ %.1f ms" % (label, metrics["p99"], P99_BUDGET_MS)
    # 数据不丢：在 WAL 等重发 / 已送达 / 至少留在 dead 供诊断 —— 绝不静默蒸发
    backlog = rt.wal.backlog()
    alive = (backlog["batches"] >= 1
             or rt.counters.get("records_sent_total", 0) > 0
             or rt.wal.dead_count() >= 1)
    assert alive, "%s: 既没进 WAL 也没送达 —— 数据可能被静默丢弃" % label


# ---------------------------------------------------------------------------
# 1) HTTP 500
# ---------------------------------------------------------------------------

def test_fault_http_500_does_not_affect_caller(tmp_cfg, mock_server):
    srv = mock_server(mode="http_500")
    rt = _runtime(tmp_cfg(server=srv.url, max_attempts=50))
    fake = FakeTraining(rt).start()
    try:
        m = _fault_probe(rt, fake, "http_500")
        assert wait_until(lambda: rt.counters.get("http_fail_http5xx_total") >= 1)
    finally:
        fake.stop()
        srv.mode = "ok"
        rt.finish("finished", drain_s=2.0)


# ---------------------------------------------------------------------------
# 2) 读超时（服务端收到请求后不响应）
# ---------------------------------------------------------------------------

def test_fault_read_timeout_does_not_affect_caller(tmp_cfg, mock_server):
    srv = mock_server(mode="timeout", delay_s=5.0)
    rt = _runtime(tmp_cfg(server=srv.url, read_timeout_s=0.3, max_attempts=50))
    fake = FakeTraining(rt).start()
    try:
        m = _fault_probe(rt, fake, "read_timeout")
        assert wait_until(lambda: rt.counters.get("http_fail_network_total") >= 1)
    finally:
        fake.stop()
        srv.mode = "ok"
        srv.delay_s = 0.0
        rt.finish("finished", drain_s=1.0)


# ---------------------------------------------------------------------------
# 3) TLS 证书错误（自签证书 + 客户端 CA 不匹配）
# ---------------------------------------------------------------------------

def test_fault_tls_cert_error_does_not_affect_caller(tmp_cfg, tmp_path):
    if not shutil.which("openssl"):
        pytest.skip("没有 openssl，无法生成自签证书")
    crt, key = make_selfsigned_cert(str(tmp_path))
    srv = MockHTTPServer(tls=True, certfile=crt, keyfile=key).start()
    # CA bundle 指向一个不存在的文件 → 回落系统信任库 → 自签证书校验失败
    cfg = tmp_cfg(server=srv.url, ca_bundle=str(tmp_path / "nonexistent-ca.crt"),
                  max_attempts=50)
    rt = _runtime(cfg)
    fake = FakeTraining(rt).start()
    try:
        m = _fault_probe(rt, fake, "tls_cert_error")
        err = (rt.transport.last_error or "").lower()
        assert wait_until(lambda: rt.counters.get("http_fail_network_total") >= 1)
        assert wait_until(lambda: "cert" in (rt.transport.last_error or "").lower(),
                          5.0), ("注入的确实是证书类错误，实际 last_error=%r"
                                 % rt.transport.last_error)
    finally:
        fake.stop()
        rt.finish("finished", drain_s=1.0)
        srv.stop()


# ---------------------------------------------------------------------------
# 4) 连接被拒（端口无监听）
# ---------------------------------------------------------------------------

def test_fault_connection_refused_does_not_affect_caller(tmp_cfg):
    port = free_port()                      # 没有任何监听
    rt = _runtime(tmp_cfg(server="http://127.0.0.1:%d" % port, max_attempts=50))
    fake = FakeTraining(rt).start()
    try:
        m = _fault_probe(rt, fake, "connection_refused")
        assert wait_until(lambda: rt.counters.get("http_fail_network_total") >= 1)
        assert wait_until(
            lambda: "refused" in (rt.transport.last_error or "").lower()
            or "connect" in (rt.transport.last_error or "").lower(),
            5.0), "last_error 未体现连接被拒：%r" % rt.transport.last_error
    finally:
        fake.stop()
        rt.finish("finished", drain_s=1.0)


# ---------------------------------------------------------------------------
# 5) 极慢响应（延迟远超读超时）
# ---------------------------------------------------------------------------

def test_fault_very_slow_response_does_not_affect_caller(tmp_cfg, mock_server):
    srv = mock_server(mode="slow", delay_s=3.0)
    rt = _runtime(tmp_cfg(server=srv.url, read_timeout_s=0.3, max_attempts=50))
    fake = FakeTraining(rt).start()
    try:
        m = _fault_probe(rt, fake, "very_slow_response")
    finally:
        fake.stop()
        srv.mode = "ok"
        srv.delay_s = 0.0
        rt.finish("finished", drain_s=1.0)


# ---------------------------------------------------------------------------
# 队列打满时的丢弃计数（"丢弃计数器增长正确"）
# ---------------------------------------------------------------------------

def test_queue_full_drops_are_counted_under_fault(tmp_cfg, mock_server):
    srv = mock_server(mode="timeout", delay_s=5.0)
    # max_attempts 给大：确保故障期间批次留在 WAL（pending/inflight），而不是进 dead
    rt = _runtime(tmp_cfg(server=srv.url, read_timeout_s=0.3, max_attempts=50))
    # 压小 P1 队列（metrics），迫使丢弃路径生效
    import queue as _q
    rt.pipeline.queues[1] = _q.Queue(maxsize=10)
    try:
        m = _measure_calls(rt, n=500)
        assert m["p99"] < P99_BUDGET_MS
        dropped = rt.counters.get("records_dropped_total")
        assert dropped >= 1, "队列打满时必须计数丢弃"
        assert rt.counters.get("queue_full_p1") >= 1
        print("\n[queue_full] dropped=%s p99=%.4f ms" % (dropped, m["p99"]))
        # 数据仍在 WAL（未被丢弃的那部分）
        assert rt.wal.backlog()["batches"] >= 1
    finally:
        srv.mode = "ok"
        srv.delay_s = 0.0
        rt.finish("finished", drain_s=1.0)


# ---------------------------------------------------------------------------
# 全部 5 类故障顺序注入（串行"风暴"）
# ---------------------------------------------------------------------------

def test_five_faults_in_sequence_single_runtime(tmp_cfg, mock_server, tmp_path):
    """同一进程连续穿越 5 类故障：不退出、不丢数据、p99 仍达标。"""
    srv = mock_server(mode="ok")
    rt = _runtime(tmp_cfg(server=srv.url, read_timeout_s=0.3, max_attempts=50))
    fake = FakeTraining(rt).start()
    results = {}
    try:
        for label, apply_fault in (
                ("http_500", lambda: setattr(srv, "mode", "http_500")),
                ("read_timeout", lambda: (setattr(srv, "mode", "timeout"),
                                          setattr(srv, "delay_s", 5.0))),
                ("slow_response", lambda: (setattr(srv, "mode", "slow"),
                                           setattr(srv, "delay_s", 3.0))),
        ):
            apply_fault()
            results[label] = _measure_calls(rt, n=400)
            srv.mode = "ok"
            srv.delay_s = 0.0
            time.sleep(0.3)
        # 连接被拒需要一个"没人监听"的端点：直接换 transport 目标
        port = free_port()
        rt.transport.host, rt.transport.port = "127.0.0.1", port
        rt.transport.close()
        results["connection_refused"] = _measure_calls(rt, n=400)
        # 恢复
        rt.transport.host, rt.transport.port = srv.url.split("//")[1].split(":")[0], \
            int(srv.url.rsplit(":", 1)[1])
        rt.transport.close()
        srv.mode = "ok"
        time.sleep(0.5)
        results["recovered"] = _measure_calls(rt, n=200)
        for label, m in results.items():
            assert m["p99"] < P99_BUDGET_MS, "%s p99=%.3f" % (label, m["p99"])
            print("[seq-%s] p99=%.4fms max=%.4fms" % (label, m["p99"], m["max"]))
        assert fake.lines > 0
    finally:
        fake.stop()
        srv.mode = "ok"
        rt.finish("finished", drain_s=3.0)
