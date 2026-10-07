# trainlive · Web 界面（只读展示）

> owner：`web-ui`　｜　写范围：`web/**`、`server/app/pages.py`、`tests/web/**`
> 契约依据：`docs/03-api-contract.md`（§2 F1–F16 / §3 store 接口 / §4 页面路由）
>
> **设计目标只有一个：简单、直接、一眼看懂**（用户对 MLflow 界面的核心抱怨是"太复杂"）。
> 因此：没有前端框架、没有构建步骤、没有 CDN、没有 Tab 迷宫；每页一屏能看完关键信息。

---

## 1. 交付内容

```
web/
├── templates/
│   ├── layout/base.html            # 顶栏：导航 + 归档容量水位 + 采集健康角标
│   ├── partials/                   # usage_bar / health_badge / errors / empty / run_row
│   ├── pages/
│   │   ├── overview.html           # GET /               总览
│   │   ├── runs.html               # GET /runs           训练列表（筛选 / 对比勾选）
│   │   ├── run_detail.html         # GET /runs/{id}      ★ 核心页
│   │   ├── hardware.html           # GET /hardware       硬件监控
│   │   ├── models.html             # GET /models         模型归档
│   │   ├── datasets.html           # GET /datasets
│   │   └── dataset_detail.html     # GET /datasets/{id}
│   └── fragments/                  # 契约 §4 的 6 个 HTMX 片段
│       ├── run_cards.html  run_metrics.html（返回 JSON）  hw_matrix.html
│       └── event_list.html  asset_table.html  archive_job_row.html
└── static/
    ├── css/app.css                 # 单文件样式（~19 KB，无框架）
    ├── js/metric_store.js          # 增量点存储（纯函数，Node 可单测）
    ├── js/charts.js                # ECharts 封装：合并更新 / 框选缩放 / 对数轴 / 缺口断线
    ├── js/live.js                  # 2 s 增量轮询（隐藏降频 30 s、失败退避到 30 s）
    ├── js/app.js                   # 时间本地化 / 复制 / 一键存档对话框 / 图表控件
    ├── js/viewer.js                # CodeMirror 6 只读查看器
    └── vendor/                     # 本地内置资源（见 vendor/VENDOR.md，含 sha256）
```

页面路由定义在 `server/app/pages.py`（只注册页面/片段/静态路由，**不碰 `/api/v1`**）。

## 2. 技术栈与"零外网"约束

| 项 | 选择 | 说明 |
|---|---|---|
| 模板 | Jinja2（autoescape 默认开启） | 所有用户数据自动转义 |
| 局部刷新 | HTMX 2.0.7 | 片段替换，不整页刷新 |
| 曲线 | ECharts 5.6.0 | 同一个 `connect` 组 ⇒ 三图缩放联动 |
| 查看器 | CodeMirror 6（预构建 IIFE bundle） | `editable:false` + `readOnly`，严格只读 |
| 资源 | **全部本地内置** | 校园网内浏览器不依赖外网；仓库无 npm/Vite/node_modules |

`web/` 下**没有** `package.json`、`vite.config.js`、`node_modules`（有测试断言守着这一点）。
CodeMirror 是 ESM-only，因此在开发机一次性预构建成 IIFE 后提交，构建记录写在
[`static/vendor/VENDOR.md`](static/vendor/VENDOR.md)（含版本、来源、SHA-256）。

## 3. 四条"不许做假"的展示纪律（来自实机核实）

| # | 纪律 | 实现 | 测试 |
|---|---|---|---|
| 1 | **val loss 可能没有**——`val_interval=0` 是配置关闭，不是数据缺失（F14） | `val_state()` 产生四种状态：`data` / `disabled`（显示"未启用验证（val_interval=0）"）/ `enabled_no_data` / `unknown`；**无数据时不创建 val 系列**（不画 0、不画空线） | `test_val_*` |
| 2 | **卡数变长**：QWEN6 只有 4 卡（F2） | 矩阵/曲线/图例全部由 `cards[]` 长度驱动，**任何地方不写 8** | `test_four_card_*`、`test_no_hardcoded_eight_cards_in_templates` |
| 3 | **采不到的字段是 `null`**（F3） | `fmt_num/fmt_bytes/fmt_pct/...` 对 `None` 一律输出 `—`，绝不当 0 | `test_null_*` |
| 4 | **有缺口就标出来** | `gaps[]` ⇒ 页面横幅 + 图上的 markArea 竖带；序列里的 `null` 点保留成 `[step, null]`，ECharts `connectNulls:false` 让曲线**断开**（不插值） | `test_gaps_*`、`test_null_point_kept_as_gap_in_series` |

另外两条界面纪律（F9 / F3 v1.1）：

* **时间**：服务端渲染 `<time data-ts-ms>` 给 UTC，浏览器 JS 转本地时区，tooltip 同时显示 UTC；
* **指标新鲜度各不相同**：T1（5 s）/ T2（10–15 s）/ T3（5–15 min）三级通道的"最后更新时间"
  分开显示（`各指标族的最后更新时间`），避免用户以为所有数字都是同一时刻的。
  某指标本轮未刷新 ⇒ 显示 `—`（不是旧值、也不是 0）。

## 4. 实时刷新（契约 §4：2 s 增量轮询，不用 SSE）

```
页面              周期   请求
run 详情          2 s   GET /api/v1/runs/{id}/incremental?since_seq=N&max_points=2000
                        （404/405 时自动回退 /fragments/runs/{id}/incremental，形状与 Q9 一致）
run 详情 事件/产物 10 s  HTMX 片段（仅在增量里真的出现新事件/新资产时才拉）
硬件页 矩阵        5 s   GET /fragments/hw-matrix
页面隐藏           30 s  自动降频；回到前台立即刷新一次
失败               —     指数退避（1 s → 30 s），页面标注"实时连接不稳定"
```

* **只追加，不重画**：`metric_store.js` 维护 points 数组（同 step 覆盖 LWW、乱序二分插入），
  `charts.js` 用 `setOption(..., {notMerge:false, lazyUpdate:true, silent:true})` 合并更新，
  `animationDurationUpdate: 0` ⇒ **不闪烁**。整个生命周期 `echarts.init` 只调用一次。
* **游标**：`since_seq` 严格取自上一次响应的 `next_seq`，前端不猜。
* 证据见 `tests/web/js_metric_store_test.js` 与 `tests/web/js_charts_test.js`（Node 真跑）。

## 5. 运行与测试

```bash
# 单元/页面测试（不需要数据库、不需要 server-core：假 store 注入）
pytest trainlive/tests/web -q            # 84 passed
# 其中 9 个用例专门吃 server-core 的**真实返回形状**（tests/web/test_server_core_shapes.py）

# 本地预览（假数据跑真页面，含增量回退路径）
python3 trainlive/tests/web/devserver.py --port 18080 --cards 8
python3 trainlive/tests/web/devserver.py --port 18080 --cards 4          # QWEN6 4 卡
python3 trainlive/tests/web/devserver.py --port 18080 --val-interval 500 # 验证已启用但无点
python3 trainlive/tests/web/devserver.py --port 18080 --with-val        # 带 val/loss
```

测试覆盖：7 页面 + 6 片段渲染、空态/取数失败降级、变长卡数（4/8/混合 12）、null 显示、
val 四态、缺口、XSS（run 名/路径/事件/数据集/配置/YAML 内容/作业日志）、store 契约白名单、
静态资源与路径穿越、一键存档回退路径、前端 JS 的增量语义（Node），以及
**server-core 真实返回形状**（`last_loss` / `counters.expected_missing` / `archive_usage()` /
`get_stats` 累计量 / `nodes[*].doc` 快照 / `metrics:[{stream,series}]` 增量 / JSONB dict 形式的 tags）。
原始输出见 [`tests/web/EVIDENCE.md`](../tests/web/EVIDENCE.md)。

## 6. 与其它模块的接口（需要在别处做一次的事）

1. **`server/app/main.py`（server-core）**
   ```python
   from app import pages
   app.include_router(pages.router)     # 一次性注册，契约 §4
   ```
2. **Dockerfile（deploy-archiver）**：镜像内仓库根必须是 `/app`，并 `COPY web /app/web`
   （模板路径 = `pages.py` 的 `parents[2]/web`，可用 `TRAINLIVE_WEB_ROOT` 覆盖）。
3. **nginx**：`/`、`/runs`、`/hardware`、`/models`、`/datasets`、`/static/`、`/fragments/`
   都要反代到 `trainlive-api:8000`（静态资源不是 nginx 直接服务，而是由应用服务，
   这样路径穿越校验、缓存头、内容类型都在一处）。
4. **列表页所需字段**（Q1 每行）：`run_id / run_name / project / status / started_at_unix_ms /
   last_step / total_steps / nodes[].world_size / last_loss / best_val_loss / counters（含
   `counters.expected_missing`）/ asset_summary{count,total_bytes,archive_state}`。
   `server-core` 当前已提供 `last_loss`、`best_val_loss`、`counters.expected_missing`（已验证可渲染）；
   **仍缺** `latest_util_pct`（列表页"卡利用率"列现在显示 `—`，值本身在 run 详情页有）——
   建议在 `_run_brief` 里追加该字段（追加即可，不破坏契约）。
   取数带多路径回退（见 `pages.norm_run`），缺字段时显示 `—`，不会崩。
5. **容量水位来源**：优先 `store.archive_usage()`（server-core 的追加函数，契约 §3 允许追加），
   其次是 `list_archive_jobs()["usage"]` 与 `get_stats()` 里的容量子键。
   `pages.APPENDED_STORE_FUNCTIONS` 记录了允许调用的追加函数集合（测试守着边界）。
6. **`config.key_params` 白名单**必须含 `val_interval`（F14 直接依赖它判断"是否启用验证"）
   以及 `train_iters / lr / min_lr / lr_decay_style / weight_decay / seq_length / global_batch_size`。
7. **F13 完成判据要透出**：资产表会显示 `completeness.complete` 的结果 ——
   "✔ 已写完（N 分片）"/"未写完 · 不可归档"（`complete=false` 时禁归档）/ "完成判据未知"。
   节点侧 agent 需要在 `asset.register` 里带上 `completeness`，否则界面只能显示"未知"。

## 7. v1 边界（不含）

启动/停止训练、编辑配置、账号体系（走 nginx `auth_basic`）、SSE、移动端适配、
在线评测/模型注册表、与 MLflow/SwanLab 双向同步。唯一的写操作是 run 详情页/模型页的
**一键存档**（默认不删源；删源要勾选 + 输入 run 名确认）。
