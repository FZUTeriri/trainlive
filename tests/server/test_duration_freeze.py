"""时长冻结（bug 修复回归）：run 结束后 duration **不得**再随 now() 增长。

用户报告："训练页有些训练的时长即使失败了，它的训练时长还在更新当中。
它的训练时长停止于训练结束或者是训练失败的那一刻。"

实测根因（2026-10-10，线上 run `probe-r2-20261010_050421`）：
  该 run status=failed，`finished_at_ms=1791609660260`、`duration_s=977.457`，
  但页面显示 **997.78s 且在增长** —— 因为展示层用
  `COALESCE(duration_s, (COALESCE(finished_at_ms, now) - started_at_ms)/1000)`
  在 `duration_s` 为 NULL 时**回落到 now()**。

本文件覆盖三类终结路径：
  1. 正常 finish（带 duration_s）→ 时长恒定；
  2. finish 缺 duration_s → 由服务端兜底算出并**落库**（不再每次现算）；
  3. finish 缺 finished_at_ms → 必须用服务端时刻兜底，**绝不写 NULL**；
  4. 终态后仍到达的心跳 → **不得**推进 last_heartbeat_ms / last_step。
"""
from __future__ import annotations

import time

from app.db import pool
from app.models import records as R
from conftest import (auth, envelope, metric_record, new_node, register_run, send_batch)


def _finish_record(seq: int, status: str, *, started_at_ms=None, duration_s=None,
                   finished_at_ms=None, counters=None):
    """手工构造 run.finish（可刻意省略 duration_s / finished_at_ms 复现缺陷）。"""
    ms = finished_at_ms if finished_at_ms is not None else R.now_ms()
    rec = {
        "type": "run.finish",
        "record_id": R.new_id(),
        "seq": int(seq),
        "ts": R.iso_from_ms(ms),
        "ts_unix_ms": ms,
        "mono_ns": time.monotonic_ns(),
        "status": status,
        "exit_code": 1 if status == "failed" else 0,
        "finished_at": R.iso_from_ms(ms),
        "finished_at_unix_ms": ms,
        "final": {"last_step": 10, "total_steps": 100, "best_metric": None},
        "summary": {},
        "counters": dict(counters or {}),
    }
    if duration_s is not None:
        rec["duration_s"] = duration_s
    return rec


def _db_duration(run_id: str):
    with pool.connect() as conn, conn.cursor() as cur:
        row = cur.execute(
            "SELECT status, duration_s, finished_at_ms, last_heartbeat_ms, last_step, started_at_ms "
            "FROM runs WHERE run_id = %s", (run_id,)).fetchone()
    return row


# ------------------------------------------------------------------ 1. 正常 finish
def test_duration_frozen_after_normal_finish(client):
    """带 duration_s 的 finish ⇒ 时长恒定，多次读取不增长。"""
    node_id, token = new_node(client, prefix="dur")
    run = register_run(client, token, node_id=node_id, total_steps=100)
    started = R.now_ms() - 60_000

    send_batch(client, token, run["run_id"], envelope("train", [
        metric_record(10, 11, {"train/loss": 0.5}, ts_ms=R.now_ms())], node_id=node_id))
    send_batch(client, token, run["run_id"], envelope(
        "run", [_finish_record(20, "finished", started_at_ms=started, duration_s=60.0)],
        node_id=node_id))

    first = client.get("/api/v1/runs/" + run["run_id"]).json()["duration_s"]
    time.sleep(0.6)
    second = client.get("/api/v1/runs/" + run["run_id"]).json()["duration_s"]
    assert first == second, f"时长在终态后仍变化：{first} → {second}"
    assert float(first) == 60.0


# --------------------------------------------------- 2. finish 缺 duration_s（关键）
def test_duration_frozen_when_finish_lacks_duration(client):
    """finish **不带** duration_s ⇒ 服务端必须落库算出终值，展示不得回落到 now()。

    这是线上 failed run 的真实形状（duration_s 曾为 NULL → 页面每次刷新涨）。
    """
    node_id, token = new_node(client, prefix="durnd")
    run = register_run(client, token, node_id=node_id, total_steps=100)
    # 注册时刻由服务端写入，这里读回真实 started_at_ms 再构造 finish（保证断言有据）
    started = int(_db_duration(run["run_id"])["started_at_ms"])
    finished_at = started + 30_000

    # 刻意不传 duration_s
    send_batch(client, token, run["run_id"], envelope(
        "run", [_finish_record(20, "failed", started_at_ms=started, finished_at_ms=finished_at)],
        node_id=node_id))

    row = _db_duration(run["run_id"])
    assert row["status"] == "failed"
    # 关键：必须落库（非 NULL），不再由展示层现算
    assert row["duration_s"] is not None, "finish 缺 duration_s 时服务端未兜底落库"

    first = client.get("/api/v1/runs/" + run["run_id"]).json()["duration_s"]
    time.sleep(0.6)
    second = client.get("/api/v1/runs/" + run["run_id"]).json()["duration_s"]
    assert first == second, f"时长在失败后仍增长：{first} → {second}"
    assert abs(float(first) - 30.0) < 2.0, f"时长应≈30s，实际 {first}"


# --------------------------------------------- 3. 终态一定有时间锚点（永不 NULL）
def test_finish_always_writes_finished_at_ms(client):
    """终态 run 的 finished_at_ms / duration_s **必须非 NULL**。

    契约（models/records.py `_validate_finish`）要求 run.finish 必带
    `finished_at_unix_ms`，所以"缺该字段"的批次会被**拒收**（正确行为，见第 3b 条）。
    这里验证**合法 finish** 一定落库时间锚点 + 时长，保证展示/排序不会回落到 now()。
    """
    node_id, token = new_node(client, prefix="durnf")
    run = register_run(client, token, node_id=node_id, total_steps=100)
    started = int(_db_duration(run["run_id"])["started_at_ms"])
    finished_at = started + 5_000
    send_batch(client, token, run["run_id"], envelope(
        "run", [_finish_record(20, "aborted", started_at_ms=started, finished_at_ms=finished_at)],
        node_id=node_id))

    row = _db_duration(run["run_id"])
    assert row["status"] == "aborted"
    assert row["finished_at_ms"] is not None, "终态 run 的 finished_at_ms 写成 NULL（时长会随 now 增长）"
    assert row["duration_s"] is not None, "终态 run 的 duration_s 写成 NULL"
    assert abs(float(row["duration_s"]) - 5.0) < 2.0


# ------------------------------- 3b. 契约要求 finished_at_unix_ms（缺则拒收，不静默）
def test_finish_without_finished_ts_is_rejected_not_silently_null(client):
    """缺 finished_at_unix_ms 的 finish 应被**拒收**（而不是静默写入 NULL 锚点）。"""
    node_id, token = new_node(client, prefix="durrej")
    run = register_run(client, token, node_id=node_id, total_steps=100)
    rec = _finish_record(20, "failed", started_at_ms=R.now_ms() - 5_000)
    rec.pop("finished_at_unix_ms")
    rec.pop("finished_at")

    resp = client.post("/api/v1/runs/" + run["run_id"] + "/finish", json=rec,
                       headers=auth(token))
    assert resp.status_code >= 400, "缺 finished_at_unix_ms 的 finish 未被拒收"
    row = _db_duration(run["run_id"])
    assert row["status"] != "failed", "被拒的 finish 不应改变 run 状态"


# ------------------------------------------------- 4. 终态后心跳不得推进时间戳
def test_heartbeat_after_terminal_does_not_move_timestamps(client):
    """终态后到达的迟到心跳：不得改 last_heartbeat_ms / last_step（线上曾晚 417s）。"""
    node_id, token = new_node(client, prefix="hbterm")
    run = register_run(client, token, node_id=node_id, total_steps=100)
    started = int(_db_duration(run["run_id"])["started_at_ms"])
    finished_at = started + 20_000

    send_batch(client, token, run["run_id"], envelope(
        "run", [_finish_record(20, "failed", started_at_ms=started,
                               duration_s=20.0, finished_at_ms=finished_at)],
        node_id=node_id))
    before = _db_duration(run["run_id"])

    # 终态之后再来一条心跳（模拟 sidecar 收尾期的迟到上报）
    hb = {
        "type": "run.heartbeat", "record_id": R.new_id(), "seq": 21,
        "ts": R.iso_from_ms(R.now_ms()), "ts_unix_ms": R.now_ms(),
        "mono_ns": time.monotonic_ns(), "status": "failed",
        "counters": {}, "progress": {"last_step": 999, "total_steps": 100},
    }
    send_batch(client, token, run["run_id"], envelope("run", [hb], node_id=node_id))

    after = _db_duration(run["run_id"])
    assert after["last_heartbeat_ms"] == before["last_heartbeat_ms"], \
        "终态后心跳推进了 last_heartbeat_ms（会造成时长/存活时间错乱）"
    assert after["last_step"] == before["last_step"], "终态后心跳推进了 last_step"
    assert after["status"] == "failed", "终态被心跳改回 running"


# ------------------------------------------------- 5. 列表排序口径与展示一致
def test_list_duration_matches_detail_and_is_stable(client):
    """Q1 列表的 duration 与详情一致，且终态后多次请求不增长（排序口径同源）。"""
    node_id, token = new_node(client, prefix="dursort")
    run = register_run(client, token, node_id=node_id, total_steps=100)
    started = int(_db_duration(run["run_id"])["started_at_ms"])
    finished_at = started + 45_000
    send_batch(client, token, run["run_id"], envelope(
        "run", [_finish_record(20, "failed", started_at_ms=started,
                               finished_at_ms=finished_at)],       # 无 duration_s
        node_id=node_id))

    project = run.get("project") or ""
    listing = client.get("/api/v1/runs?project=" + project + "&sort=duration&order=desc").json()
    row = next(r for r in listing["runs"] if r["run_id"] == run["run_id"])
    detail = client.get("/api/v1/runs/" + run["run_id"]).json()

    assert abs(float(row["duration_s"]) - float(detail["duration_s"])) < 0.01, \
        f"列表与详情时长口径不一致：{row['duration_s']} vs {detail['duration_s']}"
    assert abs(float(detail["duration_s"]) - 45.0) < 2.0, \
        f"时长应为 45s 左右，实际 {detail['duration_s']}"

    time.sleep(0.6)
    listing2 = client.get("/api/v1/runs?project=" + project + "&sort=duration&order=desc").json()
    row2 = next(r for r in listing2["runs"] if r["run_id"] == run["run_id"])
    assert float(row2["duration_s"]) == float(row["duration_s"]), "列表时长排序值仍在增长"


# ------------------------- 6. 线上真实形状：终态 duration_s=NULL + finished_at_ms=NULL
def test_legacy_terminal_row_with_null_duration_stays_frozen(client):
    """**复现线上 bug 的精确形状**（run probe-r2-20261010_050421）。

    线上那行：status=failed, duration_s=NULL, finished_at_ms=NULL,
    last_heartbeat_ms 比 started 晚 ~1415s。展示层落在 `now()` 分支 → 每次刷新都涨。

    这里直接把 DB 改成该形状（绕过契约校验，模拟历史/异常数据），
    断言：终态下展示时长**必须冻结**（用最后心跳），且多次请求完全一致。
    """
    node_id, token = new_node(client, prefix="legacy")
    run = register_run(client, token, node_id=node_id, total_steps=100)
    started = int(_db_duration(run["run_id"])["started_at_ms"])
    hb = started + 100_000          # 最后心跳比 started 晚 100s

    with pool.connect() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE runs SET status='failed', duration_s=NULL, finished_at_ms=NULL, "
            "last_heartbeat_ms=%s WHERE run_id=%s", (hb, run["run_id"]))

    first = client.get("/api/v1/runs/" + run["run_id"]).json()["duration_s"]
    time.sleep(0.8)
    second = client.get("/api/v1/runs/" + run["run_id"]).json()["duration_s"]

    # 冻结判据：两次完全一致（buggy 版本每次都会涨 ~0.8s）
    assert first == second, f"终态时长仍在增长（bug 未修）：{first} → {second}"
    # 且锚定在最后心跳（100s），而不是 now()
    assert abs(float(first) - 100.0) < 1.0, f"应冻结在最后心跳≈100s，实际 {first}"

    # 排序口径同样冻结
    project = run.get("project") or ""
    l1 = client.get("/api/v1/runs?project=" + project + "&sort=duration&order=desc").json()
    r1 = next(r for r in l1["runs"] if r["run_id"] == run["run_id"])
    time.sleep(0.8)
    l2 = client.get("/api/v1/runs?project=" + project + "&sort=duration&order=desc").json()
    r2 = next(r for r in l2["runs"] if r["run_id"] == run["run_id"])
    assert float(r1["duration_s"]) == float(r2["duration_s"]), \
        f"列表排序用的时长仍在增长：{r1['duration_s']} → {r2['duration_s']}"

    # 非终态对照组：running 且无 finished_at_ms ⇒ 必须**继续**实时增长
    node2, token2 = new_node(client, prefix="running2")
    run2 = register_run(client, token2, node_id=node2, total_steps=100)
    a = client.get("/api/v1/runs/" + run2["run_id"]).json()["duration_s"]
    time.sleep(0.8)
    b = client.get("/api/v1/runs/" + run2["run_id"]).json()["duration_s"]
    assert float(b) > float(a), "running run 的时长应当继续增长（修复不得误伤实时计时）"
