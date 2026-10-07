"""归档测试公共工具：构造"真实形态"的假 checkpoint、起 mock 服务端、跑 agent。

**纯标准库**（unittest），无需 pytest —— 这样才能在 cpu75 / CP0 上直接跑。

假 checkpoint 精心模仿 CP0 实测结构（docs/recon/cp0-recon.md §3.4）：
``save_root/iter_0000010/__<rank>_<shard>.distcp`` + ``.metadata``，
``save_root/latest_checkpointed_iteration.txt`` **最后写**（F13 的关键时序）。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (REPO_ROOT, HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from archiver.agent import Agent                                    # noqa: E402
from archiver.common import LogBuffer, build_manifest, sha256_file  # noqa: E402
from archiver.worker import ArchiveExecutor, MemoryJobStore          # noqa: E402
from mock_server import MockState, make_server                       # noqa: E402

TOKEN = "test-node-token"


# --------------------------------------------------------------------------- #
# 假 checkpoint
# --------------------------------------------------------------------------- #
def make_checkpoint(root: str, *, iteration: int = 10, shards: int = 4,
                    shard_bytes: int = 64 * 1024, hardlink_pairs: int = 1,
                    tracker_value: Optional[int] = None, write_tracker: bool = True,
                    write_metadata: bool = True, save_root_name: str = "chemcot",
                    ) -> Dict[str, Any]:
    """造一个 ``save_root/iter_0000010`` 形态的目录。

    ``hardlink_pairs``：把 ``__0_0.distcp`` 与 ``__1_0.distcp`` 做成硬链接（同 inode），
    模拟 DCP 跨 iter 共享分片的真实情况。
    """
    save_root = os.path.join(root, save_root_name)
    iter_name = "iter_%08d" % iteration
    iter_dir = os.path.join(save_root, iter_name)
    os.makedirs(iter_dir, exist_ok=True)
    files: List[str] = []
    for i in range(shards):
        p = os.path.join(iter_dir, "__0_%d.distcp" % i)
        with open(p, "wb") as fh:
            fh.write(bytes([(i * 7 + j) % 251 for j in range(shard_bytes)]))
        files.append(p)
    if write_metadata:
        with open(os.path.join(iter_dir, ".metadata"), "wb") as fh:
            fh.write(b"DCP-META" * 64)
    for k in range(hardlink_pairs):
        link_name = os.path.join(iter_dir, "__1_%d.distcp" % k)
        if os.path.exists(link_name):
            os.unlink(link_name)
        os.link(os.path.join(iter_dir, "__0_0.distcp"), link_name)
    if write_tracker:
        # 真实时序：tracker 在分片之后写 → 先 sleep 一点点保证 mtime 顺序
        time.sleep(0.01)
        with open(os.path.join(save_root, "latest_checkpointed_iteration.txt"), "w") as fh:
            fh.write("%d\n" % (tracker_value if tracker_value is not None else iteration))
    return {"save_root": save_root, "iter_dir": iter_dir, "iter_name": iter_name,
            "files": files, "iteration": iteration}


# --------------------------------------------------------------------------- #
# Mock 服务端 + agent
# --------------------------------------------------------------------------- #
class Harness:
    """起一个 mock 服务端（线程内），并提供 create_job / run_agent 便捷方法。"""

    def __init__(self, tmp_root: str, *, guard_ratio: float = 0.0,
                 quota_bytes: Optional[int] = None, allowed_root: Optional[str] = None) -> None:
        self.tmp_root = tmp_root
        self.target_root = allowed_root or os.path.join(tmp_root, "archive-root")
        os.makedirs(self.target_root, exist_ok=True)
        self.store = MemoryJobStore()
        self.worker_log = LogBuffer("worker")
        self.executor = ArchiveExecutor(self.store, allowed_roots=[self.target_root],
                                        guard_ratio=guard_ratio, quota_bytes=quota_bytes,
                                        logger=self.worker_log)
        self.srv = make_server(self.executor, port=0, token=TOKEN,
                               state=MockState())
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.agent_log = LogBuffer("agent")

    @property
    def url(self) -> str:
        return "http://127.0.0.1:%d" % self.port

    @property
    def state(self) -> MockState:
        return self.srv.api.state

    def received_bytes(self, job_id: str) -> int:
        return int(self.state.recv_bytes.get(job_id, 0))

    def create_job(self, src: str, **kw: Any) -> Dict[str, Any]:
        man = build_manifest(src)
        kw.setdefault("needed_bytes", man["apparent_bytes"])
        kw.setdefault("asset_id", "asset-" + os.path.basename(src))
        kw.setdefault("target_root", self.target_root)
        kw.setdefault("project", "qwen")
        kw.setdefault("run_name", "chemcot")
        kw.setdefault("asset_name", os.path.basename(src))
        res = self.executor.create_job(source_path=src, **kw)
        res["manifest"] = man
        return res

    def make_agent(self, **kw: Any) -> Agent:
        kw.setdefault("chunk_mib", 1)
        kw.setdefault("once", True)
        kw.setdefault("log", self.agent_log)
        return Agent(server=self.url, node_id="cp0", token=TOKEN, **kw)

    def run_agent(self, **kw: Any) -> Tuple[int, Agent]:
        ag = self.make_agent(**kw)
        rc = ag.loop()
        return rc, ag

    def job(self, job_id: str) -> Dict[str, Any]:
        return self.executor.get_job(job_id)

    def close(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()


def temp_dir(prefix: str = "tl-test-") -> str:
    return tempfile.mkdtemp(prefix=prefix)


def tree_sha256(root: str) -> Dict[str, str]:
    """``relpath → sha256``（用于逐文件比对源/目标）。"""
    from archiver.common import scan_tree
    return {f["relpath"]: sha256_file(os.path.join(root, f["relpath"])) for f in scan_tree(root)}


def inode_map(root: str) -> Dict[str, int]:
    from archiver.common import scan_tree
    return {f["relpath"]: f["ino"] for f in scan_tree(root)}
