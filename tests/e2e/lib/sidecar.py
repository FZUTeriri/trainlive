"""用"契约参照服务端 + 真实客户端 sidecar"做端到端夹具（items 3/6/14/15 复用）。

为什么用参照服务端：这些项要验证的是**客户端侧**行为（解析器、WAL、采集器），
用 verifier 自写的服务端可以完全隔离 server-core 的实现，避免"拿被测物验证被测物"。
需要验证服务端侧语义时（items 2/5/7/11）请走 `lib.live`（真实部署）。
"""
from __future__ import annotations

import json
import os
import sys
import time

from lib import fixtures as F
from lib import httpc, mockserver, procs

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


class SidecarRun:
    """一次 sidecar 端到端：起参照服务端 → 写日志 → 跑 sidecar → 收结果。"""

    def __init__(self, *, tmp=None, db=None, port=None, hw_interval=30, extra_args=None,
                 node="e2e-node", run_name="e2e-sidecar", env_extra=None):
        self.tmp = tmp or F.tmpdir("tl-sidecar-")
        self.db = db or os.path.join(self.tmp, "ref.sqlite")
        self.log = os.path.join(self.tmp, "train.log")
        self.buf = os.path.join(self.tmp, "buffer")
        self.cfg = os.path.join(self.tmp, "config.yaml")
        self.port = port or procs.free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.hw_interval = hw_interval
        self.extra_args = extra_args or []
        self.node = node
        self.run_name = run_name
        self.env_extra = env_extra or {}
        self.httpd = None
        self.proc = None

    # ---- 生命周期 ---------------------------------------------------------
    def start_server(self):
        self.httpd, port = mockserver.serve(port=self.port, db_path=self.db)
        assert port == self.port, f"端口被占: {port} != {self.port}"
        return self

    def write(self, text, append=True):
        with open(self.log, "a" if append else "w", encoding="utf-8") as f:
            f.write(text if text.endswith("\n") else text + "\n")
        return self

    def write_lines(self, lines):
        with open(self.log, "a", encoding="utf-8") as f:
            for l in lines:
                f.write(l + "\n")
        return self

    def write_config(self, text="train_iters: 30\nval_interval: 0\nlr: 1.0e-5\n"):
        with open(self.cfg, "w", encoding="utf-8") as f:
            f.write(text)
        return self

    def start_sidecar(self, extra=None, log_name="sidecar.log"):
        env = dict(os.environ)
        env["PYTHONPATH"] = os.path.join(REPO, "client")
        env.update(self.env_extra)
        args = [sys.executable, "-m", "trainlive", "sidecar",
                "--log", self.log, "--server", self.base, "--node", self.node,
                "--run-name", self.run_name, "--project", "e2e-verify",
                "--buffer-dir", self.buf, "--hw-interval", str(self.hw_interval),
                "--config", self.cfg]
        args += list(self.extra_args)
        if extra:
            args += list(extra)
        self.proc = procs.Proc(args, name="sidecar", env=env, log_name=log_name)
        return self.proc

    def wait_points(self, n, timeout=90):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            r = httpc.get(f"{self.base}/__state", timeout=3)
            if r.status == 200:
                last = r.json()
                if last["counts"]["metric_points"] >= n:
                    return last
            time.sleep(1)
        return last

    def state(self):
        r = httpc.get(f"{self.base}/__state", timeout=5)
        return r.json() if r.status == 200 else {"error": r.error}

    def stop(self):
        if self.proc:
            self.proc.stop()
        if self.httpd:
            try:
                self.httpd.shutdown()
            except Exception:  # noqa: BLE001
                pass

    # ---- 便捷 -------------------------------------------------------------
    def points(self, metric=None, stream=None):
        pts = self.state().get("metric_points") or []
        if metric:
            pts = [p for p in pts if p["metric"] == metric]
        if stream:
            pts = [p for p in pts if p["stream"] == stream]
        return pts

    def dump(self, name, extra=None):
        ev = {"tmp": self.tmp, "base": self.base, "log": self.log,
              "state": self.state(), "sidecar_log": (self.proc.log() if self.proc else "")[-4000:]}
        if extra:
            ev.update(extra)
        p = procs.dump_json(name, ev)
        if self.proc:
            procs.dump(name.replace(".json", "-sidecar.log"), self.proc.log())
        return p
