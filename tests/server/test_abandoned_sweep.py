"""服务端收尾巡检（reaper）：幽灵 run / 滞留归档作业的收敛。

生产实测 bug（2026-10-20，cpu75 实例）：库里 17 条 run 永远停在 running
（最长 9.4 天）、5 个归档作业永远停在 queued，主页「正在运行」区块与
/models 因此永久显示「疑似失联 / 排队中」的幽灵任务；另外节点级硬件采集的
哨兵 run（project=__node_monitor__）也会混进 run 列表与统计。

本文件覆盖：
  1. 断心跳超过阈值的 running ⇒ aborted（时长冻结在最后一次心跳 + note 事件留痕）；
  2. 新鲜 running / 终态 run 不受影响；
  3. 迟到 run.finish 仍能覆盖 aborted（误判自愈，docs/02 §7.5 的恢复路径）；
  4. 哨兵 project：不进 list_runs / list_projects / get_stats，收尾巡检不碰它，
     但按 project 显式点名时仍可查到（排查用）；
  5. 滞留归档作业（queued / 租约早过期）⇒ failed，且不碰在传的作业。
"""
from __future__ import annotations

import uuid

import pytest

from app import collector_pull as CP
from app import maintenance
from app.db import pool
from app.db import queries as Q
from app.models import records as R
from conftest import ADMIN, asset_record, auth, envelope, new_node, register_run, send_batch

HOUR_MS = 3600_000
SENTINEL = CP.NODE_LEVEL_PROJECT


# --------------------------------------------------------------------- 工具
def _age_run(run_id: str, *, heartbeat_ago_ms: int, started_ago_ms: int | None = None,
             status: str = "running") -> int:
    """把 run 的心跳（必要时连 started_at）推到过去，返回新的心跳毫秒。"""
    now = R.now_ms()
    hb = now - heartbeat_ago_ms
    with pool.connect() as conn, conn.cursor() as cur:
        if started_ago_ms is None:
            cur.execute("UPDATE runs SET last_heartbeat_ms = %s, status = %s WHERE run_id = %s",
                        (hb, status, run_id))
        else:
            cur.execute(
                "UPDATE runs SET last_heartbeat_ms = %s, started_at_ms = %s, status = %s "
                "WHERE run_id = %s", (hb, now - started_ago_ms, status, run_id))
    return hb


def _run_row(run_id: str) -> dict:
    with pool.connect() as conn, conn.cursor() as cur:
        return cur.execute("SELECT * FROM runs WHERE run_id = %s", (run_id,)).fetchone()


def _events(run_id: str) -> list[dict]:
    with pool.connect() as conn, conn.cursor() as cur:
        return cur.execute(
            "SELECT kind, severity, message, payload FROM events WHERE run_id = %s "
            "ORDER BY srv_seq", (run_id,)).fetchall()


def _job_row(job_id: str) -> dict:
    with pool.connect() as conn, conn.cursor() as cur:
        return cur.execute("SELECT * FROM archive_jobs WHERE job_id = %s", (job_id,)).fetchone()


def _seed_asset(client, *, node_id: str, token: str, run_id: str) -> dict:
    rec = asset_record(node_id=node_id, path="/save_path/iter_0000010")
    send_batch(client, token, run_id, envelope("asset", [rec], node_id=node_id))
    assets = client.get(f"/api/v1/runs/{run_id}/assets").json()["assets"]
    return assets[0]


@pytest.fixture()
def sandbox(client, tmp_path, monkeypatch):
    """归档根指到临时目录并把空间闸门放开（作业创建的前置条件）。"""
    root = tmp_path / "archive"
    root.mkdir()
    monkeypatch.setenv("TRAINLIVE_ARCHIVE_ROOT", str(root))
    monkeypatch.setenv("TRAINLIVE_ARCHIVE_ROOTS", str(root))
    monkeypatch.setenv("TRAINLIVE_ARCHIVE_SPACE_GUARD", "0")
    return root


# --------------------------------------------------------------- 1. run 收尾
def test_reap_stuck_running_run_freezes_duration_and_emits_note(client):
    node_id, token = new_node(client, prefix="rp")
    run = register_run(client, token, node_id=node_id)
    hb = _age_run(run["run_id"], heartbeat_ago_ms=7 * HOUR_MS, started_ago_ms=8 * HOUR_MS)

    # 先 dry-run：什么都不该写
    dry = Q.reap_abandoned_runs(abandon_ms=6 * HOUR_MS, dry_run=True)
    assert dry["count"] >= 1
    assert _run_row(run["run_id"])["status"] == "running"

    out = Q.reap_abandoned_runs(abandon_ms=6 * HOUR_MS)
    assert any(item["run_id"] == run["run_id"] for item in out["reaped"])

    row = _run_row(run["run_id"])
    assert row["status"] == "aborted"
    # 时长冻结在**最后一次心跳**（不是 now，否则「已中止」的时长会继续长）
    assert row["finished_at_ms"] == hb
    assert row["last_heartbeat_ms"] == hb
    assert abs(float(row["duration_s"]) - 3600.0) < 5
    assert (row["summary"] or {}).get("reason") == "server_reaped"
    assert row["finish_count"] >= 1

    notes = [e for e in _events(run["run_id"])
             if (e["payload"] or {}).get("reason") == "server_reaped"]
    assert notes, "收尾必须留痕（note 事件）"
    assert notes[0]["severity"] == "warn"          # kind 枚举不新增，走既有 note
    assert "服务端收尾" in notes[0]["message"]


def test_reap_leaves_fresh_running_and_terminal_runs_alone(client):
    node_id, token = new_node(client, prefix="rf")
    fresh = register_run(client, token, node_id=node_id)
    _age_run(fresh["run_id"], heartbeat_ago_ms=5_000)            # 5 s 前还在心跳

    old_but_finished = register_run(client, token, node_id=node_id)
    _age_run(old_but_finished["run_id"], heartbeat_ago_ms=9 * HOUR_MS, status="finished")

    Q.reap_abandoned_runs(abandon_ms=6 * HOUR_MS)
    assert _run_row(fresh["run_id"])["status"] == "running"
    assert _run_row(old_but_finished["run_id"])["status"] == "finished"


def test_late_finish_still_overrides_reaped_status(client):
    """收尾误判可自愈：客户端迟到（或恢复后）的 run.finish 必须覆盖 aborted。"""
    node_id, token = new_node(client, prefix="rl")
    run = register_run(client, token, node_id=node_id)
    _age_run(run["run_id"], heartbeat_ago_ms=7 * HOUR_MS, started_ago_ms=8 * HOUR_MS)
    Q.reap_abandoned_runs(abandon_ms=6 * HOUR_MS)
    assert _run_row(run["run_id"])["status"] == "aborted"

    now = R.now_ms()
    body = {
        "type": "run.finish", "record_id": str(uuid.uuid4()), "seq": 99,
        "ts": R.iso_from_ms(now), "ts_unix_ms": now, "mono_ns": 99_000,
        "status": "finished", "finished_at": R.iso_from_ms(now),
        "finished_at_unix_ms": now, "last_step": 40, "duration_s": 7200.0,
        "exit_code": 0,
    }
    resp = client.post(f"/api/v1/runs/{run['run_id']}/finish", json=body, headers=auth(token))
    assert resp.status_code == 200, resp.text
    assert _run_row(run["run_id"])["status"] == "finished"


def test_reap_abandoned_returns_both_sections(client):
    out = Q.reap_abandoned()
    assert {"now_ms", "runs", "jobs"} <= set(out)
    assert "count" in out["runs"] and "count" in out["jobs"]
    swept = maintenance.sweep_once()
    # 巡检入口与查询函数返回同一形状（巡检只多打日志）
    assert {"now_ms", "runs", "jobs"} <= set(swept)
    assert swept["now_ms"] > 0


# ----------------------------------------------------- 2. 哨兵 project 的处理
def test_sentinel_project_is_hidden_but_reachable_when_asked(client):
    run_id = CP.ensure_node_monitor_run()
    assert run_id == CP.NODE_LEVEL_RUN_ID
    # 造一个真实训练 run 作对照
    node_id, token = new_node(client, prefix="nn")
    real = register_run(client, token, node_id=node_id)

    listed = Q.list_runs(limit=500)
    ids = [r["run_id"] for r in listed["runs"]]
    assert real["run_id"] in ids
    assert CP.NODE_LEVEL_RUN_ID not in ids, "哨兵 run 不该出现在 run 列表里"

    explicit = Q.list_runs(project=[SENTINEL], limit=500)
    assert [r["run_id"] for r in explicit["runs"]] == [CP.NODE_LEVEL_RUN_ID]

    assert SENTINEL not in [p["project"] for p in Q.list_projects()]


def test_sentinel_project_excluded_from_stats_and_reaper(client):
    CP.ensure_node_monitor_run()
    _age_run(CP.NODE_LEVEL_RUN_ID, heartbeat_ago_ms=30 * 24 * HOUR_MS)  # 30 天没心跳

    stats = Q.get_stats(window="30d")
    with pool.connect() as conn, conn.cursor() as cur:
        sentinel_total = cur.execute(
            "SELECT count(*) AS n FROM runs WHERE project = %s", (SENTINEL,)).fetchone()["n"]
    assert sentinel_total == 1
    # 统计口径与 list_runs 一致：哨兵不算训练 run（get_stats 不崩且不计入运行中列表）
    assert isinstance(stats, dict) and "runs_running" in stats
    running_ids = [r["run_id"] for r in Q.list_runs(status="running", limit=500)["runs"]]
    assert CP.NODE_LEVEL_RUN_ID not in running_ids

    out = Q.reap_abandoned_runs(abandon_ms=6 * HOUR_MS)
    assert all(item["run_id"] != CP.NODE_LEVEL_RUN_ID for item in out["reaped"])
    assert _run_row(CP.NODE_LEVEL_RUN_ID)["status"] == "running"


def test_ensure_node_monitor_run_refreshes_heartbeat(client):
    run_id = CP.ensure_node_monitor_run()
    stale = _age_run(run_id, heartbeat_ago_ms=30 * 24 * HOUR_MS)
    CP.ensure_node_monitor_run()
    row = _run_row(run_id)
    assert row["last_heartbeat_ms"] > stale, "每次采集都要刷新哨兵 run 的心跳"
    assert row["last_heartbeat_ms"] >= R.now_ms() - 60_000
    assert row["status"] == "running"


# ------------------------------------------------------------ 3. 归档作业过期
def test_expire_stuck_queued_job(client, sandbox):
    node_id, token = new_node(client, prefix="aj")
    run = register_run(client, token, node_id=node_id)
    asset = _seed_asset(client, node_id=node_id, token=token, run_id=run["run_id"])
    created = client.post("/api/v1/archive/jobs",
                          json={"asset_id": asset["asset_id"], "target_root": str(sandbox)})
    assert created.status_code == 201, created.text
    job_id = created.json()["job_id"]

    with pool.connect() as conn, conn.cursor() as cur:
        cur.execute("UPDATE archive_jobs SET created_at_ms = %s WHERE job_id = %s",
                    (R.now_ms() - 7 * HOUR_MS, job_id))

    out = Q.expire_abandoned_jobs(abandon_ms=6 * HOUR_MS)
    assert any(item["job_id"] == job_id for item in out["expired"])
    row = _job_row(job_id)
    assert row["state"] == "failed"
    assert "server_reaped" in (row["error"] or "")
    assert row["finished_at_ms"] is not None

    # 资产上的归档状态同步（避免「作业失败但资产还显示排队」）
    fresh = client.get(f"/api/v1/runs/{run['run_id']}/assets").json()["assets"][0]
    assert fresh["archive"]["state"] == "failed"


def test_expire_skips_fresh_queue_and_untouched_verifying(client, sandbox):
    node_id, token = new_node(client, prefix="af")
    run = register_run(client, token, node_id=node_id)
    asset = _seed_asset(client, node_id=node_id, token=token, run_id=run["run_id"])
    fresh = client.post("/api/v1/archive/jobs",
                        json={"asset_id": asset["asset_id"], "target_root": str(sandbox)})
    assert fresh.status_code == 201
    job_id = fresh.json()["job_id"]

    # 在传的作业（verifying）即使很老也不能被判失败：它有人正在执行
    with pool.connect() as conn, conn.cursor() as cur:
        cur.execute("UPDATE archive_jobs SET state = 'verifying', created_at_ms = %s "
                    "WHERE job_id = %s", (R.now_ms() - 10 * HOUR_MS, job_id))

    Q.expire_abandoned_jobs(abandon_ms=6 * HOUR_MS)
    assert _job_row(job_id)["state"] == "verifying"
