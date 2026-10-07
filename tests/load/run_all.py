"""一次跑完全部演练并把 JSON 汇总到 --out-dir。

跑法：
    python tests/load/run_all.py --out-dir /tmp/load-results --factor 100 --hours 2
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def main() -> int:
    parser = argparse.ArgumentParser(description="trainlive 负载与保留演练（全部）")
    parser.add_argument("--dsn", default=None)
    parser.add_argument("--factor", type=float, default=100.0)
    parser.add_argument("--hours", type=float, default=2.0)
    parser.add_argument("--out-dir", default="/tmp/load-results")
    parser.add_argument("--skip", nargs="*", default=[], choices=["write_read", "retention", "longrun"])
    parser.add_argument("--port", type=int, default=18002)
    parser.add_argument("--workers", type=int, default=4,
                        help="uvicorn worker 数（生产 docs/01 用 4）")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    common = ["--factor", str(args.factor), "--port", str(args.port),
              "--workers", str(args.workers)]
    if args.dsn:
        common += ["--dsn", args.dsn]

    plans = {
        "write_read": [sys.executable, str(HERE / "drill_write_read.py"),
                       "--hours", str(args.hours), "--json", str(out_dir / "drill1_write_read.json")],
        "longrun": [sys.executable, str(HERE / "drill_longrun.py"),
                    "--json", str(out_dir / "drill4_longrun.json")],
        "retention": [sys.executable, str(HERE / "drill_retention.py"),
                      "--json", str(out_dir / "drill3_retention.json")],
    }
    summary: dict = {"started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "drills": {}}
    for name, command in plans.items():
        if name in args.skip:
            continue
        print(f"\n{'=' * 78}\n[run_all] {name}\n{'=' * 78}", flush=True)
        started = time.perf_counter()
        completed = subprocess.run(command + common, cwd=str(HERE.parents[1]))
        summary["drills"][name] = {"exit_code": completed.returncode,
                                   "seconds": round(time.perf_counter() - started, 2)}
        if completed.returncode != 0:
            print(f"[run_all] {name} 失败（exit={completed.returncode}）", file=sys.stderr)

    for name, path in (("write_read", "drill1_write_read.json"),
                       ("longrun", "drill4_longrun.json"),
                       ("retention", "drill3_retention.json")):
        candidate = out_dir / path
        if candidate.exists():
            summary["drills"].setdefault(name, {})["json"] = str(candidate)
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print("\n[run_all] 汇总:", json.dumps(summary, indent=2))
    return max((d.get("exit_code", 0) for d in summary["drills"].values()), default=0)


if __name__ == "__main__":
    raise SystemExit(main())
