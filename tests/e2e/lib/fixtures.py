"""按 docs/02 §2 造记录/信封的 fixture 工厂（verifier 自写，独立于实现方）。"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone

CST = timezone(timedelta(hours=8))


def ms(dt=None):
    return int((dt or datetime.now(timezone.utc)).timestamp() * 1000)


def iso(ms_val, tz=CST):
    return datetime.fromtimestamp(ms_val / 1000, tz).isoformat(timespec="milliseconds")


def envelope(records, *, batch_id=None, stream="hw", node_id="cp0", session_id=None,
             seq_lo=None, seq_hi=None, is_replay=False, sent_at_ms=None, offset_ms=0.0,
             client_extra=None, schema_version="1.0"):
    seqs = [r.get("seq") or r.get("sample_seq") or 0 for r in records] or [0]
    t = sent_at_ms if sent_at_ms is not None else ms()
    env = {
        "schema_version": schema_version,
        "batch_id": batch_id or str(uuid.uuid4()),
        "session_id": session_id or f"s-e2e-{uuid.uuid4().hex[:8]}",
        "client": {"name": "trainlive", "version": "e2e-verifier", "python": "3.11",
                   "pid": os.getpid(), "hostname": "e2e-host", "node_id": node_id,
                   "role": "sidecar", "local_rank": None},
        "sent_at": iso(t), "sent_at_unix_ms": t, "mono_ns": time.monotonic_ns(),
        "clock": {"offset_ms": offset_ms, "rtt_ms": 1.0, "synced_at_unix_ms": t,
                  "skew_warn": abs(offset_ms) > 5000},
        "stream": stream,
        "seq_lo": seq_lo if seq_lo is not None else min(seqs),
        "seq_hi": seq_hi if seq_hi is not None else max(seqs),
        "is_replay": is_replay,
        "records": records,
    }
    if client_extra:
        env["client"].update(client_extra)
    return env


def run_register(*, client_run_id, project="e2e-verify", run_name=None, node_id="cp0",
                 total_steps=None, key_params=None, nodes=None, started_at_ms=None):
    t = started_at_ms if started_at_ms is not None else ms()
    return {
        "type": "run.register", "record_id": str(uuid.uuid4()), "seq": 1,
        "ts": iso(t), "ts_unix_ms": t, "mono_ns": time.monotonic_ns(),
        "client_run_id": client_run_id,
        "run_name": run_name or client_run_id,
        "project": project, "status": "running",
        "started_at": iso(t), "started_at_unix_ms": t,
        "nodes": nodes or [{"node_id": node_id, "role": "trainer", "hostname": "e2e-host",
                            "ip": "127.0.0.1", "world_size": 8, "rank_offset": 0}],
        "launcher": {"script_path": "/e2e/train.sh", "log_path": "/e2e/train.log",
                     "cwd": "/e2e", "env_redacted": {}},
        "framework": {"name": "MindSpeed-MM", "parallel": "FSDP", "save_format": "dcp"},
        "config": {"path": "/e2e/config.yaml", "sha256": "0" * 64, "size_bytes": 100,
                   "key_params": key_params if key_params is not None else
                   {"lr": 1e-5, "train_iters": 30, "val_interval": 0}},
        "expected": {"total_steps": total_steps or 30, "hw_interval_s": 15,
                     "metric_keys": ["train/loss", "train/lr", "train/grad_norm"]},
        "tags": {"e2e": "1"}, "extra": {},
    }


def metrics_record(step, values, *, seq=None, stream="train", ts_ms=None,
                   tz=CST, iso_override=None):
    t = ts_ms if ts_ms is not None else ms()
    return {"type": "metrics", "record_id": str(uuid.uuid4()), "seq": seq or step,
            "ts": iso_override or iso(t, tz), "ts_unix_ms": t,
            "mono_ns": time.monotonic_ns(), "stream": stream, "step": step,
            "values": dict(values)}


def hw_sample(node_id, sample_seq, ncards, *, ts_ms=None, interval_s=15.0, partial=False,
              util_base=90):
    t = ts_ms if ts_ms is not None else ms()
    cards = []
    for i in range(ncards):
        cards.append({
            "card_id": i, "npu_id": i, "chip_id": 0, "health": "OK",
            "bus_id": f"0000:{0x81 + i:02x}:00.0",
            "util_pct": util_base + (i % 5), "aicore_pct": util_base - 3 + (i % 4),
            "aivector_pct": 10 + i, "hbm_bw_pct": 55 + i, "ctrlcpu_pct": 5 + i,
            "hbm_used_mb": 28000.0 + i * 10, "hbm_total_mb": 32768.0,
            "hbm_used_pct": round(100.0 * (28000.0 + i * 10) / 32768.0, 2),
            "temp_celsius": 60.0 + i, "power_watts": 380.0 + i, "freq_mhz": None,
        })
    return {"type": "hw.sample", "record_id": str(uuid.uuid4()), "seq": sample_seq,
            "ts": iso(t), "ts_unix_ms": t, "mono_ns": time.monotonic_ns(), "stream": "hw",
            "node_id": node_id, "sample_seq": sample_seq, "interval_s": interval_s,
            "sample_duration_ms": 1200, "partial": partial, "cards": cards,
            "host": {"cpu_util_pct": 40.0, "mem_used_mb": 1000.0, "mem_total_mb": 2048.0},
            "extra": {}}


def event_record(kind, *, step=None, severity="info", message=None, payload=None, seq=None,
                 ts_ms=None):
    t = ts_ms if ts_ms is not None else ms()
    return {"type": "event", "record_id": str(uuid.uuid4()), "seq": seq or (step or 1),
            "ts": iso(t), "ts_unix_ms": t, "mono_ns": time.monotonic_ns(),
            "stream": "events", "event_id": str(uuid.uuid4()), "kind": kind,
            "severity": severity, "step": step, "message": message,
            "payload": payload or {}}


def heartbeat(status="running", *, last_step=None, total_steps=None, counters=None, seq=1):
    t = ms()
    return {"type": "run.heartbeat", "record_id": str(uuid.uuid4()), "seq": seq,
            "ts": iso(t), "ts_unix_ms": t, "mono_ns": time.monotonic_ns(),
            "status": status,
            "progress": {"last_step": last_step, "total_steps": total_steps},
            "last_step": last_step, "total_steps": total_steps,
            "counters": counters or {"records_sent_total": 1, "records_dropped_total": 0,
                                     "batches_replayed_total": 0, "buffer_backlog_batches": 0}}


def finish(status="finished", *, last_step=None, total_steps=None, exit_code=0):
    t = ms()
    return {"type": "run.finish", "record_id": str(uuid.uuid4()), "seq": 999,
            "ts": iso(t), "ts_unix_ms": t, "mono_ns": time.monotonic_ns(),
            "status": status, "exit_code": exit_code,
            "finished_at": iso(t), "finished_at_unix_ms": t, "duration_s": 60.0,
            "final": {"last_step": last_step, "total_steps": total_steps},
            "summary": {}, "counters": {}}


# --------------------------------------------------------------------------
# 训练日志 fixture —— **必须逐字复刻 CP0 真机格式**
# 来源：docs/recon/cp0-recon.md §3.3 与 §7.2 的原文样例（不是自己编的格式）
# --------------------------------------------------------------------------
# 真机原文（Rank 0；注意 `iteration` 与 `1/` 之间是**多空格**，
# 指标是 `key: value` 冒号形式，loss/lr 为 %.6E 大写 E）：
# [Rank 0 | Local Rank 0] 2026-10-05 03:18:19,759 INFO [mindspeed_mm.fsdp.train.train_engine:48]
#   =>  [2026-10-05 03:18:19] iteration        1/      30 | consumed samples:            8 |
#      elapsed time per iteration (ms): 55721.0 | learning rate: 0.000000E+00 |
#      global batch size:     8 | loss: 1.141715E+00 | grad norm: 71.416 |
ITER_LINE = (
    "[Rank 0 | Local Rank 0] {date} INFO [mindspeed_mm.fsdp.train.train_engine:48] =>  "
    "[{date_noms}] iteration {it:>8d}/{total:>8d} | consumed samples: {cs:>12d} | "
    "elapsed time per iteration (ms): {el:.1f} | learning rate: {lr:.6E} | "
    "global batch size: {gbs:>6d} | loss: {loss:.6E} | grad norm: {gn:.3f} |"
)
# 真机原文（checkpoint 行；模块名 dcp_checkpointer）：
# [Rank 0 | Local Rank 0] 2026-10-05 03:51:35,720 INFO [mindspeed_mm.fsdp.checkpoint.dcp_checkpointer:48]
#   => Saved checkpoint to ./save_path/iter_0000030
CKPT_LINE = ("[Rank 0 | Local Rank 0] {date} INFO "
             "[mindspeed_mm.fsdp.checkpoint.dcp_checkpointer:48] => Saved checkpoint to {path}")
# 真机原文（F14，%.6E 大写 E，仅 Rank 0，独立一行）：
# [Rank 0 | Local Rank 0] 2026-10-05 12:03:41,456 INFO [mindspeed_mm.fsdp.train.train_engine:48]
#   =>   [2026-10-05 12:03:41] ** validation after iteration 100 ** | validation steps: 20 |
#      validation loss: 1.234567E-01 |
VAL_LINE = ("[Rank 0 | Local Rank 0] {date} INFO [mindspeed_mm.fsdp.train.train_engine:48] =>  "
            " [{date_noms}] ** validation after iteration {it} ** | validation steps: {steps} | "
            "validation loss: {loss:.6E} |")


def _date(i=0, ms=True):
    """递增的日志时间戳，格式与真机一致。
    真机：行首 `2026-10-05 03:18:19,759`（带毫秒），方括号内 `[2026-10-05 03:18:19]`（不带毫秒）。
    """
    import time as _t
    base = 1791387000 + i * 45  # 2026-10-08 附近
    st = _t.strftime("%Y-%m-%d %H:%M:%S", _t.localtime(base))
    return st + (f",{(i * 137) % 1000:03d}" if ms else "")


def iter_line(it, total=30, loss=0.8421, lr=9.5e-6, gn=1.732, el=45.1, tf=None, rank=0,
              consumed=None, gbs=8, date=None):
    """真机格式的 iteration 行（rank 参数仅为兼容旧调用，真机只有 Rank 0）。"""
    return ITER_LINE.format(date=date or _date(it), date_noms=_date(it, ms=False),
                            it=it, total=total,
                            cs=consumed if consumed is not None else it * gbs,
                            el=el, lr=lr, gbs=gbs, loss=loss, gn=gn)


def ckpt_line(path, date=None):
    return CKPT_LINE.format(date=date or _date(0), path=path)


def val_line(it, steps=12, loss=0.1234568, date=None):
    return VAL_LINE.format(date=date or _date(it), date_noms=_date(it, ms=False),
                           it=it, steps=steps, loss=loss)


# --------------------------------------------------------------------------
# F13：假 checkpoint 目录构造（两种"未写完"形态）
# --------------------------------------------------------------------------
def make_checkpoint(root, iter_n, *, n_shards=128, tracker_value=None, dicts=True,
                    write_metadata=True, pad_bytes=1024):
    """造一个 DCP 形态的 iter_N 目录。

    tracker_value: None ⇒ 不写 tracker；数字 ⇒ tracker 写成该值
    n_shards:     实际写出的 .distcp 分片数（F13 要求 128 齐全）
    write_metadata: 是否写 iter_N/.metadata
    → 返回 {'dir':…, 'tracker':…, 'n_shards':…}
    """
    os.makedirs(root, exist_ok=True)
    d = os.path.join(root, f"iter_{iter_n:07d}")
    os.makedirs(d, exist_ok=True)
    for i in range(n_shards):
        # 前两个分片硬链接到同一 inode（F5 去重用）
        p = os.path.join(d, f"__{i}_0.distcp")
        with open(p, "wb") as f:
            f.write(bytes([i % 251]) * pad_bytes)
    if n_shards >= 2:
        try:
            os.unlink(os.path.join(d, "__1_0.distcp"))
            os.link(os.path.join(d, "__0_0.distcp"), os.path.join(d, "__1_0.distcp"))
        except OSError:
            pass
    if write_metadata:
        with open(os.path.join(d, ".metadata"), "w") as f:
            f.write("dcp-metadata\n")
    if dicts:
        with open(os.path.join(root, "common.pt"), "wb") as f:
            f.write(b"common")
    tracker = os.path.join(root, "latest_checkpointed_iteration.txt")
    if tracker_value is not None:
        with open(tracker, "w") as f:
            f.write(str(tracker_value))
    return {"dir": d, "tracker": tracker, "n_shards": n_shards,
            "tracker_value": tracker_value}


def sha256_tree(root):
    """{relpath: sha256}，跳过 tracker 与 .metadata 之外的一切照算。"""
    import hashlib
    out = {}
    for dirpath, _dirs, names in os.walk(root):
        for n in names:
            p = os.path.join(dirpath, n)
            h = hashlib.sha256()
            with open(p, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            out[os.path.relpath(p, root)] = h.hexdigest()
    return out


def apparent_size(root):
    return sum(os.path.getsize(os.path.join(dp, n))
               for dp, _d, ns in os.walk(root) for n in ns)


def unique_inode_size(root):
    """按 (dev,ino) 去重后的真实字节数（F5 去重声明的独立复算口径）。"""
    seen, total = set(), 0
    for dp, _d, ns in os.walk(root):
        for n in ns:
            p = os.path.join(dp, n)
            st = os.stat(p)
            key = (st.st_dev, st.st_ino)
            if key in seen:
                continue
            seen.add(key)
            total += st.st_size
    return total


def tmpdir(prefix="tl-e2e-"):
    p = tempfile.mkdtemp(prefix=prefix)
    return p


def rmtree(p):
    shutil.rmtree(p, ignore_errors=True)
