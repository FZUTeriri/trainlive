"""数据集端点 M11–M16 与只读文件查看器：路径白名单是安全红线（`..`/符号链接逃逸必须 403）。"""
from __future__ import annotations

import json
import os
import uuid

from conftest import auth, new_node


def _dataset_body(node_id: str, path: str, *, role: str = "train", name: str = "ds",
                  dataset_id: str | None = None) -> dict:
    return {
        "type": "dataset.register", "record_id": str(uuid.uuid4()),
        "dataset_id": dataset_id or str(uuid.uuid4()),
        "seq": 1, "ts": "2026-10-08T00:00:00+00:00", "ts_unix_ms": 1791388800000, "mono_ns": 1,
        "stream": "dataset",
        "name": name, "role": role, "format": "json", "path": path,
        "location": {"node_id": node_id, "storage": "local"},
        "file_count": 1, "size_bytes": 100, "sha256": "e" * 64, "num_samples": 3,
        "schema": {"fields": [{"name": "messages", "type": "array<object>"}]},
        "meta": {"split": "train", "license": None}, "tags": ["unit"], "previewable": True,
    }


def _allow(monkeypatch, *paths):
    monkeypatch.setenv("TRAINLIVE_PREVIEW_ROOTS", os.pathsep.join(str(p) for p in paths))


# --------------------------------------------------------------------------- M11–M14
def test_m11_to_m14_register_and_files(client, tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "train.json").write_text(json.dumps({"messages": []}), encoding="utf-8")
    (data_dir / "val.json").write_text("[]", encoding="utf-8")
    _allow(monkeypatch, tmp_path)

    node_id, token = new_node(client)
    unique = uuid.uuid4().hex[:8]
    body = _dataset_body(node_id, str(data_dir), name=f"ds-{unique}")
    created = client.post("/api/v1/datasets", json=body, headers=auth(token))
    assert created.status_code == 200 and created.json()["created"] is True

    again = client.post("/api/v1/datasets", json=body, headers=auth(token))
    assert again.json()["created"] is False

    listed = client.get(f"/api/v1/datasets?role=train&q={unique}").json()["datasets"]
    assert len(listed) == 1, f"按唯一名字过滤应只命中 1 条，实际 {len(listed)}"
    dataset_id = listed[0]["dataset_id"]
    detail = client.get(f"/api/v1/datasets/{dataset_id}").json()
    assert detail["meta"]["split"] == "train" and detail["schema"]["fields"][0]["name"] == "messages"

    files = client.get(f"/api/v1/datasets/{dataset_id}/files").json()
    assert files["available"] is True
    assert {e["relpath"] for e in files["entries"]} == {"train.json", "val.json"}
    assert client.get("/api/v1/datasets/nope").status_code == 404


def test_m14_unavailable_when_path_outside_whitelist(client, tmp_path, monkeypatch):
    data_dir = tmp_path / "hidden"
    data_dir.mkdir()
    (data_dir / "x.json").write_text("[]", encoding="utf-8")
    _allow(monkeypatch, tmp_path / "other")
    node_id, token = new_node(client)
    dataset_id = client.post("/api/v1/datasets", json=_dataset_body(node_id, str(data_dir)),
                             headers=auth(token)).json()["dataset_id"]
    files = client.get(f"/api/v1/datasets/{dataset_id}/files").json()
    assert files["available"] is False and "outside allowed roots" in files["reason"]


# --------------------------------------------------------------------------- M15
def test_m15_preview_json_and_yaml(client, tmp_path, monkeypatch):
    yaml_file = tmp_path / "train.yaml"
    yaml_file.write_text("training:\n  val_interval: 0\n  lr: 1.0e-5\n", encoding="utf-8")
    json_file = tmp_path / "meta.json"
    json_file.write_text(json.dumps({"a": 1}), encoding="utf-8")
    _allow(monkeypatch, tmp_path)

    yaml_resp = client.get("/api/v1/files/preview", params={"path": str(yaml_file)}).json()
    assert yaml_resp["kind"] == "yaml" and "val_interval: 0" in yaml_resp["text"]
    assert yaml_resp["truncated"] is False and yaml_resp["total_bytes"] > 0

    json_resp = client.get("/api/v1/files/preview",
                           params={"path": str(json_file), "kind": "auto"}).json()
    assert json_resp["language"] == "json" and json.loads(json_resp["text"]) == {"a": 1}

    paged = client.get("/api/v1/files/preview",
                       params={"path": str(yaml_file), "offset": 10, "limit": 5}).json()
    assert paged["truncated"] is True and paged["bytes_returned"] == 5


def test_m15_whitelist_blocks_traversal_and_symlink(client, tmp_path, monkeypatch):
    """安全红线：`..`、绝对路径越界、符号链接逃逸 → 403 path_not_allowed。"""
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    inside = allowed / "ok.yaml"
    inside.write_text("a: 1\n", encoding="utf-8")
    outside = tmp_path / "secret.yaml"
    outside.write_text("password: hunter2\n", encoding="utf-8")
    _allow(monkeypatch, allowed)

    assert client.get("/api/v1/files/preview",
                      params={"path": str(inside)}).status_code == 200

    for bad in (str(outside),
                str(allowed / ".." / "secret.yaml"),
                "/etc/passwd",
                str(allowed) + "/../secret.yaml"):
        resp = client.get("/api/v1/files/preview", params={"path": bad})
        assert resp.status_code == 403, bad
        assert resp.json()["error"]["code"] == "path_not_allowed"

    link = allowed / "link.yaml"
    try:
        os.symlink(outside, link)
    except OSError:  # pragma: no cover - 平台不支持符号链接时跳过
        return
    resp = client.get("/api/v1/files/preview", params={"path": str(link)})
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "path_not_allowed"

    dir_link = allowed / "dirlink"
    os.symlink(tmp_path, dir_link)
    assert client.get("/api/v1/files/list", params={"path": str(dir_link)}).status_code == 403


def test_m15_missing_file_404(client, tmp_path, monkeypatch):
    _allow(monkeypatch, tmp_path)
    resp = client.get("/api/v1/files/preview", params={"path": str(tmp_path / "nope.yaml")})
    assert resp.status_code == 404


# --------------------------------------------------------------------------- M16
def test_m16_list_directory(client, tmp_path, monkeypatch):
    (tmp_path / "sub").mkdir()
    (tmp_path / "a.yaml").write_text("x: 1\n", encoding="utf-8")
    _allow(monkeypatch, tmp_path)
    payload = client.get("/api/v1/files/list", params={"path": str(tmp_path)}).json()
    names = {e["name"]: e["type"] for e in payload["entries"]}
    assert names["sub"] == "dir" and names["a.yaml"] == "file"
    assert client.get("/api/v1/files/list",
                      params={"path": str(tmp_path / "a.yaml")}).status_code == 404


# --------------------------------------------------------------------------- XSS 面
def test_preview_returns_plain_text_not_html(client, tmp_path, monkeypatch):
    """服务端不做高亮、不当 HTML —— 返回体是纯文本，转义责任在前端。"""
    nasty = tmp_path / "nasty.json"
    nasty.write_text(json.dumps({"name": "<script>alert(1)</script>"}), encoding="utf-8")
    _allow(monkeypatch, tmp_path)
    resp = client.get("/api/v1/files/preview", params={"path": str(nasty)})
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/json")
    assert "<script>" in resp.json()["text"]
