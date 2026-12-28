"""HTTPS 传输（docs/03 端点 A1–A6；docs/02 §3.2/§3.8/§3.9）。

要点：
- **只用标准库** `http.client` + `ssl` + `gzip`（零依赖是硬要求，F15：CP0 四个 pip 源全不可达）；
- **显式 `cafile=`**：Python 不读系统信任库（`requests` 用 certifi，CP0 上已踩过"长时间挂起"的坑）；
- **不要自动重试**：`urllib3` 式重试会把一次 SSL 错误掩盖成静默挂起；重试逻辑在这里显式写；
- 合理超时：连接 3.05 s / 读 10 s（总 20 s 上限），长连接复用，空闲 60 s 主动关闭；
- 失败分类：网络类 / 5xx / 429 / 408 → 退避重试；4xx（除 408/413/429）→ dead。
"""

from __future__ import annotations

import gzip
import http.client
import json
import os
import socket
import ssl
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

USER_AGENT = "trainlive/0.1.1 (python-stdlib)"

# 网络类失败（走退避重试）
NETWORK_EXC = (socket.timeout, socket.error, ssl.SSLError, http.client.HTTPException,
               ConnectionError, TimeoutError, OSError)


@dataclass
class Response:
    status: int = 0
    body: dict = field(default_factory=dict)
    headers: dict = field(default_factory=dict)
    error: Optional[str] = None
    kind: str = "ok"          # ok|duplicate|network|http5xx|http4xx|auth|too_large|rate_limited
    retry_after_s: Optional[float] = None

    @property
    def ok(self) -> bool:
        return self.status in (200, 201) and self.error is None


def classify(status: int) -> str:
    if status in (200, 201):
        return "ok"
    if status in (401, 403):
        return "auth"
    if status == 413:
        return "too_large"
    if status in (408, 429):
        return "rate_limited"
    if 500 <= status < 600:
        return "http5xx"
    if 400 <= status < 500:
        return "http4xx"
    return "http5xx"


class TransportError(Exception):
    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


class Transport:
    """连接复用 + gzip + Bearer 鉴权 + 分类错误。线程安全（内部锁）。"""

    def __init__(self, cfg: Any, logger: Any = None, counters: Any = None):
        self.cfg = cfg
        self.logger = logger
        self.counters = counters
        self.scheme, self.host, self.port, _prefix = cfg.split
        # 蓝图：/api/v1 前缀（nginx 反代到 trainlive-api:8000）
        self.base_path = (urllib.parse.urlsplit(cfg.api_base).path or "/api/v1").rstrip("/")
        self._conn = None
        self._lock = threading.Lock()
        self._last_used = 0.0
        self._token = None
        self.clock = {"offset_ms": None, "rtt_ms": None,
                      "synced_at_unix_ms": None, "skew_warn": False}
        self.consecutive_failures = 0
        self.last_error: Optional[str] = None
        self.last_ok_unix_ms: Optional[int] = None
        self.insecure_warned = False

    # ------------------------------------------------------------------
    # TLS / 连接
    # ------------------------------------------------------------------
    def ssl_context(self) -> Optional[ssl.SSLContext]:
        if self.scheme != "https":
            return None
        if getattr(self.cfg, "insecure_tls", False):
            if not self.insecure_warned and self.logger:
                self.logger.warn("insecure_tls=True：已关闭证书校验（仅排障用，"
                                 "会在 sys.snapshot.warnings 留痕）")
                self.insecure_warned = True
            ctx = ssl._create_unverified_context()       # noqa: SLF001
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            return ctx
        ca = getattr(self.cfg, "ca_bundle", None)
        try:
            if ca:
                ctx = ssl.create_default_context(cafile=ca)   # 显式 cafile，不依赖系统库
            else:
                ctx = ssl.create_default_context()
        except Exception as exc:                          # cafile 不存在/不可读
            if self.logger:
                self.logger.warn("CA bundle 不可用（%s: %s），回落到系统信任库"
                                 % (ca, exc))
            ctx = ssl.create_default_context()
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        return ctx

    def _connect(self):
        if self.scheme == "https":
            conn = http.client.HTTPSConnection(
                self.host, self.port, timeout=self.cfg.connect_timeout_s,
                context=self.ssl_context())
        else:
            conn = http.client.HTTPConnection(self.host, self.port,
                                              timeout=self.cfg.connect_timeout_s)
        conn.connect()
        # 连接建立后切到读超时（http.client 只有一个 timeout：连接用短的，读用长的）
        try:
            if conn.sock is not None:
                conn.sock.settimeout(self.cfg.read_timeout_s)
        except Exception:
            pass
        return conn

    def _ensure_conn(self):
        idle = time.monotonic() - self._last_used
        if self._conn is not None and idle > self.cfg.keepalive_idle_s:
            self.close()
        if self._conn is None:
            self._conn = self._connect()
        return self._conn

    def close(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def token(self) -> Optional[str]:
        if self._token is None:
            self._token = self.cfg.resolve_token()
        return self._token

    def headers(self, *, extra: Optional[dict] = None, is_replay: bool = False,
                session_id: Optional[str] = None) -> dict:
        h = {
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
            "X-TL-Schema": "1.0",
            "X-TL-Replay": "1" if is_replay else "0",
        }
        tok = self.token()
        if tok:
            h["Authorization"] = "Bearer %s" % tok
        node = getattr(self.cfg, "node_id", None)
        if node:
            h["X-TL-Node"] = str(node)
        if session_id:
            h["X-TL-Session"] = str(session_id)
        if extra:
            h.update({k: str(v) for k, v in extra.items() if v is not None})
        return h

    # ------------------------------------------------------------------
    # 底层请求
    # ------------------------------------------------------------------
    def request(self, method: str, path: str, *, body: Optional[bytes] = None,
                headers: Optional[dict] = None, gzip_body: bool = False,
                timeout_s: Optional[float] = None, absolute: bool = False) -> Response:
        """发一次请求；网络异常不抛给调用方，返回 kind=network 的 Response。"""
        # 每次重建的代价低（keep-alive 只在同批内复用）；先尊重 total_deadline
        deadline = time.monotonic() + float(timeout_s or self.cfg.total_deadline_s)
        h = {"Connection": "keep-alive"}
        # 兜底：没显式传 headers 的一律带上标准头（含 Authorization: Bearer）。
        # 历史 bug：capabilities() 没传 → 恒 401（/healthz、/time 免鉴权所以没暴露）。
        h.update(self.headers() if headers is None else headers)
        if gzip_body and body is not None:
            body = gzip.compress(body, compresslevel=6)
            h["Content-Encoding"] = "gzip"
        url = path if absolute else (self.base_path + path)
        with self._lock:
            try:
                conn = self._ensure_conn()
                t0 = time.monotonic()
                if time.monotonic() > deadline:
                    return Response(status=0, kind="network", error="deadline_exceeded")
                conn.request(method, url, body=body, headers=h)
                resp = conn.getresponse()
                raw = resp.read(8 * 1024 * 1024 + 1)
                self._last_used = time.monotonic()
            except NETWORK_EXC as exc:
                self.close()
                self.consecutive_failures += 1
                self.last_error = "%s: %s" % (type(exc).__name__, exc)
                if self.counters is not None:
                    self.counters.inc("http_fail_total")
                    self.counters.inc("http_fail_network_total")
                return Response(status=0, kind="network", error=self.last_error)
            except Exception as exc:                      # noqa: BLE001
                self.close()
                self.consecutive_failures += 1
                self.last_error = "%s: %s" % (type(exc).__name__, exc)
                if self.counters is not None:
                    self.counters.inc("http_fail_total")
                    self.counters.inc("http_fail_network_total")
                return Response(status=0, kind="network", error=self.last_error)

        status = int(resp.status)
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        parsed: Any = None
        if raw:
            try:
                parsed = json.loads(raw.decode("utf-8", errors="replace"))
            except Exception:
                parsed = None
        kind = classify(status)
        retry_after = _parse_retry_after(hdrs.get("retry-after"))
        if kind == "ok":
            self.consecutive_failures = 0
            self.last_ok_unix_ms = int(time.time() * 1000)
            if self.counters is not None:
                self.counters.set("last_http_ok_unix_ms", self.last_ok_unix_ms)
        else:
            self.consecutive_failures += 1
            err = None
            if isinstance(parsed, dict):
                e = parsed.get("error")
                if isinstance(e, dict):
                    err = e.get("code") or e.get("message")
            self.last_error = err or ("HTTP %s" % status)
            if self.counters is not None:
                self.counters.inc("http_fail_total")
                self.counters.inc("http_fail_%s_total" % kind)
        body_dict = parsed if isinstance(parsed, dict) else {}
        if status == 200 and body_dict.get("duplicate"):
            kind_dup = "duplicate"
        else:
            kind_dup = kind
        return Response(status=status, body=body_dict, headers=hdrs,
                        error=None if kind == "ok" else self.last_error,
                        kind=kind_dup, retry_after_s=retry_after)

    # ------------------------------------------------------------------
    # 业务端点
    # ------------------------------------------------------------------
    def get_time(self) -> Response:
        """A1 POST /time（免鉴权）—— 时钟校正。"""
        return self.request("POST", "/time", body=b"{}", headers=self.headers(),
                            timeout_s=min(8.0, self.cfg.total_deadline_s))

    def sync_clock(self) -> dict:
        """三次取样 + EWMA 更新 offset/rtt（docs/02 §2.11）。失败保持上次值。"""
        samples = []
        for _ in range(3):
            t0 = time.time()
            r = self.get_time()
            t1 = time.time()
            if r.ok:
                srv_ms = r.body.get("ts_unix_ms")
                if isinstance(srv_ms, (int, float)):
                    mid = (t0 + t1) / 2.0
                    samples.append((srv_ms - mid * 1000.0, (t1 - t0) * 1000.0))
            time.sleep(0.02)
        if not samples:
            return dict(self.clock)
        offset = sum(s[0] for s in samples) / len(samples)
        rtt = min(s[1] for s in samples)
        prev = self.clock.get("offset_ms")
        if prev is None:
            new_offset = offset
        else:
            new_offset = 0.7 * prev + 0.3 * offset
        self.clock = {
            "offset_ms": round(new_offset, 3),
            "rtt_ms": round(rtt, 3),
            "synced_at_unix_ms": int(time.time() * 1000),
            "skew_warn": abs(new_offset) > 5000.0,
        }
        return dict(self.clock)

    def post_register(self, record: dict) -> Response:
        """A2 POST /runs（单条 run.register）。"""
        body = json.dumps(record, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return self.request("POST", "/runs", body=body,
                            headers=self.headers(extra={"X-TL-Role": "sidecar"}))

    def post_batch(self, blob: bytes, *, run_id: Optional[str] = None,
                   client_run_id: Optional[str] = None, is_replay: bool = False,
                   session_id: Optional[str] = None,
                   precompressed: bool = True) -> Response:
        """A3/A4 POST 批次。

        WAL 里存的就是 gzip 后的信封（`precompressed=True`），因此这里只补
        `Content-Encoding: gzip` 头，不再二次压缩。
        """
        if run_id:
            path = "/runs/%s/batches" % urllib.parse.quote(str(run_id), safe="")
        elif client_run_id:
            path = "/runs/by-client-id/%s/batches" % urllib.parse.quote(
                str(client_run_id), safe="")
        else:
            raise TransportError("config", "post_batch 需要 run_id 或 client_run_id")
        h = self.headers(is_replay=is_replay, session_id=session_id)
        if precompressed:
            h["Content-Encoding"] = "gzip"
        return self.request("POST", path, body=blob,
                            headers=h, gzip_body=not precompressed)

    def post_heartbeat(self, run_id: str, record: dict) -> Response:
        body = json.dumps(record, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return self.request("POST", "/runs/%s/heartbeat" % urllib.parse.quote(run_id),
                            body=body, headers=self.headers())

    def post_finish(self, run_id: str, record: dict) -> Response:
        body = json.dumps(record, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return self.request("POST", "/runs/%s/finish" % urllib.parse.quote(run_id),
                            body=body, headers=self.headers())

    def healthz(self) -> Response:
        """O1 `/healthz` 在**根**路径（不在 /api/v1 下，nginx 健康检查用）。"""
        return self.request("GET", "/healthz", timeout_s=6.0, absolute=True)

    def capabilities(self) -> Response:
        """O2 `/api/v1/capabilities` —— 需要 Bearer（nginx 只豁免 /healthz、/api/v1/time）。"""
        return self.request("GET", "/capabilities", timeout_s=6.0,
                            headers=self.headers())


def _parse_retry_after(value: Optional[str]) -> Optional[float]:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return None


class DryRunTransport:
    """`--dry-run` 模式：不联网，把每个「本应发出的请求」原样落盘（docs/02 §7.4）。

    包装真实 Transport，覆盖 runtime 用到的全部接口（clock / sync_clock /
    post_register / post_finish / post_heartbeat / post_batch / close），
    返回合成 Response(status=200/201)：sender 循环照常 ack、WAL 照常排空、
    收尾照常完成 —— 唯一的区别是**一个字节都不上网**，适合：
    - 新节点装好后离线核对解析/采集链路（不往服务端灌脏数据）；
    - 复现「这条日志为什么没出曲线」类问题。

    落盘布局（`<dry_run_dir>/`，按发送顺序编号）：
    - `NNNNNN-run-register.json`   run.register 请求（含合成 run_id）
    - `NNNNNN-batch.json`          批次元信息 + 解压后的信封（人可读）
    - `NNNNNN-batch.json.gz`       批次原始 gzip 字节（可离线重放）
    - `NNNNNN-heartbeat.json` / `NNNNNN-run-finish.json`
    """

    def __init__(self, inner: Transport, dry_run_dir: str, logger: Any = None):
        self._inner = inner
        self._dir = dry_run_dir or "/tmp/trainlive-dry-run"
        self._logger = logger
        self._seq = 0
        self._lock = threading.Lock()
        os.makedirs(self._dir, exist_ok=True)
        # 离线模式：时钟以本地为准（offset=0），不产生 client.clock_skew 事件
        self.clock = {"offset_ms": 0.0, "rtt_ms": 0.0,
                      "synced_at_unix_ms": int(time.time() * 1000),
                      "skew_warn": False}

    # ------------------------------------------------------------------
    def _reserve(self, name: str) -> str:
        """分配下一个序号，返回不带扩展名的基础路径（线程安全）。"""
        with self._lock:
            self._seq += 1
            return os.path.join(self._dir, "%06d-%s" % (self._seq, name))

    def _dump_json(self, path: str, payload: dict) -> None:
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2, default=str)
        except Exception as exc:                              # noqa: BLE001
            if self._logger:
                self._logger.warn("dry-run 落盘失败（%s）: %s" % (path, exc))

    # ------------------------------------------------------------------
    def sync_clock(self) -> dict:
        self.clock = {"offset_ms": 0.0, "rtt_ms": 0.0,
                      "synced_at_unix_ms": int(time.time() * 1000),
                      "skew_warn": False}
        if self._logger:
            self._logger.info("dry-run：跳过时钟同步（离线，offset 按 0 处理）")
        return dict(self.clock)

    def post_register(self, record: dict) -> Response:
        run_id = "dryrun-%s" % uuid.uuid4().hex[:12]
        self._dump_json(self._reserve("run-register") + ".json",
                        {"synthetic_run_id": run_id, "request": record})
        return Response(status=201, body={"run_id": run_id, "created": True})

    def post_finish(self, run_id: str, record: dict) -> Response:
        self._dump_json(self._reserve("run-finish") + ".json",
                        {"run_id": run_id, "request": record})
        return Response(status=200, body={"ok": True})

    def post_heartbeat(self, run_id: str, record: dict) -> Response:
        self._dump_json(self._reserve("heartbeat") + ".json",
                        {"run_id": run_id, "request": record})
        return Response(status=200, body={"ok": True})

    def post_batch(self, blob: bytes, *, run_id: Optional[str] = None,
                   client_run_id: Optional[str] = None, is_replay: bool = False,
                   session_id: Optional[str] = None,
                   precompressed: bool = True) -> Response:
        try:
            env = json.loads(gzip.decompress(blob).decode("utf-8"))
        except Exception:                                     # noqa: BLE001
            env = None
        meta = {"run_id": run_id, "client_run_id": client_run_id,
                "is_replay": is_replay, "session_id": session_id}
        if env is not None:
            meta["batch_id"] = env.get("batch_id")
            meta["stream"] = env.get("stream")
            meta["records"] = len(env.get("records") or [])
            meta["envelope"] = env
        base = self._reserve("batch")
        try:
            with open(base + ".json.gz", "wb") as f:
                f.write(blob)
            if env is not None:
                self._dump_json(base + ".json", meta)
        except Exception as exc:                              # noqa: BLE001
            if self._logger:
                self._logger.warn("dry-run 落盘失败（%s）: %s" % (base, exc))
        n = len((env or {}).get("records") or []) if env is not None else 1
        return Response(status=200,
                        body={"applied": {"records": n}, "hints": None,
                              "rejected": []})

    def close(self) -> None:
        try:
            self._inner.close()
        except Exception:                                     # noqa: BLE001
            pass
