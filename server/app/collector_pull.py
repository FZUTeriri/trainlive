"""cpu75 侧 **主动拉取（pull）** NPU 采集器（用户方案 B）。

## 为什么需要它

用户诉求原话："四个机子实时监控吧，和训练无关。不训练的时候也定时抽取。
由 cpu75 侧发起，这样不就用每个机子都主动上报了。"

原架构（`docs/01-architecture.md` §2）是**纯 push**：训练节点上的 sidecar 主动上报。
带来的缺口（用户报告的问题 1）：两机训练时**只有 rank0（cp0）有数据**，
第二台机器（npu1）8 张卡**完全没有记录** —— 因为 launch 脚本按 F16 只在 rank0 起 sidecar。

本模块提供 pull 侧补位：cpu75 定时 ssh 到**每个节点**跑 `npu-smi`，把样写入 `hw_samples`。
- 训练中：与 push 数据并存（各自 `sample_seq` 命名空间，互不覆盖）；
- 不训练时：**仍然采**，满足"和训练无关"的监控诉求。

## 实测拓扑（2026-10-10，见 docs/recon/pull-topology-20261010.md）

4 个节点共用入口 IP，**靠端口区分**（端口才是节点区分键）：

| 节点 | SSH 入口 | 卡数 |
|---|---|---|
| cp0  | `172.16.9.20:60722` | 8 |
| npu1 | `172.16.9.20:60622` | 8 |
| npu5 | `172.16.9.20:60822` | 8 |
| npu6 | `172.16.9.20:60922` | 8 |

> ⚠️ **身份坑**：`npu1/npu5/npu6` 的 DMI serial 在本轮实测中**各不相同**，
> 但 `machine-id` 历史上相同（镜像烘焙值）——沿用既有红线：
> **禁止**用 machine-id / hostname / Pod IP 当节点主键，只用**显式 node_id**。

## 红线（与客户端一致）

1. **绝不影响训练**：ssh + npu-smi 都是只读短命令，超时即弃；
2. **采不到写 null，不得用 0 冒充**；
3. **卡数可变**（4 或 8），不得硬编码；
4. **密钥只放文件系统 0600**，不进 DB / 文档 / 日志；
5. npu-smi **必须 root**，且要清理子进程避免僵尸（F3）。

## 用法

    python -m app.collector_pull --once              # 采一轮就退出（cron 用）
    python -m app.collector_pull --loop --interval 30  # 常驻（compose 用）
    python -m app.collector_pull --once --dry-run    # 只打印，不写库
"""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

log = logging.getLogger("trainlive.collector_pull")

# 节点级拉取样品的**宿主 run**（`hw_samples.run_id` 有 FK → runs，必须真实存在）。
# 用一个固定的伪 run 承载"无训练时的节点硬件监控"，与真实训练 run 完全隔离：
#   * `hw_samples.run_id` FK 得到满足；
#   * `/hardware` 的查询**不按 run 过滤**（`list_nodes_hw_latest`），所以照样能读到；
#   * 训练页/runs 列表用 `project` 过滤即可把这个伪 run 排除（见 NODE_LEVEL_PROJECT）。
NODE_LEVEL_RUN_ID = "__node_monitor__"
NODE_LEVEL_PROJECT = "__node_monitor__"
NODE_LEVEL_RUN_NAME = "node-hardware-monitor"


def ensure_node_monitor_run() -> str:
    """确保节点监控伪 run 存在**并刷新它的心跳**，返回其 run_id（幂等）。

    实测 bug（2026-10-20）：原来这里是 DO NOTHING —— 伪 run 只在**第一次**采集时被
    创建，之后 last_heartbeat_ms 永远停在那一刻，于是它自己变成了一条"疑似失联"的
    幽灵 run（页面上与真实训练混在一起）。它承载 CPU75 侧 pull 采集的存活语义，
    每次采集都应刷新心跳（与客户端 30 s 心跳同一节奏，见 docs/02 §7.5）。
    """
    from app.db import pool
    from app.models import records as R

    now = R.now_ms()
    with pool.connect() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO runs (run_id, client_run_id, project, run_name, status, provisional,
                                 node_id, nodes, started_at_ms, last_heartbeat_ms, last_step,
                                 total_steps, launcher, framework, config, expected, tags,
                                 counters, created_at_ms)
               VALUES (%s,%s,%s,%s,'running',TRUE,NULL,'[]'::jsonb,%s,%s,0,0,
                       NULL,NULL,NULL,NULL,'{"kind":"node_monitor"}'::jsonb,'{}'::jsonb,%s)
               ON CONFLICT (run_id) DO UPDATE SET
                   last_heartbeat_ms = GREATEST(COALESCE(runs.last_heartbeat_ms, 0),
                                                EXCLUDED.last_heartbeat_ms),
                   status = 'running'""",
            (NODE_LEVEL_RUN_ID, NODE_LEVEL_RUN_ID, NODE_LEVEL_PROJECT,
             NODE_LEVEL_RUN_NAME, now, now, now),
        )
        conn.commit()
    return NODE_LEVEL_RUN_ID

# 节点 → SSH 入口。可用环境变量 TRAINLIVE_PULL_NODES 覆盖（JSON 或 "id=host:port,id2=..."）。
# 端口是**节点区分键**（实测：4 节点共用 172.16.9.20）。
DEFAULT_NODES: tuple[tuple[str, str, int], ...] = (
    ("cp0", "172.16.9.20", 60722),
    ("npu1", "172.16.9.20", 60622),
    ("npu5", "172.16.9.20", 60822),
    ("npu6", "172.16.9.20", 60922),
)

DEFAULT_SSH_KEY = "/run/trainlive/pull_key"
DEFAULT_KNOWN_HOSTS = "/run/trainlive/known_hosts"


@dataclass
class NodeTarget:
    node_id: str
    host: str
    port: int
    cards: int = 0            # 上次采到的卡数（自适应，不写死 8）


@dataclass
class PullResult:
    node_id: str
    ok: bool
    cards: int = 0
    sample_duration_ms: float = 0.0
    error: Optional[str] = None
    cards_payload: list[dict] = field(default_factory=list)
    host: dict = field(default_factory=dict)


def parse_nodes(spec: str | None) -> list[NodeTarget]:
    """解析 `TRAINLIVE_PULL_NODES`（形如 `cp0=172.16.9.20:60722,npu1=172.16.9.20:60622`）。"""
    if not spec or not spec.strip():
        return [NodeTarget(node_id=n, host=h, port=p) for n, h, p in DEFAULT_NODES]
    out: list[NodeTarget] = []
    for chunk in spec.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        node_id, _, addr = chunk.partition("=")
        host, _, port = addr.partition(":")
        if not (node_id and host):
            log.warning("忽略无法解析的节点项：%r", chunk)
            continue
        out.append(NodeTarget(node_id=node_id.strip(), host=host.strip(),
                              port=int(port or 22)))
    return out


# ---------------------------------------------------------------------------
# SSH 执行（只读、限时、绝不留僵尸）
# ---------------------------------------------------------------------------
def run_ssh(target: NodeTarget, command: str, *, key: str, known_hosts: str | None,
            timeout_s: float, ssh_user: str = "root") -> tuple[bool, str, str, float]:
    """在节点上跑一条命令，返回 (ok, stdout, stderr, 耗时ms)。

    - `BatchMode=yes`：**绝不**交互式要密码（否则会挂住）；
    - `ConnectTimeout` + 外层 `timeout`：网络抖动及时放弃；
    - `StrictHostKeyChecking=accept-new` + 独立 known_hosts：不污染主 known_hosts；
    - 超时/失败一律返回 ok=False（调用方按"采不到"处理，写 null 而不是 0）。
    """
    args = [
        "ssh", "-o", "BatchMode=yes",
        "-o", f"ConnectTimeout={max(3, int(timeout_s))}",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", f"UserKnownHostsFile={known_hosts or DEFAULT_KNOWN_HOSTS}",
        "-o", "LogLevel=ERROR",
        "-p", str(target.port),
        "-i", key,
        f"{ssh_user}@{target.host}",
        command,
    ]
    started = time.monotonic()
    try:
        proc = subprocess.run(args, capture_output=True, text=True,
                              timeout=timeout_s + 5, check=False)
        elapsed_ms = (time.monotonic() - started) * 1000.0
        ok = proc.returncode == 0 and bool(proc.stdout.strip())
        return ok, proc.stdout, proc.stderr, elapsed_ms
    except subprocess.TimeoutExpired as exc:
        elapsed_ms = (time.monotonic() - started) * 1000.0
        out = exc.stdout.decode() if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        return False, out, "timeout", elapsed_ms
    except Exception as exc:  # 绝不因单个节点失败而中断整轮
        elapsed_ms = (time.monotonic() - started) * 1000.0
        return False, "", f"{type(exc).__name__}: {exc}", elapsed_ms


# npu-smi 必须 root；超时用 shell 兜底（节点无 coreutils timeout 时不影响）
NPU_INFO_CMD = "npu-smi info 2>/dev/null"


def collect_one(target: NodeTarget, *, key: str, known_hosts: str | None,
                timeout_s: float = 20.0, ssh_user: str = "root") -> PullResult:
    """采集单节点：ssh → `npu-smi info` → 解析。

    复用客户端**已验证的解析器** `trainlive.collector_npu.parse_info_table`
    （同一份实现，避免两套正则各自漂移）。
    """
    ok, out, err, ms = run_ssh(target, NPU_INFO_CMD, key=key, known_hosts=known_hosts,
                               timeout_s=timeout_s, ssh_user=ssh_user)
    if not ok:
        return PullResult(node_id=target.node_id, ok=False,
                          sample_duration_ms=ms, error=(err or "no output")[:300])

    cards = _parse_cards(out)
    if not cards:
        return PullResult(node_id=target.node_id, ok=False,
                          sample_duration_ms=ms, error="npu-smi 输出未解析到任何卡")
    payload = [_card_to_record(c) for c in cards]
    return PullResult(node_id=target.node_id, ok=True, cards=len(payload),
                      sample_duration_ms=ms, cards_payload=payload,
                      host=_host_from_output(out))


def _parse_cards(text: str) -> list[dict]:
    """调客户端解析器（`client/` 在镜像里位于 /app/client）。"""
    try:
        from trainlive.collector_npu import parse_info_table  # type: ignore
    except Exception as exc:  # pragma: no cover - 部署缺失时显式报错
        log.error("无法导入 trainlive.collector_npu（client 包缺失）：%s", exc)
        return []
    parsed = parse_info_table(text)
    return [parsed[k] for k in sorted(parsed.keys())]


# 契约字段（docs/02 §2.3）映射：客户端解析器的内部键 → hw.sample.cards 字段
_CARD_FIELD_MAP = (
    ("power_watts", "power_watts"),
    ("temp_celsius", "temp_celsius"),
    ("hbm_used_mb", "hbm_used_mb"),
    ("hbm_total_mb", "hbm_total_mb"),
    ("hbm_used_pct", "hbm_used_pct"),
    ("util_pct", "util_pct"),
    ("aicore_pct", "aicore_pct"),
)


def _card_to_record(card: dict) -> dict:
    """内部 card dict → 契约 cards[] 条目。**取不到 = 不写该键**（不得用 0 冒充）。"""
    out: dict[str, Any] = {"card_id": int(card["card_id"])}
    for src, dst in _CARD_FIELD_MAP:
        value = card.get(src)
        if value is not None:
            out[dst] = value
    # HBM 用量百分比：npu-smi info 只给 used/total → 这里补算，避免 UI 显示 —
    if "hbm_used_pct" not in out:
        used, total = card.get("hbm_used_mb"), card.get("hbm_total_mb")
        if used is not None and total:
            out["hbm_used_pct"] = round(100.0 * float(used) / float(total), 2)
    for key in ("npu_id", "chip_id", "health", "bus_id"):
        if card.get(key) is not None:
            out[key] = card[key]
    return out


def _host_from_output(text: str) -> dict:
    """从 npu-smi 输出尾部抽驱动/固件版本（取不到就留空，不编造）。"""
    host: dict[str, Any] = {}
    for line in text.splitlines():
        low = line.lower()
        if "driver version" in low or "驱动版本" in line:
            host["driver"] = line.split(":")[-1].strip()
        elif "firmware" in low or "固件" in line:
            host["firmware"] = line.split(":")[-1].strip()
    return host


# ---------------------------------------------------------------------------
# 落库
# ---------------------------------------------------------------------------
def _sample_seq_for(cur, *, node_id: str) -> int:
    """节点级 pull 样本的递增序号（与 push 的 sample_seq 互不干扰）。

    pull 用自己的 `NODE_LEVEL_RUN_ID` 命名空间；取该命名空间下当前最大值 +1。
    """
    row = cur.execute(
        "SELECT COALESCE(MAX(sample_seq), 0) AS s FROM hw_samples "
        "WHERE run_id = %s AND node_id = %s",
        (NODE_LEVEL_RUN_ID, node_id),
    ).fetchone()
    return int((row or {}).get("s") or 0) + 1


def store_sample(result: PullResult, *, interval_s: float, run_id: str = NODE_LEVEL_RUN_ID,
                 dry_run: bool = False) -> int:
    """把采集结果写入 hw_samples（`run_id` 用节点级哨兵，或指定真实 run）。

    返回写入行数（0 = 未写/冲突）。
    """
    if not result.ok or not result.cards_payload:
        return 0
    if dry_run:
        log.info("[dry-run] 将写入 node=%s cards=%d run_id=%s",
                 result.node_id, len(result.cards_payload), run_id)
        return len(result.cards_payload)

    from app.db import pool
    from app.models import records as R

    # 节点级样本需要一个真实存在的 run（hw_samples.run_id 有 FK）→ 幂等确保伪 run
    if run_id == NODE_LEVEL_RUN_ID:
        run_id = ensure_node_monitor_run()

    ts_ms = R.now_ms()
    rec = {
        "node_id": result.node_id,
        "interval_s": float(interval_s),
        "cards": result.cards_payload,
        "host": result.host,
        "partial": False,
        "sample_duration_ms": result.sample_duration_ms,
        # apply_hw_sample 落库时写 raw_ts_ms（采集时刻），必须给
        "ts_unix_ms": ts_ms,
    }
    with pool.connect() as conn, conn.cursor() as cur:
        rec["sample_seq"] = _sample_seq_for(cur, node_id=result.node_id)
        from app.db import queries as Q
        n = Q.apply_hw_sample(cur, run_id=run_id, rec=rec, ts_ms=ts_ms)
        # 节点级采样也刷新 nodes.last_seen_ms，让"节点是否在线"口径一致
        cur.execute("UPDATE nodes SET last_seen_ms = GREATEST(COALESCE(last_seen_ms,0), %s) "
                    "WHERE node_id = %s", (ts_ms, result.node_id))
        conn.commit()
    return n


# ---------------------------------------------------------------------------
# 主循环
# ---------------------------------------------------------------------------
def collect_round(targets: Sequence[NodeTarget], *, key: str, known_hosts: str | None,
                  interval_s: float, timeout_s: float, ssh_user: str,
                  dry_run: bool, run_id: str) -> list[PullResult]:
    results: list[PullResult] = []
    for target in targets:
        res = collect_one(target, key=key, known_hosts=known_hosts,
                          timeout_s=timeout_s, ssh_user=ssh_user)
        results.append(res)
        if res.ok:
            target.cards = res.cards
            try:
                written = store_sample(res, interval_s=interval_s, run_id=run_id, dry_run=dry_run)
                log.info("pull ok node=%s cards=%d written=%d %.0fms",
                         res.node_id, res.cards, written, res.sample_duration_ms)
            except Exception as exc:
                log.error("pull 落库失败 node=%s：%s", res.node_id, exc)
        else:
            # 采不到：**不写 0**，只记日志（硬件页会显示为"无数据/过期"）
            log.warning("pull fail node=%s err=%s %.0fms",
                        res.node_id, res.error, res.sample_duration_ms)
    return results


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="app.collector_pull",
                                description="cpu75 侧主动拉取 NPU 硬件（方案 B）")
    p.add_argument("--once", action="store_true", help="只采一轮就退出")
    p.add_argument("--loop", action="store_true", help="常驻循环")
    p.add_argument("--interval", type=float,
                   default=float(os.environ.get("TRAINLIVE_PULL_INTERVAL_S", "30")),
                   help="循环间隔秒（默认 30）")
    p.add_argument("--timeout", type=float,
                   default=float(os.environ.get("TRAINLIVE_PULL_TIMEOUT_S", "20")),
                   help="单节点 ssh 超时秒（默认 20）")
    p.add_argument("--key", default=os.environ.get("TRAINLIVE_PULL_KEY", DEFAULT_SSH_KEY))
    p.add_argument("--known-hosts",
                   default=os.environ.get("TRAINLIVE_PULL_KNOWN_HOSTS", DEFAULT_KNOWN_HOSTS))
    p.add_argument("--ssh-user", default=os.environ.get("TRAINLIVE_PULL_SSH_USER", "root"))
    p.add_argument("--nodes", default=os.environ.get("TRAINLIVE_PULL_NODES"),
                   help="覆盖节点表：cp0=172.16.9.20:60722,npu1=172.16.9.20:60622,...")
    p.add_argument("--run-id", default=NODE_LEVEL_RUN_ID,
                   help="写入的 run_id（默认节点级哨兵 __node__）")
    p.add_argument("--dry-run", action="store_true", help="只打印不写库")
    p.add_argument("--verbose", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [trainlive-pull] %(levelname)s %(message)s",
    )
    targets = parse_nodes(args.nodes)
    if not targets:
        log.error("没有可用节点（检查 --nodes / TRAINLIVE_PULL_NODES）")
        return 2
    if not args.dry_run and not os.path.exists(args.key):
        # 密钥缺失 = 全部节点都采不到；显式失败而不是静默采空
        log.error("SSH 私钥不存在：%s（需 0600，见 docs/recon/pull-topology-20261010.md）",
                  args.key)
        return 2

    log.info("pull 启动：nodes=%s interval=%.0fs key=%s dry_run=%s",
             [t.node_id for t in targets], args.interval, args.key, args.dry_run)

    if args.once or not args.loop:
        collect_round(targets, key=args.key, known_hosts=args.known_hosts,
                      interval_s=args.interval, timeout_s=args.timeout,
                      ssh_user=args.ssh_user, dry_run=args.dry_run, run_id=args.run_id)
        return 0

    while True:
        started = time.monotonic()
        try:
            collect_round(targets, key=args.key, known_hosts=args.known_hosts,
                          interval_s=args.interval, timeout_s=args.timeout,
                          ssh_user=args.ssh_user, dry_run=args.dry_run, run_id=args.run_id)
        except Exception as exc:  # 常驻进程绝不因单轮异常退出
            log.error("本轮采集异常：%s", exc)
        sleep_for = max(1.0, args.interval - (time.monotonic() - started))
        time.sleep(sleep_for)


if __name__ == "__main__":
    sys.exit(main())
