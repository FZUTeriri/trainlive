"""同步 psycopg3 连接池。

设计取舍：全站使用**同步** DB 访问（store.py 的冻结签名就是同步函数），FastAPI 端点
声明为 `def`（由 Starlette 线程池执行），因此只有一个连接池、一套事务语义，
不需要 async/sync 双份代码，也不会出现 async 连接池在事件循环里被阻塞的问题。
负载量级（~0.5 行/s，见 docs/02 §8.3）远低于该模型的容量。
"""
from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
from typing import Iterator

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from . import settings

log = logging.getLogger("trainlive.db")

_pool: ConnectionPool | None = None
_lock = threading.Lock()
_local = threading.local()


def init_pool(dsn: str | None = None, *, min_size: int | None = None, max_size: int | None = None,
              open_now: bool = True) -> ConnectionPool:
    """初始化（或替换）全局连接池。可重复调用（测试里换 DSN）。"""
    global _pool
    with _lock:
        if _pool is not None:
            try:
                _pool.close()
            except Exception:  # pragma: no cover - 关闭失败不影响替换
                log.warning("closing previous pool failed", exc_info=True)
        _pool = ConnectionPool(
            conninfo=dsn or settings.dsn(),
            min_size=settings.pool_min() if min_size is None else min_size,
            max_size=settings.pool_max() if max_size is None else max_size,
            kwargs={"row_factory": dict_row, "autocommit": False},
            open=open_now,
            timeout=10,
            name="trainlive",
        )
        return _pool


def close_pool() -> None:
    global _pool
    with _lock:
        if _pool is not None:
            try:
                _pool.close()
            finally:
                _pool = None


def get_pool() -> ConnectionPool:
    pool = _pool
    if pool is None:
        pool = init_pool()
    if pool.closed:
        pool.open()
    return pool


@contextmanager
def connect() -> Iterator[psycopg.Connection]:
    """借一条连接；正常退出时提交，异常时回滚。

    会记录**取连接的等待时间**：等待久 = 池太小或有人长时间占着连接；
    等待不久但请求慢 = SQL/Python 本身慢。这是负载演练定位瓶颈的关键信号。
    """
    import time as _time

    active_pool = get_pool()
    depth = getattr(_local, "depth", 0)
    if depth:
        # 嵌套取连接 = 并发下池死锁的根源（外层持有 + 内层再借）。
        # 正确做法见 queries._use()：一个请求只取一条连接，内部助手用 cur= 复用。
        log.warning("nested db connection acquisition (depth=%d) - use queries._use(cur) instead",
                    depth + 1)
    _local.depth = depth + 1
    started = _time.perf_counter()
    try:
        with active_pool.connection() as conn:  # 自动 commit/rollback + 归还
            waited_ms = (_time.perf_counter() - started) * 1000
            if waited_ms >= settings.slow_db_wait_ms():
                log.warning("db pool acquire waited %.0f ms (pool_max=%s)",
                            waited_ms, active_pool.max_size)
            yield conn
    finally:
        _local.depth = depth


@contextmanager
def transaction() -> Iterator[psycopg.Cursor]:
    """单个游标的事务上下文：`with transaction() as cur:`。"""
    with connect() as conn:
        with conn.cursor() as cur:
            yield cur


def ping() -> bool:
    try:
        with connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 AS ok")
                row = cur.fetchone()
                return bool(row and row["ok"] == 1)
    except Exception:
        log.warning("db ping failed", exc_info=True)
        return False
