#!/usr/bin/env python3
"""测试用"假训练"脚本：按真实 MindSpeed-MM 日志格式写 iteration / val / checkpoint 行。

真实格式来自 `docs/recon/cp0-recon.md` §3.3（iteration / checkpoint）与 §7.2（val，F14）。
还会造一个**符合 F13 完成判据**的 checkpoint 目录（tracker ≥ N + .metadata + 128 分片）。
"""

from __future__ import annotations

import argparse
import os
import sys
import time

ITER_TPL = ("[Rank 0 | Local Rank 0] {date} INFO "
            "[mindspeed_mm.fsdp.train.train_engine:48] =>  [{date}] "
            "iteration {step:>8}/{total:>8} | consumed samples: {samples:>12} | "
            "elapsed time per iteration (ms): {ms} | learning rate: {lr} | "
            "global batch size: {gbs:>6} | loss: {loss} | grad norm: {grad} |\n")

VAL_TPL = ("[Rank 0 | Local Rank 0] {date} INFO "
           "[mindspeed_mm.fsdp.train.train_engine:48] =>   [{date}] "
           "** validation after iteration {step} ** | validation steps: {vsteps} | "
           "validation loss: {loss:.6E} |\n")

SAVE_TPL = ("[Rank 0 | Local Rank 0] {date} INFO "
            "[mindspeed_mm.fsdp.checkpoint.dcp_checkpointer:48] => "
            "Saved checkpoint to {path}\n")


def make_checkpoint(save_root: str, step: int, shards: int = 128) -> str:
    d = os.path.join(save_root, "iter_%07d" % step)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, ".metadata"), "w") as fh:
        fh.write("fake-dcp-metadata\n")
    for i in range(shards):
        with open(os.path.join(d, "__%d_%d.distcp" % (i % 8, i // 8)), "w") as fh:
            fh.write("x" * 16)
    with open(os.path.join(save_root, "latest_checkpointed_iteration.txt"), "w") as fh:
        fh.write(str(step))
    return d


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--log", required=True)
    ap.add_argument("--steps", type=int, default=15)
    ap.add_argument("--interval", type=float, default=0.05)
    ap.add_argument("--val-every", type=int, default=0, help=">0：每 N 步打一行 val")
    ap.add_argument("--save-root", default=None, help="给定则造 F13 合格的 checkpoint")
    ap.add_argument("--hold", type=float, default=0.0, help="收尾后继续静默的秒数")
    args = ap.parse_args()

    with open(args.log, "a", buffering=1, encoding="utf-8") as fh:
        fh.write("[Rank 0 | Local Rank 0] 2026-10-05 03:18:00,001 INFO "
                 "[mindspeed_mm.fsdp.train.train_engine:48] =>  "
                 "The `adamw_swap` optimizer may result in training performance "
                 "degradation.\n")
        for step in range(1, args.steps + 1):
            fh.write(ITER_TPL.format(
                date="2026-10-05 03:%02d:%02d" % (step // 60, step % 60),
                step=step, total=args.steps, samples=8 * step,
                ms="%0.1f" % (1000.0 + step), lr="%0.6E" % (1e-5 * step / args.steps),
                gbs=8, loss="%0.6E" % (1.0 / (step + 1)),
                grad="%0.3f" % (10.0 / step)))
            fh.flush()
            if args.val_every and step % args.val_every == 0:
                fh.write(VAL_TPL.format(date="2026-10-05 03:%02d:%02d" % (step // 60,
                                                                         step % 60),
                                        step=step, vsteps=20, loss=0.1 / step))
                fh.flush()
            time.sleep(args.interval)
        if args.save_root:
            d = make_checkpoint(args.save_root, args.steps)
            fh.write(SAVE_TPL.format(date="2026-10-05 04:00:00", path=d))
            fh.flush()
    if args.hold:
        time.sleep(args.hold)
    return 0


if __name__ == "__main__":
    sys.exit(main())
