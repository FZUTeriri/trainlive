"""鉴权头回归：**每一个会发 HTTP 的公开方法都必须带 `Authorization: Bearer`**。

真机缺陷：`transport.capabilities()` 没传 header，而 `request()` 当时也不兜底 →
doctor 的 capabilities 项恒 401（同一个 token 用 curl 调同一端点是 200）。
本文件用「要求 Bearer 的 mock 服务端」+ 方法清单对拍，保证以后新增端点不会再漏。
"""

from __future__ import annotations

import json

import pytest

from trainlive.config import Config
from trainlive.transport import Transport


@pytest.fixture
def auth_server(mock_server):
    return mock_server(require_auth=True)


def _transport(cfg, url, tmp_path) -> Transport:
    tok = tmp_path / "token"
    tok.write_text("tok-abc\n")
    cfg = cfg(server=url, token_file=str(tok))
    return Transport(cfg)


def _auths(srv) -> list:
    with srv.record_lock:
        return [r["headers"].get("authorization") for r in srv.requests]


def test_capabilities_carries_bearer(auth_server, tmp_cfg, tmp_path):
    tr = _transport(tmp_cfg, auth_server.url, tmp_path)
    try:
        r = tr.capabilities()
        assert r.ok, "capabilities 必须 200（历史 bug：恒 401）"
        assert _auths(auth_server) == ["Bearer tok-abc"]
    finally:
        tr.close()


def test_every_http_method_sends_bearer(auth_server, tmp_cfg, tmp_path):
    """方法清单对拍：新增会发 HTTP 的方法时必须同步加进这个清单。"""
    tr = _transport(tmp_cfg, auth_server.url, tmp_path)
    try:
        tr.capabilities()
        tr.get_time()
        tr.healthz()
        tr.post_register({"type": "run.register", "seq": 1})
        tr.post_batch(b'{"x":1}', run_id="run-1")
        tr.post_heartbeat("run-1", {"type": "run.heartbeat", "seq": 1})
        tr.post_finish("run-1", {"type": "run.finish", "seq": 1})
    finally:
        tr.close()
    auths = _auths(auth_server)
    assert len(auths) == 7, "应发 7 个请求，实际 %d" % len(auths)
    assert all(a == "Bearer tok-abc" for a in auths), "有请求漏了 Bearer：%s" % auths


def test_public_http_methods_are_covered():
    """`Transport` 上所有公开 HTTP 方法都必须出现在上面的清单里（防新增遗漏）。"""
    covered = {"request", "get_time", "sync_clock", "post_register", "post_batch",
               "post_heartbeat", "post_finish", "healthz", "capabilities",
               "headers", "token", "close", "ssl_context"}
    public = {n for n in dir(Transport) if not n.startswith("_")}
    missing = public - covered
    assert not missing, "这些公开方法没被鉴权对拍覆盖：%s" % missing


def test_no_token_no_authorization_header(mock_server, tmp_cfg, tmp_path):
    """没有 token 时不得伪造 Authorization 头（服务端会 401，但请求本身要干净）。"""
    srv = mock_server(require_auth=True)
    cfg = tmp_cfg(server=srv.url, token_file=str(tmp_path / "missing-token"))
    tr = Transport(cfg)
    try:
        r = tr.capabilities()
        assert r.status == 401
        assert _auths(srv) == [None]
    finally:
        tr.close()


def test_doctor_capabilities_ok_and_zero_fail(auth_server, tmp_cfg, tmp_path, capsys):
    """CLI 级：doctor 对着"要求 Bearer"的服务端必须 capabilities OK 且 FAIL=0。"""
    from trainlive.__main__ import main
    tok = tmp_path / "token"
    tok.write_text("tok-abc\n")
    ca = tmp_path / "ca.crt"
    ca.write_text("-----BEGIN CERTIFICATE-----\nfake\n-----END CERTIFICATE-----\n")
    rc = main(["doctor", "--server", auth_server.url, "--node", "cp0",
               "--token-file", str(tok), "--ca-bundle", str(ca),
               "--buffer-dir", str(tmp_path / "buf"), "--skip-hw", "--json"])
    out = capsys.readouterr().out
    data = json.loads(out)
    checks = {r["check"]: r["ok"] for r in data["results"]}
    assert checks.get("capabilities") is True, "capabilities 必须通过（历史 bug：恒 401）"
    assert checks.get("healthz") is True
    assert rc == 0 and data["ok"] is True, "doctor 应 FAIL=0：%s" % data["results"]
