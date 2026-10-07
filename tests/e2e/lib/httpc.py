"""独立验证用的最小 HTTP 客户端（纯标准库，禁止 requests）。

存在的理由：verifier 不得复用实现方的测试代码，因此连 HTTP 调用都自己写一份，
只依赖 urllib/ssl/gzip/json，保证在被测代码之外。

约定：
- 不抛裸异常给调用方难读的栈；返回 (status, headers, body_bytes) 三元组。
- 超时可显式指定；默认 5 s，避免验证脚本自己挂死。
"""
from __future__ import annotations

import gzip
import json
import socket
import ssl
import time
import urllib.error
import urllib.request


class Resp:
    __slots__ = ("status", "headers", "body", "elapsed_ms", "error")

    def __init__(self, status, headers, body, elapsed_ms, error=None):
        self.status = status
        self.headers = headers
        self.body = body
        self.elapsed_ms = elapsed_ms
        self.error = error

    @property
    def text(self):
        try:
            return self.body.decode("utf-8", "replace")
        except Exception:
            return ""

    def json(self):
        return json.loads(self.body.decode("utf-8"))

    def __repr__(self):
        return f"<Resp {self.status} {self.elapsed_ms:.1f}ms err={self.error} body={self.body[:120]!r}>"


def _ctx(insecure=True, cafile=None):
    if cafile:
        return ssl.create_default_context(cafile=cafile)
    if insecure:
        c = ssl.create_default_context()
        c.check_hostname = False
        c.verify_mode = ssl.CERT_NONE
        return c
    return ssl.create_default_context()


def request(method, url, *, body=None, headers=None, timeout=5.0,
            insecure=True, cafile=None, gzip_body=False, max_body=None):
    """发起一次请求，永不抛异常，错误信息放在 Resp.error 里。"""
    hdrs = dict(headers or {})
    data = body
    if isinstance(data, (dict, list)):
        data = json.dumps(data).encode()
        hdrs.setdefault("Content-Type", "application/json")
    if data is not None and gzip_body:
        data = gzip.compress(data)
        hdrs["Content-Encoding"] = "gzip"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    ctx = _ctx(insecure=insecure, cafile=cafile)
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ctx),
        urllib.request.HTTPRedirectHandler(),
    )
    t0 = time.perf_counter()
    try:
        with opener.open(req, timeout=timeout) as r:
            raw = r.read() if max_body is None else r.read(max_body)
            el = (time.perf_counter() - t0) * 1000
            return Resp(r.status, dict(r.headers), raw, el)
    except urllib.error.HTTPError as e:
        raw = b""
        try:
            raw = e.read()
        except Exception:
            pass
        el = (time.perf_counter() - t0) * 1000
        return Resp(e.code, dict(e.headers or {}), raw, el)
    except socket.timeout:
        return Resp(None, {}, b"", (time.perf_counter() - t0) * 1000, "timeout:socket")
    except ssl.SSLError as e:
        return Resp(None, {}, b"", (time.perf_counter() - t0) * 1000, f"ssl:{e.__class__.__name__}:{e}")
    except urllib.error.URLError as e:
        reason = getattr(e, "reason", e)
        if isinstance(reason, ssl.SSLError):
            return Resp(None, {}, b"", (time.perf_counter() - t0) * 1000,
                        f"ssl:{reason.__class__.__name__}:{reason}")
        if isinstance(reason, (socket.timeout, TimeoutError)):
            return Resp(None, {}, b"", (time.perf_counter() - t0) * 1000, "timeout:urlerror")
        return Resp(None, {}, b"", (time.perf_counter() - t0) * 1000, f"net:{reason}")
    except TimeoutError:
        return Resp(None, {}, b"", (time.perf_counter() - t0) * 1000, "timeout:builtin")
    except Exception as e:  # noqa: BLE001 - 验证工具必须把所有失败都变成数据
        return Resp(None, {}, b"", (time.perf_counter() - t0) * 1000, f"{e.__class__.__name__}:{e}")


def get(url, **kw):
    return request("GET", url, **kw)


def post(url, body=None, **kw):
    return request("POST", url, body=body, **kw)


def put(url, body=None, **kw):
    return request("PUT", url, body=body, **kw)


def port_open(host, port, timeout=1.0):
    s = socket.socket()
    s.settimeout(timeout)
    try:
        s.connect((host, port))
        return True
    except Exception:
        return False
    finally:
        s.close()


def wait_http(url, *, timeout=20.0, interval=0.2, **kw):
    """轮询直到有 HTTP 响应（任意状态码都算通），返回 Resp 或 None。"""
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = get(url, timeout=2.0, **kw)
        if last.status is not None:
            return last
        time.sleep(interval)
    return last
