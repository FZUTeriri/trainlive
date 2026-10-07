"""`tlive-admin runs purge` 的安全性 / 级联完整性 / 可审计性测试。

覆盖（task 要求）：
- 造 2 个 run（其中一个带 metrics/hw/events/assets）→ purge 一个 → 另一个完好、被删的关联行全为 0；
- **默认 dry-run**；`--apply` 必须配 `--confirm-purge-runs`；
- 无过滤条件 → 拒绝；
- 进行中的归档作业 → 默认拒绝，`--force-with-jobs` 才删；
- 输出含删除前后的行数对比（可审计）。
"""
from __future__ import annotations

import uuid

import pytest
from psycopg.types.json import Jsonb

from app import admin
from app import tlive_admin
from app.db import pool
from app.models import records as R
from conftest import (auth, envelope, event_record, hw_record, metric_record, new_node,
                      register_run, send_batch)

SCOPED_TABLES = ("metric_points", "hw_samples", "hw_rollup_1m", "events", "assets",
                 "archive_jobs", "ingest_batches", "client_sessions", "sys_snapshots", "blobs")


def _count(table: str, where: str = "TRUE", params: tuple = ()) -> int:
    with pool.connect() as conn, conn.cursor() as cur:
        return cur.execute(f"SELECT count(*) AS n FROM {table} WHERE {where}", params).fetchone()["n"]


def _build_victim_and_keeper(client):
    """victim：metrics + hw + events + asset（另含 rollup/批台账/会话）；keeper：最小 run。"""
    node_id, token = new_node(client, prefix="purge")
    victim_project = f"purge-victim-{uuid.uuid4().hex[:6]}"
    keeper_project = f"purge-keeper-{uuid.uuid4().hex[:6]}"

    victim = register_run(client, token, node_id=node_id, project=victim_project,
                          run_name="to-be-purged")
    session = f"s-{uuid.uuid4().hex[:8]}"
    send_batch(client, token, victim["run_id"],
               envelope("train", [metric_record(1, 1), metric_record(2, 2)],
                        node_id=node_id, session_id=session))
    send_batch(client, token, victim["run_id"],
               envelope("hw", [hw_record(i, 10 + i, node_id=node_id, card_count=4)
                               for i in range(1, 4)], node_id=node_id, session_id=session))
    send_batch(client, token, victim["run_id"],
               envelope("events", [event_record(20, "checkpoint.saved", step=2)],
                        node_id=node_id, session_id=session))
    asset = {
        "type": "asset.register", "record_id": str(uuid.uuid4()), "seq": 21,
        "ts": R.iso_from_ms(R.now_ms()), "ts_unix_ms": R.now_ms(), "mono_ns": 21000,
        "stream": "asset", "asset_id": str(uuid.uuid4()), "kind": "checkpoint.dcp",
        "name": "iter_0000002", "step": 2, "path": f"/save_path/purge-{uuid.uuid4().hex[:6]}",
        "location": {"node_id": node_id, "storage": "local"}, "size_bytes": 4096,
        "file_count": 1, "manifest": {"file_count": 1, "total_bytes": 4096},
        "tags": {},
    }
    send_batch(client, token, victim["run_id"],
               envelope("asset", [asset], node_id=node_id, session_id=session))
    # blobs（配置原文）与 sys.snapshot 也各来一条，验证无外键表同样被清
    client.post(f"/api/v1/runs/{victim['run_id']}/blobs?kind=config.yaml",
                content=b"training:\n  val_interval: 0\n", headers=auth(token))
    snapshot = {
        "type": "sys.snapshot", "record_id": str(uuid.uuid4()), "seq": 22,
        "ts": R.iso_from_ms(R.now_ms()), "ts_unix_ms": R.now_ms(), "mono_ns": 22000,
        "stream": "sys", "node_id": node_id, "snapshot_id": str(uuid.uuid4()),
        "host": {"hostname": "purge-host", "os": "openEuler", "arch": "aarch64"},
        "accelerator": {"model": "Ascend 910B4", "count": 4},
    }
    send_batch(client, token, victim["run_id"],
               envelope("sys", [snapshot], node_id=node_id, session_id=session))

    keeper = register_run(client, token, node_id=node_id, project=keeper_project,
                          run_name="keep-me")
    send_batch(client, token, keeper["run_id"],
               envelope("train", [metric_record(1, 1)], node_id=node_id,
                        session_id=f"s-{uuid.uuid4().hex[:8]}"))
    return victim, keeper, victim_project, keeper_project, node_id, token


def _assert_no_orphans(run_id: str) -> None:
    """被删 run 在**所有**按 run_id 关联的表里都不应剩行（外键 + 显式删除双保险）。"""
    for table in SCOPED_TABLES:
        if table == "archive_jobs":
            orphans = _count(
                "archive_jobs j", "EXISTS (SELECT 1 FROM assets a WHERE a.asset_id = j.asset_id "
                "AND a.run_id = %s)", (run_id,))
        else:
            orphans = _count(table, "run_id = %s", (run_id,))
        assert orphans == 0, f"{table} 仍残留 {orphans} 行孤儿数据（run {run_id[:8]}…）"


# --------------------------------------------------------------------------- 主体
def test_purge_one_run_keeps_the_other(client):
    victim, keeper, victim_project, keeper_project, node_id, token = _build_victim_and_keeper(client)

    # 前置：victim 的关联数据确实存在
    assert _count("metric_points", "run_id = %s", (victim["run_id"],)) > 0
    assert _count("hw_samples", "run_id = %s", (victim["run_id"],)) == 3
    assert _count("hw_rollup_1m", "run_id = %s", (victim["run_id"],)) >= 1
    assert _count("events", "run_id = %s", (victim["run_id"],)) == 1
    assert _count("assets", "run_id = %s", (victim["run_id"],)) == 1
    assert _count("blobs", "run_id = %s", (victim["run_id"],)) == 1
    assert _count("sys_snapshots", "run_id = %s", (victim["run_id"],)) == 1
    keeper_metrics = _count("metric_points", "run_id = %s", (keeper["run_id"],))
    assert keeper_metrics > 0

    # ① 默认 dry-run：一行都不删
    dry = admin.purge_runs(projects=[victim_project])
    assert dry["dry_run"] is True and dry["matched"] == 1
    assert all(count == 0 for count in dry["deleted"].values())
    assert _count("runs", "run_id = %s", (victim["run_id"],)) == 1
    assert _count("metric_points", "run_id = %s", (victim["run_id"],)) > 0

    # ② 真删需要显式确认
    with pytest.raises(admin.PurgeRefused):
        admin.purge_runs(projects=[victim_project], apply=True)               # 无 confirm
    with pytest.raises(admin.PurgeRefused):
        admin.purge_runs(projects=[victim_project], apply=True, confirm="yes")  # confirm 不对
    assert _count("runs", "run_id = %s", (victim["run_id"],)) == 1

    # ③ apply + confirm
    report = admin.purge_runs(projects=[victim_project], apply=True,
                              confirm=admin.CONFIRM_PHRASE)
    assert report["dry_run"] is False and report["matched"] == 1
    assert report["deleted"]["runs"] == 1
    assert report["deleted"]["metric_points"] > 0
    assert report["deleted"]["hw_samples"] == 3
    assert report["deleted"]["hw_rollup_1m"] >= 1
    assert report["deleted"]["events"] == 1
    assert report["deleted"]["assets"] == 1
    assert report["deleted"]["blobs"] == 1
    assert report["deleted"]["sys_snapshots"] == 1
    assert report["before_counts"]["metric_points"] > report["after_counts"]["metric_points"]

    # ④ 级联干净：victim 全清、keeper 完好
    assert _count("runs", "run_id = %s", (victim["run_id"],)) == 0
    _assert_no_orphans(victim["run_id"])
    assert _count("runs", "run_id = %s", (keeper["run_id"],)) == 1
    assert _count("metric_points", "run_id = %s", (keeper["run_id"],)) == keeper_metrics
    assert _count("metric_points", "run_id = %s", (victim["run_id"],)) == 0

    # ⑤ 报告是人读的（含前后对比）
    text = admin.format_report(report)
    assert "APPLY" in text and "表行数对比" in text and "metric_points" in text


def test_purge_requires_at_least_one_filter(client):
    with pytest.raises(admin.PurgeRefused):
        admin.purge_runs()                       # 无任何过滤条件
    with pytest.raises(admin.PurgeRefused):
        admin.purge_runs(apply=True, confirm=admin.CONFIRM_PHRASE)
    with pytest.raises(admin.PurgeRefused):
        admin.list_runs()


def test_purge_by_run_id_and_before_filter(client):
    victim, keeper, victim_project, keeper_project, _node, _token = _build_victim_and_keeper(client)

    # before = 一天前 → 刚建的 run 都不匹配
    past = R.now_ms() - 86_400_000
    assert admin.purge_runs(before_ms=past)["matched"] == 0
    # before = 一小时后 → 两个都匹配（用 run_id 限定只删 victim）
    future = R.now_ms() + 3_600_000
    dry = admin.purge_runs(run_ids=[victim["run_id"]], before_ms=future)
    assert dry["matched"] == 1 and dry["targets"][0]["run_id"] == victim["run_id"]

    report = admin.purge_runs(run_ids=[victim["run_id"]], apply=True,
                              confirm=admin.CONFIRM_PHRASE)
    assert report["deleted"]["runs"] == 1
    assert _count("runs", "run_id = %s", (keeper["run_id"],)) == 1


def test_purge_refuses_while_archive_job_active(client, tmp_path, monkeypatch):
    root = tmp_path / "arch"
    root.mkdir()
    monkeypatch.setenv("TRAINLIVE_ARCHIVE_ROOT", str(root))
    monkeypatch.setenv("TRAINLIVE_ARCHIVE_ROOTS", str(root))
    monkeypatch.setenv("TRAINLIVE_ARCHIVE_SPACE_GUARD", "0")

    victim, keeper, victim_project, _kp, _n, _t = _build_victim_and_keeper(client)
    asset_id = client.get(f"/api/v1/runs/{victim['run_id']}/assets").json()["assets"][0]["asset_id"]
    job = client.post("/api/v1/archive/jobs", json={"asset_id": asset_id,
                                                    "target_root": str(root)})
    assert job.status_code == 201, job.text

    with pytest.raises(admin.PurgeRefused) as excinfo:
        admin.purge_runs(projects=[victim_project], apply=True, confirm=admin.CONFIRM_PHRASE)
    assert "归档作业" in excinfo.value.reason
    assert _count("runs", "run_id = %s", (victim["run_id"],)) == 1     # 拒绝后原样保留

    forced = admin.purge_runs(projects=[victim_project], apply=True, confirm=admin.CONFIRM_PHRASE,
                              force_with_jobs=True)
    assert forced["deleted"]["archive_jobs"] == 1
    assert forced["warnings"], "强制删除时必须有警告"
    assert _count("runs", "run_id = %s", (victim["run_id"],)) == 0
    _assert_no_orphans(victim["run_id"])
    assert _count("runs", "run_id = %s", (keeper["run_id"],)) == 1


def test_purge_detaches_datasets_without_deleting_them(client):
    """数据集是独立登记表：解除与 run 的关联，但**不删条目**。"""
    victim, keeper, victim_project, _kp, node_id, token = _build_victim_and_keeper(client)
    dataset_id = str(uuid.uuid4())
    body = {
        "type": "dataset.register", "record_id": str(uuid.uuid4()), "seq": 1,
        "ts": R.iso_from_ms(R.now_ms()), "ts_unix_ms": R.now_ms(), "mono_ns": 1,
        "stream": "dataset", "dataset_id": dataset_id, "name": "purge-ds", "role": "train",
        "format": "json", "path": f"/data/purge-{uuid.uuid4().hex[:6]}.json",
        "location": {"node_id": node_id, "storage": "local"}, "sha256": "f" * 64,
        "previewable": True,
    }
    assert client.post("/api/v1/datasets", json=body, headers=auth(token)).status_code == 200
    with pool.connect() as conn, conn.cursor() as cur:
        cur.execute("UPDATE datasets SET run_id = %s WHERE dataset_id = %s",
                    (victim["run_id"], dataset_id))

    report = admin.purge_runs(projects=[victim_project], apply=True,
                              confirm=admin.CONFIRM_PHRASE)
    assert report["deleted"]["datasets_detached"] == 1
    assert _count("datasets", "dataset_id = %s", (dataset_id,)) == 1        # 条目仍在
    assert _count("datasets", "dataset_id = %s AND run_id IS NULL", (dataset_id,)) == 1


# --------------------------------------------------------------------------- CLI
def test_cli_list_and_purge_flow(client, capsys):
    victim, keeper, victim_project, _kp, _n, _t = _build_victim_and_keeper(client)

    assert tlive_admin.main(["runs", "list", "--project", victim_project]) == tlive_admin.EXIT_OK
    out = capsys.readouterr().out
    assert "命中 run: 1 个" in out and victim["run_id"] in out

    # dry-run（默认）
    assert tlive_admin.main(["runs", "purge", "--project", victim_project]) == tlive_admin.EXIT_OK
    out = capsys.readouterr().out
    assert "DRY-RUN" in out and "dry-run 结束" in out
    assert _count("runs", "run_id = %s", (victim["run_id"],)) == 1

    # --apply 缺确认 → 退出码 3（拒绝），且不删
    code = tlive_admin.main(["runs", "purge", "--project", victim_project, "--apply"])
    assert code == tlive_admin.EXIT_REFUSED
    assert "拒绝执行" in capsys.readouterr().err
    assert _count("runs", "run_id = %s", (victim["run_id"],)) == 1

    # 无过滤 → 拒绝
    assert tlive_admin.main(["runs", "purge", "--apply",
                             "--confirm-purge-runs"]) == tlive_admin.EXIT_REFUSED
    assert "拒绝执行" in capsys.readouterr().err

    # 正常执行
    code = tlive_admin.main(["runs", "purge", "--project", victim_project, "--apply",
                            "--confirm-purge-runs", "--json"])
    assert code == tlive_admin.EXIT_OK
    payload = capsys.readouterr().out
    assert '"dry_run": false' in payload and '"runs": 1' in payload
    assert _count("runs", "run_id = %s", (victim["run_id"],)) == 0
    assert _count("runs", "run_id = %s", (keeper["run_id"],)) == 1

    # 非法 --before 格式 → argparse 报错（退出码 2）
    with pytest.raises(SystemExit) as excinfo:
        tlive_admin.main(["runs", "purge", "--before", "2026/10/08", "--apply",
                          "--confirm-purge-runs"])
    assert excinfo.value.code == 2


def test_cli_parse_before_requires_timezone():
    assert tlive_admin._parse_before("2026-10-08T00:00:00+08:00") == 1791388800000
    # 无时区视作 UTC（避免"看起来删了但差 8 小时"）
    assert tlive_admin._parse_before("2026-10-08T00:00:00") == 1791417600000
    assert tlive_admin._parse_before(None) is None
