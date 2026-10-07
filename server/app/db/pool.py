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
    """借一条连接；正常退出时提交，异常时回滚。"""
    pool = get_pool()
    with pool.connection() as conn:  # 自动 commit/rollback + 归还
        yield conn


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
