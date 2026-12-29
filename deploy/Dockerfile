# trainlive API 镜像（构建上下文 = 仓库根）
#
#   docker build -f deploy/Dockerfile -t local/trainlive-api:0.1.0 <repo-root>
#
# 上下文必须包含 server/ web/ client/ archiver/ tools/ server/requirements.txt —— 因为：
#   * server-core 的页面路由按 `parents[2]/web` 找模板（容器内即 /app/web）；
#   * 归档 worker 与 CLI 依赖 `archiver` 包（PYTHONPATH=/app）；
#   * 多阶段 + 可选 wheelhouse（离线可复现，见 deploy/scripts/build-wheelhouse.sh）。
#
# 基础镜像 python:3.12-slim 本地已有；如需拉取走 registry-mirrors（docker.io 直连不可达）。

FROM python:3.12-slim AS deps

COPY server/requirements.txt /tmp/requirements.txt
# wheelhouse 为空目录时走在线源（cpu75 可直连 pypi.org，实测 200 / 1.68s）
COPY deploy/wheelhouse /wheelhouse
RUN set -eux; \
    if ls /wheelhouse/*.whl >/dev/null 2>&1; then \
        echo "== 离线安装（wheelhouse）=="; \
        pip install --no-cache-dir --no-index --find-links=/wheelhouse --prefix=/install -r /tmp/requirements.txt; \
    else \
        echo "== 在线安装（pypi）=="; \
        pip install --no-cache-dir --prefix=/install -r /tmp/requirements.txt; \
    fi


FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app:/app/client \
    TZ=Asia/Shanghai

COPY --from=deps /install /usr/local

WORKDIR /app
COPY server/ /app/server/
COPY web/ /app/web/
COPY client/ /app/client/
COPY archiver/ /app/archiver/
COPY tools/ /app/tools/
COPY deploy/scripts/entrypoint-api.sh /usr/local/bin/entrypoint-api.sh

RUN chmod 0755 /usr/local/bin/entrypoint-api.sh /app/tools/tlive-* \
 && mkdir -p /var/lib/trainlive

# openssh-client：cpu75 侧**主动拉取**（方案 B）需要 ssh 到节点跑 npu-smi。
# 只装客户端（不装 sshd），镜像仍保持无 daemon。
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends openssh-client openssl; \
    rm -rf /var/lib/apt/lists/*; \
    command -v ssh

WORKDIR /app/server
EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=8s --start-period=40s --retries=10 \
    CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/healthz',timeout=5)"

# entrypoint 负责把 /run/secrets/* 变成环境变量（密码不进 compose/镜像层）
ENTRYPOINT ["/usr/local/bin/entrypoint-api.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "2"]
