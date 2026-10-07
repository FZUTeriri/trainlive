"""归档端点 M1–M10：空间闸门 / 白名单 / lease / 分块上传 / 独立复核 / 幂等。"""
from __future__ import annotations

import os
import uuid

import pytest

from app.db import queries as Q
from conftest import (ADMIN, asset_record, auth, envelope, new_node, register_run, send_batch)


@pytest.fixture()
def sandbox(client, tmp_path, monkeypatch):
    """把归档根指到临时目录（默认白名单只有这里）。

    功能测试里把空间闸门放开（guard=0），空间闸门本身由
    `test_m1_insufficient_space_gate` 单独覆盖 —— 否则小容量 tmpfs 会先失败。
    """
    root = tmp_path / "archive"
    root.mkdir()
    monkeypatch.setenv("TRAINLIVE_ARCHIVE_ROOT", str(root))
    monkeypatch.setenv("TRAINLIVE_ARCHIVE_ROOTS", str(root))
    monkeypatch.setenv("TRAINLIVE_ARCHIVE_SPACE_GUARD", "0")
    return root


def _seed_asset(client, *, node_id=None, path="/save_path/iter_0000010",
                size_bytes=33 * 1024 ** 3, completeness=None, file_count=137):
    node_id, token = new_node(client, prefix="ar") if node_id is None else (node_id, None)
    if token is None:
        raise AssertionError("token required")
    run = register_run(client, token, node_id=node_id)
    rec = asset_record(node_id=node_id, path=path, size_bytes=size_bytes,
                       file_count=file_count)
    if completeness is not None:
        rec["completeness"] = completeness
    send_batch(client, token, run["run_id"], envelope("asset", [rec], node_id=node_id))
    asset = client.get(f"/api/v1/runs/{run['run_id']}/assets").json()["assets"][0]
    return node_id, token, run, asset


# --------------------------------------------------------------------------- M1
def test_m1_create_job_and_precheck(client, sandbox):
    node_id, token, run, asset = _seed_asset(client)
    resp = client.post("/api/v1/archive/jobs", json={"asset_id": asset["asset_id"],
                                                     "target_root": str(sandbox)})
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["state"] == "queued"
    assert body["precheck"]["ok"] is True
    assert body["target_path"].startswith(str(sandbox))
    assert body["target_path"].endswith("0010-checkpoint.dcp")

    again = client.post("/api/v1/archive/jobs", json={"asset_id": asset["asset_id"],
                                                      "target_root": str(sandbox)})
    assert again.status_code == 200 and again.json()["created"] is False
    assert again.json()["job_id"] == body["job_id"]


def test_m1_insufficient_space_gate(client, sandbox, monkeypatch):
    """F6：`free - needed > 20% × total` 不满足 → 409 且不入队。"""
    node_id, token, run, asset = _seed_asset(client)
    monkeypatch.setenv("TRAINLIVE_ARCHIVE_SPACE_GUARD", "100000")  # 不可能满足
    resp = client.post("/api/v1/archive/jobs", json={"asset_id": asset["asset_id"],
                                                     "target_root": str(sandbox)})
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "insufficient_space"
    # 该资产没有任何作业入队（列表里可能有其它测试的作业，必须按资产过滤）
    jobs = client.get(f"/api/v1/archive/jobs?asset_id={asset['asset_id']}").json()["jobs"]
    assert jobs == []
    # 资产状态不应被改成 queued
    assets = client.get(f"/api/v1/runs/{run['run_id']}/assets").json()["assets"]
    assert assets[0]["archive"]["state"] == "none"


def test_m1_target_root_whitelist(client, sandbox, tmp_path):
    node_id, token, run, asset = _seed_asset(client)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    resp = client.post("/api/v1/archive/jobs", json={"asset_id": asset["asset_id"],
                                                     "target_root": str(outside)})
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "path_not_allowed"


def test_m1_delete_source_requires_confirmation(client, sandbox):
    node_id, token, run, asset = _seed_asset(client)
    resp = client.post("/api/v1/archive/jobs", json={
        "asset_id": asset["asset_id"], "target_root": str(sandbox), "delete_source": True})
    # 没有管理员 token → 401
    assert resp.status_code == 401
    resp = client.post("/api/v1/archive/jobs", headers=ADMIN, json={
        "asset_id": asset["asset_id"], "target_root": str(sandbox), "delete_source": True})
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "confirmation_required"


# --------------------------------------------------------------------------- M2 lease
def test_m2_lease_requires_node_token_and_is_exclusive(client, sandbox):
    node_id, token, run, asset = _seed_asset(client)
    client.post("/api/v1/archive/jobs", json={"asset_id": asset["asset_id"],
                                              "target_root": str(sandbox)})
    assert client.get("/api/v1/archive/jobs?lease=true").status_code == 401

    leased = client.get(f"/api/v1/archive/jobs?lease=true&node_id={node_id}", headers=auth(token)).json()
    assert len(leased["jobs"]) == 1
    job = leased["jobs"][0]
    assert job["state"] == "leased" and job["lease_token"] and job["attempts"] == 1

    # 已被租走 → 第二次领取为空（SKIP LOCKED + 状态机）
    again = client.get(f"/api/v1/archive/jobs?lease=true&node_id={node_id}", headers=auth(token)).json()
    assert again["jobs"] == []


# --------------------------------------------------------------------------- M6/M7/M8 端到端
def test_m6_m7_m8_push_upload_end_to_end(client, sandbox):
    # 目标清单必须与源清单一致，否则服务端复核会（正确地）判 failed
    payload = b"checkpoint-shard-content"
    node_id, token, run, asset = _seed_asset(client, size_bytes=len(payload), file_count=1)
    job = client.post("/api/v1/archive/jobs", json={"asset_id": asset["asset_id"],
                                                    "target_root": str(sandbox)}).json()
    client.get("/api/v1/archive/jobs?lease=true&node_id=" + node_id, headers=auth(token))

    relpath = "iter_0000010/shard_000.bin"
    up1 = client.put(f"/api/v1/archive/jobs/{job['job_id']}/files?relpath={relpath}&offset=0",
                     content=payload[:10], headers=auth(token))
    assert up1.status_code == 200 and up1.json()["next_offset"] == 10
    up2 = client.put(f"/api/v1/archive/jobs/{job['job_id']}/files?relpath={relpath}&offset=10",
                     content=payload[10:], headers=auth(token))
    assert up2.json()["next_offset"] == len(payload)

    fin = client.post(f"/api/v1/archive/jobs/{job['job_id']}/files/finalize",
                      json={"relpath": relpath, "size_bytes": len(payload)},
                      headers=auth(token))
    assert fin.status_code == 200

    prog = client.post(f"/api/v1/archive/jobs/{job['job_id']}/progress",
                       json={"bytes_done": len(payload), "files_done": 1,
                             "rate_bps": 1024, "eta_s": 0, "log_tail": ["done"]},
                       headers=auth(token))
    assert prog.json()["cancel_requested"] is False

    complete = client.post(f"/api/v1/archive/jobs/{job['job_id']}/complete",
                           json={"ok": True}, headers=auth(token))
    assert complete.status_code == 200, complete.text
    assert complete.json()["ok"] is True and complete.json()["state"] == "archived"
    target = os.path.join(str(sandbox), *job["target_path"].split(os.sep)[-2:])
    assert os.path.isfile(os.path.join(target, relpath))

    assets = client.get(f"/api/v1/runs/{run['run_id']}/assets").json()["assets"]
    assert assets[0]["archive"]["state"] == "archived"
    assert assets[0]["archive"]["target_path"] == job["target_path"]


def test_m8_rejects_missing_or_mismatched_target(client, sandbox):
    """服务端独立复核：目标目录不存在/文件数不符 → failed，不允许客户端自说自话。"""
    node_id, token, run, asset = _seed_asset(client, size_bytes=100, file_count=1)
    job = client.post("/api/v1/archive/jobs", json={"asset_id": asset["asset_id"],
                                                    "target_root": str(sandbox)}).json()
    client.get(f"/api/v1/archive/jobs?lease=true&node_id={node_id}", headers=auth(token))
    result = client.post(f"/api/v1/archive/jobs/{job['job_id']}/complete",
                         json={"ok": True}, headers=auth(token)).json()
    assert result["ok"] is False and result["state"] == "failed"
    assert client.get(f"/api/v1/archive/jobs/{job['job_id']}").json()["state"] == "failed"


def test_m6_path_traversal_rejected(client, sandbox):
    node_id, token, run, asset = _seed_asset(client, size_bytes=10)
    job = client.post("/api/v1/archive/jobs", json={"asset_id": asset["asset_id"],
                                                    "target_root": str(sandbox)}).json()
    for relpath in ("../../../etc/passwd", "/etc/passwd", "a/../../b"):
        resp = client.put(
            f"/api/v1/archive/jobs/{job['job_id']}/files",
            params={"relpath": relpath, "offset": 0},
            content=b"x", headers=auth(token))
        assert resp.status_code == 403, relpath
        assert resp.json()["error"]["code"] == "path_not_allowed"


def test_m6_content_range_offset_supported(client, sandbox):
    node_id, token, run, asset = _seed_asset(client, size_bytes=10)
    job = client.post("/api/v1/archive/jobs", json={"asset_id": asset["asset_id"],
                                                    "target_root": str(sandbox)}).json()
    resp = client.put(f"/api/v1/archive/jobs/{job['job_id']}/files?relpath=a.bin",
                      content=b"0123456789",
                      headers={**auth(token), "Content-Range": "bytes 0-9/10"})
    assert resp.status_code == 200 and resp.json()["next_offset"] == 10


def test_m4_cancel_and_m5_retry(client, sandbox):
    node_id, token, run, asset = _seed_asset(client, size_bytes=10)
    job = client.post("/api/v1/archive/jobs", json={"asset_id": asset["asset_id"],
                                                    "target_root": str(sandbox)}).json()
    assert client.post(f"/api/v1/archive/jobs/{job['job_id']}/cancel").status_code == 401
    canceled = client.post(f"/api/v1/archive/jobs/{job['job_id']}/cancel", headers=ADMIN)
    assert canceled.status_code == 200 and canceled.json()["job"]["state"] == "canceled"

    retried = client.post(f"/api/v1/archive/jobs/{job['job_id']}/retry", headers=ADMIN, json={})
    assert retried.status_code == 200 and retried.json()["job"]["state"] == "queued"
    assert retried.json()["job"]["lease_owner"] is None


# --------------------------------------------------------------------------- M9/M10
def test_m9_m10_assets_and_models(client, sandbox):
    node_id, token, run, asset = _seed_asset(client)
    listed = client.get("/api/v1/assets?kind=checkpoint.dcp").json()
    assert listed["assets"] and listed["assets"][0]["asset_id"] == asset["asset_id"]
    models = client.get("/api/v1/models").json()
    assert models["models"] and models["models"][0]["family"] == "Qwen3.6-35B-A3B"
    assert models["archive_usage"]["quota_bytes"] == 1099511627776

    usage = client.get("/api/v1/archive/usage").json()
    assert usage["root"] == str(sandbox)
    assert usage["fs_free_bytes"] > 0


def test_verify_helper_reports_manifest(tmp_path):
    root = tmp_path / "t"
    (root / "iter_1").mkdir(parents=True)
    (root / "iter_1" / "a.bin").write_bytes(b"abc")
    job = {"target_path": str(root), "target_root": str(root),
           "source_manifest": {"file_count": 1, "total_bytes": 3}}
    report = Q.verify_job_target(job)
    assert report["ok"] is True and report["manifest"]["file_count"] == 1

    job_bad = dict(job, source_manifest={"file_count": 2, "total_bytes": 3})
    assert Q.verify_job_target(job_bad)["ok"] is False
