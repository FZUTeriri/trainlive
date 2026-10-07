"""纯标准库 HTTPS 客户端（自签 CA / Bearer / 重试 / 分块流式 PUT）。

为什么不用 ``requests``
-----------------------
节点侧（CP0）**无公网 PyPI**，装包需 cpu75 中转；归档 agent 必须零依赖随客户端包分发。
自签证书的已知坑：``requests`` 用 certifi 自带 bundle、不读系统信任库，表现为长时间挂起
（urllib3 重试退避掩盖 SSL 报错）。这里显式构造 ``ssl.SSLContext``，并给出
``--ca-file`` / ``REQUESTS_CA_BUNDLE`` / ``SSL_CERT_FILE`` 三种来源。
"""

from __future__ import annotations

import http.client
import json as _json
import os
import random
import socket
import ssl
import time
import urllib.parse
from typing import Any, Callable, Dict, Iterator, Optional, Tuple

USER_AGENT = "trainlive-archiver/0.1.0"

RETRY_STATUS = frozenset((408, 425, 429, 500, 502, 503, 504))


class ApiError(Exception):
    """服务端返回的 4xx/5xx（或网络层重试耗尽）。"""

    def __init__(self, status: int, code: Optional[str] = None, message: Optional[str] = None,
                 *, body: Any = None, retry_after: Optional[float] = None, path: str = "") -> None:
        self.status = int(status)
        self.code = code
        self.message = message or code or ("HTTP %d" % status)
        self.body = body
        self.retry_after = retry_after
        self.path = path
        super().__init__("HTTP %d %s %s: %s" % (status, path, code or "", self.message))

    @property
    def retryable(self) -> bool:
        return self.status in RETRY_STATUS or self.status >= 500


class Response:
    __slots__ = ("status", "headers", "body", "path")

    def __init__(self, status: int, headers: Dict[str, str], body: bytes, path: str) -> None:
        self.status = status
        self.headers = headers
        self.body = body
        self.path = path

    def json(self) -> Any:
        if not self.body:
            return None
        return _json.loads(self.body.decode("utf-8"))

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace")


def default_ca_file() -> Optional[str]:
    """CA 来源优先级：显式 ``--ca-file`` > ``TRAINLIVE_CA_FILE`` >
    ``REQUESTS_CA_BUNDLE`` > ``SSL_CERT_FILE``。"""
    for name in ("TRAINLIVE_CA_FILE", "REQUESTS_CA_BUNDLE", "SSL_CERT_FILE"):
        val = os.environ.get(name)
        if val and os.path.exists(val):
            return val
    return None


def build_ssl_context(ca_file: Optional[str] = None, *, insecure: bool = False) -> ssl.SSLContext:
    if insecure:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    cafile = ca_file or default_ca_file()
    if cafile:
        ctx = ssl.create_default_context(cafile=cafile)
    else:
        ctx = ssl.create_default_context()
    # 内部部署使用 TLSv1.2/1.3（与 nginx 一致）
    try:
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    except (AttributeError, ValueError):  # pragma: no cover - 老版本 Python
        pass
    return ctx


class HttpClient:
    """极简 HTTP(S) 客户端：连接按请求建立（归档 agent 调用频率低，不做连接池）。"""

    def __init__(self, base_url: str, *, token: Optional[str] = None,
                 basic_auth: Optional[Tuple[str, str]] = None,
                 ca_file: Optional[str] = None, insecure: bool = False,
                 timeout: float = 30.0, retries: int = 5,
                 logger: Optional[Callable[..., None]] = None,
                 extra_headers: Optional[Dict[str, str]] = None) -> None:
        parsed = urllib.parse.urlsplit(base_url if "://" in base_url else "https://" + base_url)
        if parsed.scheme not in ("http", "https"):
            raise ValueError("unsupported scheme: %s" % parsed.scheme)
        self.scheme = parsed.scheme
        self.host = parsed.hostname or "127.0.0.1"
        self.port = parsed.port or (443 if self.scheme == "https" else 80)
        self.base_path = parsed.path.rstrip("/")
        self.token = token
        self.basic_auth = basic_auth
        self.ca_file = ca_file
        self.insecure = insecure
        self.timeout = timeout
        self.retries = max(0, int(retries))
        self.log = logger or (lambda *a, **k: None)
        self.extra_headers = dict(extra_headers or {})
        self._ctx: Optional[ssl.SSLContext] = None

    # -- 内部 ---------------------------------------------------------------
    @property
    def ssl_context(self) -> ssl.SSLContext:
        if self._ctx is None:
            self._ctx = build_ssl_context(self.ca_file, insecure=self.insecure)
        return self._ctx

    def _connect(self, timeout: Optional[float] = None) -> http.client.HTTPConnection:
        t = self.timeout if timeout is None else timeout
        if self.scheme == "https":
            return http.client.HTTPSConnection(self.host, self.port, timeout=t, context=self.ssl_context)
        return http.client.HTTPConnection(self.host, self.port, timeout=t)

    def _headers(self, extra: Optional[Dict[str, str]] = None, *, body_len: Optional[int] = None) -> Dict[str, str]:
        h = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Connection": "close",
        }
        if self.token:
            h["Authorization"] = "Bearer %s" % self.token
        elif self.basic_auth:
            import base64
            raw = ("%s:%s" % self.basic_auth).encode("utf-8")
            h["Authorization"] = "Basic " + base64.b64encode(raw).decode("ascii")
        if body_len is not None:
            h["Content-Length"] = str(body_len)
        h.update(self.extra_headers)
        if extra:
            h.update(extra)
        return h

    @staticmethod
    def _read_response(resp: http.client.HTTPResponse, path: str) -> Response:
        body = resp.read()
        headers = {k.lower(): v for k, v in resp.getheaders()}
        return Response(int(resp.status), headers, body, path)

    def _sleep_backoff(self, attempt: int, retry_after: Optional[float] = None) -> None:
        if retry_after is not None and retry_after >= 0:
            delay = min(retry_after, 60.0)
        else:
            delay = min(0.5 * (2 ** attempt), 30.0) * (1.0 + random.random() * 0.25)
        self.log("retry in %.1fs (attempt %d/%d)", delay, attempt + 1, self.retries, level="warn")
        time.sleep(delay)

    # -- 公开 API -----------------------------------------------------------
    def request(self, method: str, path: str, *, json_body: Any = None,
                data: Optional[bytes] = None, headers: Optional[Dict[str, str]] = None,
                timeout: Optional[float] = None) -> Response:
        """发一个（小体积）请求；对网络错误与 5xx/429 自动退避重试。"""
        url = self.base_path + path
        payload: Optional[bytes] = None
        hdrs = dict(headers or {})
        if json_body is not None:
            payload = _json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        elif data is not None:
            payload = data
        last_exc: Optional[BaseException] = None
        for attempt in range(self.retries + 1):
            conn = None
            try:
                conn = self._connect(timeout)
                conn.request(method, url, body=payload,
                             headers=self._headers(hdrs, body_len=len(payload) if payload is not None else None))
                resp = self._read_response(conn.getresponse(), path)
                if resp.status in RETRY_STATUS and attempt < self.retries:
                    ra = resp.headers.get("retry-after")
                    self._sleep_backoff(attempt, float(ra) if ra and ra.isdigit() else None)
                    continue
                if resp.status >= 400:
                    raise self._api_error(resp)
                return resp
            except ApiError:
                raise
            except (OSError, socket.timeout, http.client.HTTPException) as exc:
                last_exc = exc
                if attempt >= self.retries:
                    break
                self._sleep_backoff(attempt)
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
        raise ApiError(0, "network_error", str(last_exc), path=path)

    @staticmethod
    def _api_error(resp: Response) -> ApiError:
        code = None
        message = None
        try:
            obj = resp.json()
            if isinstance(obj, dict):
                code = obj.get("code") or obj.get("error")
                message = obj.get("message") or obj.get("detail") or obj.get("error")
        except Exception:
            message = (resp.text or "")[:300] or None
        ra = resp.headers.get("retry-after")
        return ApiError(resp.status, code if isinstance(code, str) else None,
                        message if isinstance(message, str) else None, body=resp.body,
                        retry_after=float(ra) if ra and ra.replace(".", "", 1).isdigit() else None,
                        path=resp.path)

    def stream_put(self, path: str, chunks: Iterator[bytes], *, total_size: int,
                   extra_headers: Optional[Dict[str, str]] = None,
                   timeout: Optional[float] = None) -> Response:
        """流式 PUT（``Content-Length`` 已知，非 chunked）。

        分块上传时由调用方保证 ``chunks`` 恰好产生 ``total_size`` 字节。
        网络中断抛 ``ApiError(0, 'network_error')``，由调用方按 offset 续传。
        """
        url = self.base_path + path
        hdrs = self._headers(extra_headers, body_len=total_size)
        conn = self._connect(timeout if timeout is not None else max(self.timeout, 120.0))
        try:
            conn.putrequest("PUT", url, skip_accept_encoding=True)
            for k, v in hdrs.items():
                conn.putheader(k, v)
            conn.endheaders()
            sent = 0
            for block in chunks:
                if not block:
                    continue
                conn.send(block)
                sent += len(block)
            if sent != total_size:
                raise ApiError(0, "client_short_body",
                               "produced %d bytes, Content-Length said %d" % (sent, total_size), path=path)
            resp = self._read_response(conn.getresponse(), path)
            if resp.status >= 400:
                raise self._api_error(resp)
            return resp
        except ApiError:
            raise
        except (OSError, socket.timeout, http.client.HTTPException) as exc:
            raise ApiError(0, "network_error", str(exc), path=path) from exc
        finally:
            try:
                conn.close()
            except Exception:
                pass
