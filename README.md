# trainlive —— 轻量训练可视化平台

自建的训练监控平台：**训练实时曲线 · 全部节点全部 NPU 卡状态 · 系统配置与超参 · 模型一键存档 · 数据集条目**。
训练侧**零侵入**（不改 MindSpeed-MM 一行源码），平台容器化部署在 cpu75。

> 用户诉求的起点：MLflow 的界面太复杂——真正关心的只有三件事：
> **这次训练现在怎么样、卡在干什么、模型存哪了。**

---

## 快速入口（部署后）

| 项 | 值 |
|---|---|
| 浏览器（校园网，推荐） | `https://10.26.15.53:15001` |
| 集群内 / 训练节点上报 | `https://172.16.12.75:15001` |
| 备用（WireGuard） | `https://10.13.13.2:15001` |
| 证书 | 自签内部 CA（与 MLflow 同一 CA，已信任过的浏览器免警告） |

---

## TensorBoard 训练接入

在网页登录后创建个人 API Key，即可在可访问 TrainLive 的 Linux 训练机或容器自助安装采集器。支持实时标量、指标分组与分页、实例管理和训练状态上报。见 [用户安装与训练上报手册](docs/tensorboard-user-guide.md)。

## 五分钟上手

### 1) 训练侧（NPU 节点，零侵入）

```bash
# 训练照旧跑，日志 tee 到文件
bash finetune.sh 2>&1 | tee logs/train_$(date +%Y%m%d_%H%M%S).log

# 另开一个终端：启动 sidecar（不侵入训练进程）
python3 -m trainlive sidecar \
    --node cp0 \
    --log logs/train_*.log \
    --config config.yaml \
    --script finetune.sh \
    --run-name qwen36-35b-$(date +%m%d-%H%M)
```

也可以在训练脚本里 `import trainlive` 直接打点，见 [client/README.md](client/README.md)。

### 2) 平台侧（cpu75）

```bash
ssh cpu75 && cd /home/liangzhu/trainlive-prod
docker compose ps
docker compose logs -f trainlive-api
```

---

## 仓库结构

```
docs/       方案、冻结契约、验收报告（docs/03 是唯一事实源）
client/     训练侧客户端包 trainlive（纯标准库，零依赖）
server/     FastAPI 服务端 + PostgreSQL
web/        Jinja2 模板 + 静态资源（ECharts/CodeMirror/HTMX 本地内置）
archiver/   归档 worker + 节点侧归档 agent
tools/      CLI：发 token、登记数据集、归档、体检
deploy/     compose / nginx / 证书 / cron / wheelhouse
tests/      单元测试与端到端验证
```

## 文档

| 文档 | 内容 |
|---|---|
| [docs/01-architecture.md](docs/01-architecture.md) | 建设方案：架构、部署、团队分工、验收标准、风险 |
| [docs/03-api-contract.md](docs/03-api-contract.md) | **冻结的接口契约**（含 12 条实机修正 F1–F12） |
| [docs/02-record-schema.md](docs/02-record-schema.md) | 记录格式 Schema v1（字段级 + DDL + 端点定义） |
| [docs/recon/](docs/recon/) | 实机核实报告（cpu75 部署侧 / CP0 训练侧） |
| docs/05-acceptance.md | 独立验证与验收报告（由 verifier 出具） |

## 关键设计约束（改代码前先读）

1. **上报绝不影响训练**——训练线程只入队，IO 全在后台线程，异常全吞。
2. **客户端零第三方依赖**——训练节点无公网 PyPI，且不能动训练环境的包。
3. **节点身份显式配置**——`/etc/machine-id` 在 CP0/NPU1 上相同，禁止用作标识。
4. **卡数可变**（4 或 8），任何地方都不得硬编码。
5. **采不到写 `null`，不得用 0 冒充**。
6. **归档必须内容寻址 + 硬链接感知**，且默认不删除源目录。
7. **数据库只在根盘**，`/share` 是 `nfs4 hard` 挂载，放库会把服务卡死。

## 红线

- 不改动同机其它服务（`mlflow-prod`、`swanlab-*`、`bld-*`、`token-stats` 等）。
- 不执行 `docker compose down -v`、不执行 `docker system prune`。
- 密钥/token 不入库、不入文档、不进日志。
