# 幽灵任务（正在运行 / 排队中）根因与修复报告

- 排查时间：2026-10-20（Asia/Shanghai）
- 现场：生产 https://10.26.15.53:15001（cpu75，compose 项目 trainlive-prod）
- 症状：主页「正在运行」出现不存在的任务（qwen38-27b-lora-smoke-0611 显示已跑 18h33m、e2e-15fabdbe09 显示 9d8h）、/models 出现「排队中」幽灵归档作业。
- 结论：不是前端 bug，是服务端缺少「断心跳 / 断租约后的收尾机制」——产品缺口，不是显示层错误。

## 1. 根因

### 1.1 run 永远停在 running（幽灵「正在运行」）

- 状态机（docs/02-record-schema.md §4.5 / §7.0）：run 只在客户端发 run.finish 时才进终态。
- §7.5 明文规定：断心跳只在**读取时**计算 stale（3x 心跳 = 90 s），不得置 failed，恢复后自动回到 running —— 这样「网断了」不会被误杀。
- 但客户端被 kill -9、机器长期断电、或验收脚本用裸 HTTP 建了 run 却没发 run.finish 时，既没有心跳也没有终态，run 就永远停在 running。实测最久一条已停 9.4 天。
- 主页「正在运行」按 status = running 渲染，于是把这些早已不存在的任务当成在跑的训练展示出来。

### 1.2 归档作业永远停在 queued（幽灵「正在排队」）

- 归档状态机（§7.3）：queued -> lease -> leased -> running -> verifying -> archived，租约过期 300 s 后可重新领取。
- 没有队列存活期：目标节点永久下线（或本来就是测试节点）时 queued 作业不会过期，也没有 attempts > 5 兜底，永远排队 -> 页面永远显示「排队中」。

### 1.3 哨兵 run 自己变成幽灵（次要但真实）

server/app/collector_pull.py 的 ensure_node_monitor_run() 原本是 ON CONFLICT DO NOTHING：节点级硬件采集的伪 run（project __node_monitor__）只在第一次采集时创建，之后心跳永远停在那一刻，于是它自己变成一条「疑似失联」的 run 混在真实训练里。

## 2. 修复（本次改动）

| 文件 | 改动 |
|---|---|
| server/app/db/settings.py | 新增 4 个可调阈值：hidden_projects()（默认 __node_monitor__）、run_abandon_ms()（默认 6 h）、job_abandon_ms()（默认 6 h）、sweep_interval_s()（默认 60 s，0 = 关闭） |
| server/app/db/queries.py | 新增 reap_abandoned_runs() / expire_abandoned_jobs() / reap_abandoned()；list_runs() / list_projects() / get_stats() 统一排除哨兵 project（显式按 project 过滤时仍可查，供排障） |
| server/app/maintenance.py（新增） | API 进程内后台巡检：start() / stop() / sweep_once()，每 60 s 一轮；asyncio.to_thread 包同步 psycopg；单轮失败只记日志（绝不影响服务） |
| server/app/main.py | lifespan 中 maintenance.start()（迁移之后）/ yield / await maintenance.stop() |
| server/app/collector_pull.py | ensure_node_monitor_run() 改为 DO UPDATE SET last_heartbeat_ms = GREATEST(...)，每次采集刷新哨兵心跳 |

### 语义与红线

- 不动 §7.5：stale 仍是纯展示态（180 s = 3x 心跳），阈值与展示解耦。
- 阈值 6 h 远大于断电/断网 1 h 的恢复窗口；且 finish_run 仍无条件写 status，迟到的 run.finish 会覆盖 aborted（自愈，有测试覆盖）。
- 终态选 aborted（已中止）而非 failed：无法区分「挂了」与「断电断网」，「已中止」最诚实；时间与时长冻结在最后一次心跳。
- 不新增 event kind（§6.4 kind 枚举冻结）：收尾写 kind = note、severity = warn 的事件，原因同时写进 runs.summary JSONB（reason = server_reaped）。
- 只动 queued 与「租约早过期」的 leased/running，正在传输的作业不碰（verifying 不动）。
- 哨兵 project 永不被收尾（__node_monitor__ 承载 108260 条 hw_samples，删不得）。

## 3. 上线与实测

cpu75 trainlive-prod：rsync -> docker compose build api -> up -d api pull（旧镜像保留标签 local/trainlive-api:pre-reaper-20261020，一条命令可回滚）。

启动后首个巡检周期（生产日志）：

    WARNING trainlive.maintenance 收尾巡检：中止 16 条无心跳 run、置失败 0 个滞留归档作业（阈值 21600 s）
    INFO trainlive.maintenance   run 已中止：polymer-lora / qwen38-27b-lora-smoke-0611（最后心跳 1792390780613）
    INFO trainlive.maintenance   run 已中止：e2e-archive / e2e-15fabdbe09（最后心跳 1791648603722）

修复前后（同一条 SQL，生产库）：

| 指标 | 修复前 | 修复后 |
|---|---|---|
| runs.status = running | 17 | 1（仅哨兵 __node_monitor__，已从页面隐藏） |
| runs.status = aborted | 3 | 19 |
| archive_jobs.state = queued | 5 | 0（全部 failed） |
| 主页「疑似失联」出现次数 | 有（2 张幽灵卡） | 0 |
| 主页「正在运行」区 | 2 张卡（18h33m / 9d8h34m） | 空态「当前没有正在运行的训练」 |
| 主页 KPI「运行中」 | 0（心跳过滤后本就为 0，与卡片自相矛盾） | 0（与卡片一致） |
| 主页「共 N 个 run」 | 34 | 33（哨兵已排除） |
| 主页 HTML 体积 | 46110 B | 31128 B |

同轮 curl 验证：/ 200、/runs 200、/hardware/ 200、/models 200（「排队中」仅剩筛选下拉里的 option，无作业行）、/datasets 200。

## 4. 未做（需用户决策）

1. 物理删除那 14 条 e2e-* 验收残留 run 与 5 个失败作业：本次只改状态（aborted / failed，非破坏性、证据留存）。要删除可用已交付的管理工具（server/app/admin.py + tools/tlive-admin，默认 dry-run，需 --apply 与 --confirm 双确认）。
2. __node_monitor__ 伪 run 的架构性处理（目前是「隐藏 + 刷心跳」；彻底做法是给它独立表或允许 hw_samples.run_id 为 NULL，属迁移级改动）。
3. 节点存活（nodes 表 14 行全为 enabled = t，含若干僵尸测试节点）与 run/job 收尾是两件事，本轮未处理。

## 5. 附：本次一并排查的「点菜单没反应」

全部证据指向客户端/浏览器侧，不是服务端：

- 部署镜像里没有本轮任何改动（容器内 /app/server/app/maintenance.py 不存在；queries.py 中 reap_abandoned 命中 0 次），菜单问题与本次改动无关。
- 部署的静态资源与仓库 HEAD 逐字节相同：app.js e49e2da40d9653558713d96cbab7c680、live.js f18973bd69fb846bc6aa3a59827b1786、charts.js a53347b311e1284f3d7146a39ddeece8。
- HEAD（80c5157）的 4 个前端改动全部读过：只涉及 loss 图合并、EMA 派生序列、CHART_EL 键与一条 .chart-note 样式，没有任何导航、锚点、click、pointer-events 改动；全仓库前端 JS 不存在 preventDefault / stopPropagation（grep 命中 0）。
- 六个菜单目标带鉴权 curl 全 200（/hardware 301 是补斜杠跳转，导航 href 用的是 /hardware/）。
- nginx 日志 30 分钟采样：用户浏览器只有每 60 s 一次 GET /fragments/run-cards，没有任何页面请求（无 GET /、无 GET /runs、无 GET /static/**、无 4xx/5xx/499）=> 点击根本没有离开浏览器。

仓库代码里唯一能造成「整页点不动」的机制是 app.js 的 .modal-overlay（position: fixed; inset: 0; z-index: 100，仅由归档弹窗创建，且只在 /models 与资产表上触发）：弹窗若被留在打开状态，页面其余部分都会点不动，与「轮询还在跑、点击没反应」现象一致。建议处理顺序：强刷（Cmd+Shift+R）；若仍不行，按 F12 打开 Console 把报错或截图给我，或直接访问 https://10.26.15.53:15001/runs，我按现场证据继续定位。本轮没有回滚 HEAD：证据不支持回滚能修好菜单，回滚反而会丢掉刚验证过的收尾逻辑。

## 6. 上线过程中发现并修掉的两个问题（都不是"幽灵任务"本身，但都是本次改动引入/暴露的）

### 6.1 get_stats 占位符混用：统计口径被静默降级为「—」

- 现象：加完"隐藏哨兵 project"过滤后，主页 KPI「今日新增 run」「上报吞吐」变成 ${B}—${B}（页面仍 200）。
- 根因：${B}queries.py${B} 里新的 runs 统计 SQL 把**位置占位符 ${B}%s${B}** 和**命名占位符 ${B}%(hidden_projects)s${B}** 写在一条语句里，
  psycopg 直接抛 ${B}ProgrammingError: positional and named placeholders cannot be mixed${B}；
  而 ${B}pages.py${B} 的 ${B}call("get_stats", ..., default=None)${B} 会吞掉异常 → 页面照常渲染，只是没有统计数字。
  **这正是"页面看起来正常、数据悄悄变错"的典型姿势，靠肉眼看页面发现不了。**
- 定位方式：在生产容器里对真实库直接调 ${B}Q.get_stats(window="24h")${B}（不经页面）→ 立刻暴露 traceback。
- 修复：改用命名占位符 ${B}%(since)s${B}；重新构建部署后 ${B}get_stats${B} 返回正常（runs_started / runs_running / db_size_bytes 均有值），
  主页 KPI 恢复为数字（今日新增 run = 0、上报吞吐 = 0 批/分钟）。

### 6.2 nginx 静态 upstream：api 容器重建后全站 502

- 现象：${B}docker compose up -d api${B} 之后，${B}/healthz${B} 直连容器 200、api 容器 healthy，
  但经 nginx 的 ${B}/ /runs /models /datasets${B} 全部 **502**，只有 ${B}/hardware/${B}（另一个 upstream）正常；nginx 变成 ${B}unhealthy${B}。
  用户浏览器当时正在轮询的 ${B}/fragments/run-cards${B} 也拿到 502（nginx 错误日志：
  ${B}connect() failed (111: Connection refused) ... upstream: "http://192.168.0.2:8000/..."${B}，客户端 ${B}10.26.48.168${B} = 用户 Chrome）。
- 根因：${B}nginx.conf${B} 用静态 ${B}upstream trainlive_api { server api:8000; }${B}，域名只在 **nginx 启动时解析一次**，
  api 容器重建换 IP 后 nginx 仍打旧 IP。
- 立即修复：${B}docker exec trainlive-nginx nginx -s reload${B}（reload 会重新解析 upstream）→ 五页全部 200。
- 流程修复：已在 ${B}deploy/README.md${B} 的部署命令与「日常更新」表中加入 reload，并写了原因与彻底修复方案（${B}resolver 127.0.0.11${B} + 变量 proxy_pass，本次未实施）。

### 6.3 教训（已写进流程）

1. **改完必须验证到"数据层"**，不能只看 HTTP 200：定位 6.1 靠的是在生产容器里直调函数，而不是刷页面。
2. **每次重建 api 都要 reload nginx**，否则用户看到的是 502，而服务端所有探针都是绿的。
