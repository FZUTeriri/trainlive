"""服务端收尾巡检（reaper）的后台执行器。

为什么放在 API 进程里（而不是 cron 容器）：幽灵任务直接影响页面可读性，
必须在「≤ 一个巡检间隔」（默认 60 s）内收敛；cron 容器是每天 03:30 跑一次
（deploy/cron/run-scheduler.sh），间隔太长。两者不冲突：cron 仍负责备份与保留策略。

实现要点：
  * psycopg 是同步的 ⇒ 每轮巡检丢进 asyncio.to_thread，绝不阻塞事件循环；
  * 巡检自身失败只记日志并等下一轮，绝不影响 API 服务；
  * TRAINLIVE_SWEEP_INTERVAL_S=0 可整体关闭；
  * 多副本部署时各进程都会扫：语句只挑 status='running' / 滞留作业，
    重复执行是安全 no-op（第二个进程扫不到任何行）。
"""
from __future__ import annotations

import asyncio
import logging

from .db import queries as Q
from .db import settings

log = logging.getLogger("trainlive.maintenance")

_TASK: "asyncio.Task | None" = None


def sweep_once() -> dict:
    """跑一轮收尾巡检（同步；调用方负责放进线程）。"""
    result = Q.reap_abandoned()
    runs = result["runs"]
    jobs = result["jobs"]
    if runs["count"] or jobs["count"]:
        log.warning("收尾巡检：中止 %d 条无心跳 run、置失败 %d 个滞留归档作业（阈值 %d s）",
                    runs["count"], jobs["count"], runs["abandon_ms"] // 1000)
        for item in runs["reaped"]:
            log.info("  run 已中止：%s / %s（最后心跳 %s，run_id=%s）",
                     item["project"], item["run_name"], item["last_heartbeat_ms"],
                     item["run_id"])
        for item in jobs["expired"]:
            log.info("  作业已置失败：%s state=%s node=%s asset=%s",
                     item["job_id"], item["state"], item["node_id"], item["asset_id"])
    return result


async def _loop() -> None:
    interval = settings.sweep_interval_s()
    if interval <= 0:
        log.info("收尾巡检已关闭（TRAINLIVE_SWEEP_INTERVAL_S=0）")
        return
    log.info("收尾巡检已启动：间隔 %d s，run 阈值 %d s，作业阈值 %d s",
             interval, settings.run_abandon_ms() // 1000, settings.job_abandon_ms() // 1000)
    while True:
        try:
            await asyncio.to_thread(sweep_once)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 巡检失败不能影响服务
            log.error("收尾巡检失败（下一轮重试）：%s", exc)
        await asyncio.sleep(interval)


def start() -> "asyncio.Task":
    """在事件循环里启动巡检任务（lifespan 调用）。"""
    global _TASK
    _TASK = asyncio.create_task(_loop(), name="trainlive-reaper")
    return _TASK


async def stop() -> None:
    """取消巡检任务（lifespan 收尾调用）。"""
    global _TASK
    task, _TASK = _TASK, None
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception as exc:  # noqa: BLE001
        log.warning("收尾巡检收尾异常：%s", exc)
