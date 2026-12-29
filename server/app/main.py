"""trainlive 服务端入口（FastAPI）。

启动：`uvicorn app.main:app --host 0.0.0.0 --port 8000`（容器内工作目录 `server/`）。

注册顺序与所有权（docs/03 §1/§4）：
- 本文件归 `server-core`；`web-ui` 的页面路由**一次性**在此注册（`app.include_router(pages.router)`），
  因此 `pages.py` 就绪前后都无需再改本文件。
"""
from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI

from . import __version__
from . import agent_enrollment, maintenance
from .api import archive, datasets, ingest, instances, ops, query, user_keys
from .api.errors import install_error_handlers
from .api.middleware import GzipRequestMiddleware, SlowRequestLogMiddleware
from .db import migrate, pool, settings

logging.basicConfig(
    level=os.environ.get("TRAINLIVE_LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("trainlive.main")


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        pool.init_pool()
        log.info("db pool initialised")
    except Exception:
        log.exception("db pool init failed (server will retry lazily)")
    if settings.auto_migrate():
        try:
            applied = migrate.run_migrations()
            log.info("migrations applied: %s", applied or "(up to date)")
        except Exception:
            log.exception("migration failed; /healthz will report db status")
    # 收尾巡检（reaper）：把永远等不到终态的幽灵 run/归档作业收敛掉（见 maintenance.py）
    maintenance.start()
    yield
    await maintenance.stop()
    pool.close_pool()


app = FastAPI(
    title="trainlive",
    version=__version__,
    description="训练可视化平台服务端（记录格式 v1，契约 docs/03 已冻结）",
    lifespan=lifespan,
)

app.add_middleware(SlowRequestLogMiddleware)
app.add_middleware(GzipRequestMiddleware)
install_error_handlers(app)

# 根路径健康检查（免鉴权）
app.include_router(ops.health_router)

# 业务端点统一前缀 /api/v1
# 节点侧归档通道（docs/03 §5 v1.3「安全边界」）：
# nginx 需要对下列路径**豁免 basic auth**，因为节点 agent 不允许持有 UI 口令；
# 应用层对它们一律 `require_node`（Bearer），不是"公开端点"：
#   POST /api/v1/archive/lease
#   PUT  /api/v1/archive/jobs/{job_id}/files
#   POST /api/v1/archive/jobs/{job_id}/files/finalize
#   POST /api/v1/archive/jobs/{job_id}/progress
#   POST /api/v1/archive/jobs/{job_id}/complete
#   POST /api/v1/runs/{run_id}/blobs
app.include_router(ingest.router, prefix="/api/v1")
app.include_router(query.router, prefix="/api/v1")
app.include_router(archive.router, prefix="/api/v1")
app.include_router(datasets.router, prefix="/api/v1")
app.include_router(ops.router, prefix="/api/v1")
app.include_router(user_keys.router, prefix="/api/v1")
app.include_router(instances.router, prefix="/api/v1")
app.include_router(agent_enrollment.router)

# ---------------------------------------------------------------------------
# web-ui 的页面路由（server/app/pages.py，归 web-ui 所有）
# 一次性注册：pages.py 无论现在还是以后出现，本文件都不需要再改。
# ---------------------------------------------------------------------------
try:
    from . import pages  # type: ignore[attr-defined]

    app.include_router(pages.router)
    log.info("pages router registered (%d routes)", len(getattr(pages.router, "routes", [])))
except Exception as exc:  # noqa: BLE001 - pages.py 尚未创建 / 导入失败都不应阻断 API
    log.info("pages router not registered (%s: %s)", type(exc).__name__, exc)


@app.get("/api/v1/schema", include_in_schema=False)
def schema() -> dict:
    """给客户端/verifier 的自描述端点（追加，冻结端点之外）。"""
    return {
        "schema_version": "1.0",
        "document": "docs/02-record-schema.md",
        "contract": "docs/03-api-contract.md",
        "server_version": __version__,
    }
