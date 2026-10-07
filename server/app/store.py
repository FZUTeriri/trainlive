"""页面路由唯一数据入口（docs/03 §3，**签名冻结，只允许追加**）。

`web-ui` 的页面路由只允许通过这组函数取数。本模块是 `db/queries.py` 的薄封装：
- 参数名/默认值/关键字限定符必须与 docs/03 §3 逐字一致（`tests/server/test_store_contract.py` 会断言）；
- 返回值键名与 §5 端点响应一致；
- 同步函数，内部使用连接池，调用方（线程池中的页面处理器）无需关心连接。
"""
from __future__ import annotations

from typing import Any, Sequence

from .db import queries as Q


def list_projects() -> list[dict]:
    return Q.list_projects()


def list_runs(*, project=None, status=None, node_id=None, q=None,
              started_after_ms=None, started_before_ms=None,
              sort="started_at", order="desc", limit=50, cursor=None) -> dict:
    return Q.list_runs(project=project, status=status, node_id=node_id, q=q,
                       started_after_ms=started_after_ms,
                       started_before_ms=started_before_ms,
                       sort=sort, order=order, limit=limit, cursor=cursor)


def get_run(run_id: str) -> dict | None:
    return Q.get_run(run_id)


def get_run_metrics(run_id, *, streams=("train",), metrics=None,
                    from_step=None, to_step=None, max_points=2000,
                    decimation="minmax") -> dict:
    return Q.get_run_metrics(run_id, streams=streams, metrics=metrics,
                             from_step=from_step, to_step=to_step,
                             max_points=max_points, decimation=decimation)


def get_run_events(run_id, *, kinds=None, limit=200, cursor=None) -> dict:
    return Q.get_run_events(run_id, kinds=kinds, limit=limit, cursor=cursor)


def get_run_hw_latest(run_id) -> dict | None:
    return Q.get_run_hw_latest(run_id)


def get_run_hw(run_id, *, node_id=None, cards=None, metrics=None,
               from_ts_ms=None, to_ts_ms=None, bucket_s="raw", max_points=2000) -> dict:
    return Q.get_run_hw(run_id, node_id=node_id, cards=cards, metrics=metrics,
                        from_ts_ms=from_ts_ms, to_ts_ms=to_ts_ms,
                        bucket_s=bucket_s, max_points=max_points)


def get_run_system(run_id, *, node_id=None, history=False) -> dict:
    return Q.get_run_system(run_id, node_id=node_id, history=history)


def get_run_config_raw(run_id) -> str | None:
    return Q.get_run_config_raw(run_id)


def get_run_assets(run_id, *, kind=None, include_archived=True) -> list[dict]:
    return Q.get_run_assets(run_id, kind=kind, include_archived=include_archived)


def get_run_incremental(run_id, *, since_seq=0, max_points=2000,
                        include=("metrics", "events", "hw", "counters")) -> dict:
    return Q.get_run_incremental(run_id, since_seq=since_seq, max_points=max_points,
                                 include=include)


def list_nodes() -> list[dict]:
    return Q.list_nodes()


def list_nodes_hw_latest(*, node_ids=None) -> dict:
    return Q.list_nodes_hw_latest(node_ids=node_ids)


def list_assets(*, kind=None, project=None, archive_state=None, limit=50, cursor=None) -> dict:
    return Q.list_assets(kind=kind, project=project, archive_state=archive_state,
                         limit=limit, cursor=cursor)


def list_datasets(*, role=None, q=None, tag=None, limit=50, cursor=None) -> dict:
    return Q.list_datasets(role=role, q=q, tag=tag, limit=limit, cursor=cursor)


def get_dataset(dataset_id: str) -> dict | None:
    return Q.get_dataset(dataset_id)


def list_archive_jobs(*, state=None, asset_id=None, limit=50, cursor=None) -> dict:
    return Q.list_archive_jobs(state=state, asset_id=asset_id, limit=limit, cursor=cursor)


def get_archive_job(job_id: str) -> dict | None:
    return Q.get_archive_job(job_id)


def get_stats(*, window="24h") -> dict:
    return Q.get_stats(window=window)


def create_archive_job(*, asset_id, target_root=None, method="auto",
                       verify="manifest", delete_source=False, bwlimit_kbps=None,
                       actor="ui") -> dict:
    return Q.create_archive_job(asset_id=asset_id, target_root=target_root, method=method,
                                verify=verify, delete_source=delete_source,
                                bwlimit_kbps=bwlimit_kbps, actor=actor)


# ---------------------------------------------------------------------------
# 追加（允许，不影响已冻结签名）：页面/API 共用的只读辅助
# ---------------------------------------------------------------------------
def list_models(*, family: str | None = None, project: str | None = None) -> dict:
    return Q.list_models(family=family, project=project)


def get_run_config(run_id: str) -> dict:
    return Q.get_run_config(run_id)


def archive_usage() -> dict:
    return Q.archive_usage()


def retention_policy() -> dict:
    return Q.retention_policy()


def get_node(node_id: str) -> dict | None:
    return Q.get_node(node_id)


def get_run_clock(run_id: str, *, limit: int = 100, history: bool = False) -> dict:
    """时钟校正 provenance（追加；多节点时间对齐的前置信息）。"""
    payload: dict = {"run_id": run_id, "clock": Q.run_clock_summary(run_id)}
    if history:
        payload["batches"] = Q.list_batch_clocks(run_id, limit=limit)
    return payload
