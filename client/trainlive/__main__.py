"""CLI：`python3 -m trainlive {sidecar|doctor}`。

- **sidecar**：零侵入采集（tail 训练日志 + NPU 分层采样 + 上报），不改训练脚本一行；
- **doctor**：部署自检（连通性/证书/token/缓冲目录/NPU 通道/日志可读/零依赖）。

sidecar 是**独立进程**：信号处理器只在这里安装，导入模式绝不碰训练进程的信号。
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
from typing import Optional

from . import __version__
from .config import Config
from .node_identity import resolve as resolve_identity
from .runtime import Runtime
from .util import Logger, set_default_logger

DEFAULT_LOG_LIMIT = 0


# ---------------------------------------------------------------------------
# 参数
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="trainlive",
                                description="trainlive 训练侧采集客户端（零第三方依赖）")
    p.add_argument("--version", action="version", version="trainlive %s" % __version__)
    sub = p.add_subparsers(dest="cmd", required=True)

    # --- sidecar ---
    s = sub.add_parser("sidecar", help="零侵入 sidecar：tail 日志 + 采集 NPU + 上报")
    s.add_argument("--log", dest="log_path", required=True,
                   help="训练日志文件（tee 产物）")
    s.add_argument("--config", dest="config_path", default=None, help="训练 YAML（登记摘要）")
    s.add_argument("--script", dest="script_path", default=None, help="训练启动脚本")
    s.add_argument("--run-name", default=None)
    s.add_argument("--client-run-id", dest="client_run_id", default=None,
                   help="显式指定 run 标识（默认由 --run-name 推导；用于强制新建或强制续接同一 run）")
    s.add_argument("--project", "--experiment", dest="project", default=None,
                   help="分组名（兼容 CP0 mlflow sidecar 的 --experiment）")
    s.add_argument("--node", dest="node_id", default=None,
                   help="节点逻辑名（显式优先；F1 严禁用 machine-id/Pod 名）")
    s.add_argument("--server", default=None, help="https://172.16.12.75:15001")
    s.add_argument("--token-file", default=None, help="节点 token 文件（0600）")
    s.add_argument("--ca-bundle", default=None, help="内部 CA 证书路径")
    s.add_argument("--config-file", default=None, help="客户端 JSON 配置文件")
    s.add_argument("--checkpoint-root", default=None, help="save_path，用于 checkpoint 事件")
    s.add_argument("--hw-interval", dest="hw_interval_s", type=float, default=None,
                   help="T1 npu-smi info 间隔秒（默认 5）")
    s.add_argument("--hw-watch-interval", dest="hw_watch_interval_s", type=float,
                   default=None, help="T2 watch 间隔秒（默认 10）")
    s.add_argument("--hw-usages-interval", "--hw-deep-interval",
                   dest="hw_usages_interval_s", type=float, default=None,
                   help="T3 逐卡 usages 间隔秒（默认 300；--hw-deep-interval 为兼容别名）")
    s.add_argument("--register-assets", dest="register_assets", action="store_true",
                   default=None, help="checkpoint 落盘时登记资产（默认开）")
    s.add_argument("--no-register-assets", dest="register_assets", action="store_false",
                   default=None)
    s.add_argument("--upload-config", action="store_true", default=None,
                   help="（兼容保留）配置以 sha256+路径登记进 run.register；不新增上传端点")
    s.add_argument("--upload-script", action="store_true", default=None,
                   help="（兼容保留）启动脚本以 sha256+路径登记进 run.register")
    s.add_argument("--no-hw", dest="hw_enabled", action="store_false", default=None,
                   help="完全关闭 NPU 采集")
    s.add_argument("--buffer-dir", default=None)
    s.add_argument("--buffer-max-mb", type=int, default=None)
    s.add_argument("--poll-interval", dest="poll_interval_s", type=float, default=None,
                   help="日志 tail 轮询间隔秒（默认 1.0）")
    s.add_argument("--from-start", action="store_true", default=None,
                   help="从日志开头回放（导入历史 run 用）")
    s.add_argument("--finish-grace", dest="finish_grace_s", type=float, default=None,
                   help="收尾最长等待秒（默认 600）")
    s.add_argument("--finish-idle-gap", dest="finish_idle_gap_s", type=float, default=None,
                   help="日志静默多少秒算结束（默认 300）")
    s.add_argument("--no-exit-on-parent-exit", dest="exit_on_parent_exit",
                   action="store_false", default=None)
    s.add_argument("--max-seconds", type=float, default=None,
                   help=">0：到点强制收尾退出（测试/短跑用）")
    s.add_argument("--dry-run", action="store_true", default=None,
                   help="不联网：批次落盘到 --dry-run-dir 便于离线核对")
    s.add_argument("--dry-run-dir", default=None)
    s.add_argument("--log-file", default=None, help="sidecar 自己的日志文件")
    s.add_argument("--log-level", default=None)
    s.add_argument("--insecure-tls", action="store_true", default=None,
                   help="关闭证书校验（仅排障；会在 snapshot.warnings 留痕）")

    # --- doctor ---
    d = sub.add_parser("doctor", help="部署自检（不改任何东西）")
    d.add_argument("--server", default=None)
    d.add_argument("--node", dest="node_id", default=None)
    d.add_argument("--token-file", default=None)
    d.add_argument("--ca-bundle", default=None)
    d.add_argument("--buffer-dir", default=None)
    d.add_argument("--log", dest="log_path", default=None)
    d.add_argument("--config-file", default=None)
    d.add_argument("--skip-network", action="store_true", default=None,
                   help="只做本地检查")
    d.add_argument("--skip-hw", action="store_true", default=None,
                   help="跳过 npu-smi 检查")
    d.add_argument("--json", action="store_true", default=None,
                   help="以 JSON 输出结果")
    return p


def _cli_dict(args: argparse.Namespace) -> dict:
    """把 argparse 结果转成「只含显式传入项」的扁平字典。"""
    out = {}
    for k, v in vars(args).items():
        if k in ("cmd",) or v is None:
            continue
        out[k] = v
    return out


# ---------------------------------------------------------------------------
# sidecar
# ---------------------------------------------------------------------------

class StopFlag:
    def __init__(self) -> None:
        self.reason: Optional[str] = None

    def request(self, reason: str) -> None:
        if self.reason is None:
            self.reason = reason


def cmd_sidecar(args: argparse.Namespace) -> int:
    cfg = Config.load(cli=_cli_dict(args), env=os.environ,
                      config_file=args.config_file)
    if args.log_file:
        cfg = cfg.replace(log_file=args.log_file)
    logger = Logger("trainlive-sidecar", cfg.log_level, cfg.log_file)
    set_default_logger(logger)
    logger.info("trainlive sidecar %s 启动（pid=%s）" % (__version__, os.getpid()))
    logger.info("配置：%s" % cfg.describe())

    stop = StopFlag()

    def _handler(signum, _frame):                    # 只设 flag，不做 IO（docs/02 §4.5-11）
        stop.request("signal:%s" % signum)

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _handler)
        except Exception:
            pass

    rt = Runtime(cfg, role="sidecar", logger=logger)
    rt.start()
    from .runtime import set_current
    set_current(rt)

    t0 = time.monotonic()
    status = "finished"
    exit_code = 0
    drain_s = 30.0
    parent_gone_since: Optional[float] = None
    grace_deadline: Optional[float] = None

    try:
        while True:
            if stop.reason:
                logger.info("收到停止信号（%s），开始收尾" % stop.reason)
                status = "aborted"
                break
            now = time.monotonic()
            cond = rt.finish_conditions()
            if cond.get("done"):
                logger.info("结束判定成立（%s），开始收尾" % json.dumps(cond, ensure_ascii=False))
                status = "finished"
                break
            if rt.failure_excerpt:
                if grace_deadline is None:
                    grace_deadline = now + min(cfg.finish_grace_s, 60.0)
                    logger.warn("检测到训练失败标记，%.0fs 后收尾" % 60.0)
                elif now >= grace_deadline:
                    status = "failed"
                    exit_code = 1
                    break
            if cfg.exit_on_parent_exit and cfg.max_seconds <= 0:
                if os.getppid() == 1:
                    if parent_gone_since is None:
                        parent_gone_since = now
                        logger.info("父进程已退出，%.0fs 后收尾" % cfg.parent_exit_grace_s)
                    elif now - parent_gone_since > cfg.parent_exit_grace_s:
                        # 已检测到训练失败标记时，失败必须优先于"父进程退出"的推断，
                        # 否则会把 failed 报成 aborted/finished（真机踩过）。
                        if rt.failure_excerpt:
                            status = "failed"
                            exit_code = 1
                        else:
                            status = "finished" if cond.get("reached_total") else "aborted"
                        break
            if cfg.max_seconds > 0 and (now - t0) >= cfg.max_seconds:
                logger.info("达到 --max-seconds=%.1f，收尾退出" % cfg.max_seconds)
                break
            if cfg.max_seconds > 0:
                drain_s = 10.0
            time.sleep(0.2)
    except KeyboardInterrupt:
        status = "aborted"
    finally:
        try:
            rt.finish(status, exit_code=exit_code, drain_s=drain_s,
                      summary={"uptime_s": round(time.monotonic() - t0, 1)})
        except Exception:
            pass
    return 0


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------

def cmd_doctor(args: argparse.Namespace) -> int:
    cfg = Config.load(cli=_cli_dict(args), env=os.environ,
                      config_file=args.config_file)
    glog = Logger("trainlive-doctor", "info", to_stdout=not args.json)
    results = []

    def check(name: str, ok: Optional[bool], detail: str = "") -> None:
        results.append({"check": name, "ok": ok, "detail": detail})
        if not args.json:
            mark = "OK " if ok else ("WARN" if ok is None else "FAIL")
            print("[%s] %-24s %s" % (mark, name, detail))

    # 1. 零依赖自检（F15：CP0 四个 pip 源全不可达，零依赖是硬要求）
    try:
        from .selfcheck import third_party_imports
        bad = third_party_imports()
        check("zero_dependency", not bad, "非标准库 import: %s" % (bad or "无"))
    except Exception as exc:
        check("zero_dependency", None, "自检不可用: %s" % exc)

    check("python", sys.version_info >= (3, 9), sys.version.split()[0])

    # 2. 节点身份（F1）
    ident = resolve_identity(cfg.node_id, env=os.environ)
    check("node_id", ident.source in ("explicit", "file", "product_serial"),
          "node_id=%s source=%s dmi_serial=%s boot_id=%s"
          % (ident.node_id, ident.source, ident.dmi_serial,
             (ident.boot_id or "")[:8]))
    if ident.source in ("hostname", "fallback"):
        check("node_id_stability", None,
              "自动探测回落到 hostname（Pod 重建会变），建议显式 --node")

    # 3. token
    tok = cfg.resolve_token()
    try:
        st = os.stat(cfg.token_file)
        mode = oct(st.st_mode & 0o777)
    except Exception:
        mode = "缺失"
    check("token_file", bool(tok), "%s mode=%s（内容不打印）" % (cfg.token_file, mode))

    # 4. CA
    ca_ok = os.path.isfile(cfg.ca_bundle) if cfg.ca_bundle else False
    check("ca_bundle", ca_ok, "%s%s" % (cfg.ca_bundle,
                                        "" if ca_ok else "（不存在 → 证书校验会失败）"))

    # 5. 缓冲目录（必须在本地盘、可写、有空间）
    try:
        os.makedirs(cfg.buffer_dir, exist_ok=True)
        probe = os.path.join(cfg.buffer_dir, ".doctor_probe")
        with open(probe, "w") as fh:
            fh.write("ok")
        os.unlink(probe)
        st = os.statvfs(cfg.buffer_dir)
        free_mb = st.f_bavail * st.f_frsize / 1048576.0
        check("buffer_dir", True, "%s free=%.0fMB" % (cfg.buffer_dir, free_mb))
        if free_mb < cfg.buffer_max_mb:
            check("buffer_capacity", None,
                  "可用 %.0fMB < buffer_max_mb=%dMB" % (free_mb, cfg.buffer_max_mb))
    except Exception as exc:
        check("buffer_dir", False, "%s: %s" % (cfg.buffer_dir, exc))

    # 6. 网络：/healthz（免鉴权）+ /time + /capabilities
    if not args.skip_network:
        from .transport import Transport
        tr = Transport(cfg, glog)
        try:
            r = tr.healthz()
            check("healthz", r.ok, "status=%s %s" % (r.status, r.body or r.error))
            t0 = time.time()
            r2 = tr.get_time()
            t1 = time.time()
            if r2.ok:
                srv = r2.body.get("ts_unix_ms")
                mid = (t0 + t1) / 2.0
                off = (srv - mid * 1000.0) if isinstance(srv, (int, float)) else None
                rtt = (t1 - t0) * 1000.0
                check("time_sync", True,
                      "offset≈%.0fms rtt≈%.0fms（±半个 RTT）" % (off, rtt)
                      if off is not None else "no ts")
                if off is not None and abs(off) > 5000:
                    check("time_sync_skew", None,
                          "本地与服务器差 %.1f s（>5s）：数据用 offset 校正，"
                          "但证书校验用系统时钟，建议校时" % (off / 1000.0))
            else:
                check("time_sync", False, "%s" % (r2.error,))
            r3 = tr.capabilities()
            check("capabilities", r3.ok, "status=%s" % r3.status)
        except Exception as exc:
            check("network", False, "%s: %s" % (type(exc).__name__, exc))
        finally:
            tr.close()

    # 7. NPU 通道（三层耗时 + 卡数）
    if not args.skip_hw:
        from .collector_npu import NpuCollector
        col = NpuCollector(smi_path=cfg.npu_smi_path, card_count=cfg.hw_card_count,
                           fast_interval_s=cfg.hw_interval_s,
                           watch_interval_s=cfg.hw_watch_interval_s,
                           usages_interval_s=cfg.hw_usages_interval_s,
                           watch_enabled=cfg.hw_watch_enabled, buffer_dir=cfg.buffer_dir)
        st = col.selftest()
        check("npu_info", st.get("available"),
              "T1=%sms 卡数=%s" % (st["timings"].get("info_ms"), st.get("card_count")))
        check("npu_watch", st.get("watch_available"),
              "T2=%sms watch_runs=%s killed=%s" % (st["timings"].get("watch_ms"),
                                                   st.get("watch_runs"),
                                                   st.get("watch_killed")))
        check("npu_usages", st.get("usages_available"),
              "T3=%sms" % st["timings"].get("usages_single_ms"))
        for w in st.get("warnings") or []:
            check("npu_warning", None, w)

    # 8. 日志可读
    if cfg.log_path:
        check("log_path", os.path.isfile(cfg.log_path), cfg.log_path)

    failed = [r for r in results if r["ok"] is False]
    if args.json:
        print(json.dumps({"ok": not failed, "config": cfg.describe(),
                          "results": results}, ensure_ascii=False, indent=2))
    else:
        print("\n结论：%s（失败 %d 项）" % ("通过" if not failed else "存在失败项",
                                          len(failed)))
    return 0 if not failed else 1


def main(argv: Optional[list] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.cmd == "sidecar":
        return cmd_sidecar(args)
    if args.cmd == "doctor":
        return cmd_doctor(args)
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
