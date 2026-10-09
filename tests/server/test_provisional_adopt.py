"""A4 → A2 的「认领」语义：先到的 provisional run 不能被重复建一个。

真机现象（2026-10-09）：
    客户端先起心跳线程、后提交 run.register，于是 `client.clock_skew` 事件先经
    `/runs/by-client-id/<id>/batches` 发出 → 服务端 A4 自动建了 provisional run（project 未知 → default）；
    随后 `run.register`（project=cp0-verify）用 `(project, client_run_id)` 匹配不到它，**又建了一个**。
    结果每次训练都会在 default 里留下一个同名的空 run。

正确语义：正式 register 到达时，若存在**同一 client_run_id 且 provisional** 的 run，就认领它
（更新 project/run_name，provisional=false），run_id 不变，先前落的数据保留。
"""

import uuid

from conftest import auth, envelope, metric_record, new_node, register_run


def _runs_with_client_run_id(client, client_run_id: str) -> list[dict]:
    runs = client.get("/api/v1/runs?limit=200").json()["runs"]
    return [r for r in runs if r.get("client_run_id") == client_run_id]


def test_register_adopts_provisional_run_instead_of_duplicating(client):
    node_id, token = new_node(client)
    client_run_id = f"cr-{uuid.uuid4().hex[:8]}"
    project = f"proj-{uuid.uuid4().hex[:6]}"

    # ① 先来一条批次（不带 project）→ A4 自动建 provisional run（落 default）
    env = envelope("train", [metric_record(1, 1)], node_id=node_id)
    resp = client.post(f"/api/v1/runs/by-client-id/{client_run_id}/batches",
                       json=env, headers=auth(token))
    assert resp.status_code == 200, resp.text

    provisional = _runs_with_client_run_id(client, client_run_id)
    assert len(provisional) == 1, "前置条件：应只有一个 provisional run"
    assert provisional[0]["provisional"] is True
    assert provisional[0]["project"] == "default"
    adopted_id = provisional[0]["run_id"]

    # ② 正式 register 到达 → 必须**认领**，不得新建
    reg = register_run(client, token, node_id=node_id, project=project,
                       run_name="verify-adopt", client_run_id=client_run_id)

    assert reg["run_id"] == adopted_id, "register 新建了 run，而不是认领 provisional run"
    assert reg.get("created") is False

    after = _runs_with_client_run_id(client, client_run_id)
    assert len(after) == 1, f"同一 client_run_id 出现 {len(after)} 个 run（真机 bug 复发）"
    assert after[0]["run_id"] == adopted_id
    assert after[0]["provisional"] is False, "认领后 provisional 必须转 false"
    assert after[0]["project"] == project, "认领后 project 必须更新为正式值"
    assert after[0]["run_name"] == "verify-adopt"

    # ③ 认领前落的数据必须还在（run_id 不变 → 数据自然保留）
    metrics = client.get(f"/api/v1/runs/{adopted_id}/metrics?streams=train").json()
    series = metrics.get("streams", {}).get("train") or []
    points = [p for s in series for p in s["points"]]
    assert points and points[0][0] == 1, "认领后原有指标点丢失"


def test_register_then_batches_still_single_run(client):
    """反向顺序（先 register 再批次）也必须只有一个 run。"""
    node_id, token = new_node(client)
    reg = register_run(client, token, node_id=node_id, run_name="verify-normal")
    client_run_id = None
    for r in client.get("/api/v1/runs?limit=200").json()["runs"]:
        if r["run_id"] == reg["run_id"]:
            client_run_id = r.get("client_run_id")
    assert client_run_id
    env = envelope("train", [metric_record(1, 1)], node_id=node_id)
    assert client.post(f"/api/v1/runs/{reg['run_id']}/batches", json=env,
                       headers=auth(token)).status_code == 200
    assert len(_runs_with_client_run_id(client, client_run_id)) == 1
