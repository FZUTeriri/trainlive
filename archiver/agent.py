"""节点侧归档 agent（纯标准库，随客户端包分发到节点）。

用法
----
::

    python3 -m archiver.agent --server https://172.16.12.75:15001 --node cp0 \
        --token-file /root/.trainlive_token --ca-file /etc/trainlive/ca.crt

    # 单次执行（cron / 手工触发）：跑完一个作业就退出
    python3 -m archiver.agent ... --once

    # 只做 dry-run 估算，不领作业（离线可用）
    python3 -m archiver.agent --estimate /home/.../save_path/chemcot/iter_0000809

    # 清理 24h 前被 rename 的已删除源目录
    python3 -m archiver.agent --purge-deleted /home/.../save_path

流程（对应 docs/03 §5 的 M2/M6/M7/M8）
---------------------------------------
1. ``M2 GET /api/v1/archive/jobs?node_id=…&lease=true&lease_s=300`` 原子领作业；
2. 扫描源目录 → 清单（含 ``(st_dev, st_ino)`` 硬链接组）→ dry-run 估算 → ``M7`` 上报；
3. 逐文件分块 ``M6 PUT``（``Content-Range`` + ``offset`` → **断点续传**），
   同一 inode 组**只传一次**，其余成员用 ``?link_to=`` 空体 PUT 让服务端 ``os.link`` 还原；
4. 每个文件完成 /每 N MiB 上报 ``M7`` 进度（速率/ETA/当前文件/日志尾部）；
5. ``M8 POST complete`` → 服务端独立复核 → ``archived``。

工程要点（"上报绝不影响训练"）
------------------------------
- 节点**只用 Bearer token**，不持有 UI 的 basic-auth 口令（契约 v1.3 安全边界）；
- 独立进程、单线程、异常全吞（只记录日志），**退出码不传播给训练进程**；
- 网络中断指数退避重试，按服务端返回的 ``next_offset`` 续传，不重传已完成的文件；
- 限速 ``--bwlimit-kbps``（默认不限；训练期间建议 1600000 = 200 MB/s）；
- 不写 ``/dev/shm``（CP0 只有 64 MB），需要落盘的只有小体积极小的状态。
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import shutil
import sys
import time
import urllib.parse
from typing import Any, Dict, Iterator, List, Optional, Tuple

from . import VERSION
from .common import (CHUNK, LogBuffer, RateLimiter, build_manifest, estimate_transfer,
                     human_bytes, human_duration, iter_file_chunks, manifest_sha256, now_ms,
                     read_json, atomic_write_json, sha256_file)
from .http_client import ApiError, HttpClient, default_ca_file
from .readiness import check_readiness, find_save_root, parse_iteration

DEFAULT_POLL_S = 10
DEFAULT_CHUNK_MIB = 64
DELETE_SUFFIX = ".deleted."
PURGE_AFTER_S = 24 * 3600


class Agent:
    def __init__(self, *, server: str, node_id: str, token: Optional[str] = None,
                 ca_file: Optional[str] = None, insecure: bool = False,
                 bwlimit_kbps: Optional[int] = None, chunk_mib: int = DEFAULT_CHUNK_MIB,
                 poll_s: int = DEFAULT_POLL_S, lease_s: int = 300,
                 once: bool = False, max_jobs: Optional[int] = None,
                 allow_delete_source: bool = False, dry_run: bool = False,
                 skip_readiness_check: bool = False, resume_probe: Optional[bool] = None,
                 log: Optional[LogBuffer] = None, state_dir: Optional[str] = None,
                 timeout: float = 30.0, retries: int = 5) -> None:
        self.node_id = node_id
        self.chunk = max(1, int(chunk_mib)) * 1024 * 1024
        self.poll_s = max(1, int(poll_s))
        self.lease_s = int(lease_s)
        self.once = once
        self.max_jobs = max_jobs
        self.allow_delete_source = allow_delete_source
        self.dry_run = dry_run
        self.skip_readiness_check = skip_readiness_check
        # 断点探针（空体 PUT）只有在服务端声明支持时才用：
        # 某些实现把空体 PUT 当成"写 0 字节"，会**截断**已上传的 .part（会毁掉续传进度）。
        self._caps: Optional[Dict[str, Any]] = None
        self.resume_probe = bool(resume_probe) if resume_probe is not None else None
        self.log = log or LogBuffer("agent")
        self.state_dir = state_dir or os.path.join(os.path.expanduser("~"), ".trainlive-archive")
        self.rate = RateLimiter(bwlimit_kbps)
        self.bwlimit_kbps = bwlimit_kbps
        self.client = HttpClient(server, token=token, ca_file=ca_file,
                                 insecure=insecure, timeout=timeout, retries=retries,
                                 logger=self.log)
        self._stop = False

    # ------------------------------------------------------------------ #
    # HTTP 封装
    # ------------------------------------------------------------------ #
    def _capabilities(self) -> Dict[str, Any]:
        """拉一次 /api/v1/capabilities（失败视为空能力集，不影响归档主流程）。"""
        if self._caps is None:
            try:
                self._caps = self.client.request("GET", "/api/v1/capabilities").json() or {}
            except ApiError:
                self._caps = {}
        return self._caps

    def _features(self) -> List[str]:
        feats = self._capabilities().get("features") or []
        return [str(x) for x in feats]

    def _resolve_resume_probe(self) -> bool:
        """决定是否使用「空体 PUT 探针」。

        默认 ``auto``：仅当服务端 features 含 ``archive.file-state-probe`` 时启用。
        理由：把空体 PUT 当写操作的实现会被探针**截断** .part，反而毁掉续传。
        """
        if self.resume_probe is not None:
            return self.resume_probe
        feats = self._features()
        self.resume_probe = ("archive.file-state-probe" in feats) or ("archive.lease" in feats)
        return self.resume_probe

    def _lease(self) -> Optional[Dict[str, Any]]:
        """v1.3：``POST /api/v1/archive/lease``（Bearer、豁免 basic auth）。

        响应 ``{"job": {…全量…, "resume": {"files": [{relpath,bytes_done,done}]}, "lease_token": …}}``；
        无作业时 ``{"job": null}``。节点 agent **不调用 M2/M3**（那两个端点只有 basic auth 保护）。
        """
        q = urllib.parse.urlencode({"node_id": self.node_id, "lease_s": self.lease_s})
        resp = self.client.request("POST", "/api/v1/archive/lease?" + q, json_body={})
        obj = resp.json() or {}
        if not isinstance(obj, dict):
            return None
        job = obj.get("job")
        if job is None and obj.get("job_id"):
            job = obj                      # 兼容直接返回作业体的实现
        if job is None:
            return None
        # resume 与 lease_token 在**顶层**（server-core 实测形状）；并入 job 供后续使用
        if obj.get("resume") is not None and job.get("resume") is None:
            job["resume"] = obj["resume"]
        if obj.get("lease_token"):
            job["lease_token"] = obj["lease_token"]
        return job

    @staticmethod
    def _normalize_resume(job: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
        """把 lease 响应里的 ``resume.files`` 归一化成 ``{relpath: {received, done, blob_sha256}}``。

        兼容两种形态：v1.3 的列表 ``[{relpath,bytes_done,done}]`` 与字典 ``{relpath: {…}}``。
        """
        resume = job.get("resume") or {}
        raw = resume.get("files") if isinstance(resume, dict) else resume
        out: Dict[str, Dict[str, Any]] = {}
        if isinstance(raw, list):
            for item in raw:
                if not isinstance(item, dict) or not item.get("relpath"):
                    continue
                out[item["relpath"]] = {
                    "received": int(item.get("bytes_done") or item.get("received") or 0),
                    "done": bool(item.get("done")),
                    "size": item.get("expected_bytes"),
                    "blob_sha256": item.get("blob_sha256"),
                    "link_to": item.get("link_to"),
                }
        elif isinstance(raw, dict):
            for rel, item in raw.items():
                item = item or {}
                out[rel] = {
                    "received": int(item.get("bytes_done") or item.get("received") or 0),
                    "done": bool(item.get("done")),
                    "blob_sha256": item.get("blob_sha256"),
                    "link_to": item.get("link_to"),
                }
        return out

    def _progress(self, job_id: str, payload: Dict[str, Any],
                  lease_token: Optional[str] = None) -> Dict[str, Any]:
        path = "/api/v1/archive/jobs/%s/progress" % job_id
        if lease_token:
            path += "?" + urllib.parse.urlencode({"lease_token": lease_token})
        resp = self.client.request("POST", path, json_body=payload)
        return resp.json() or {}

    def _complete(self, job_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        resp = self.client.request("POST", "/api/v1/archive/jobs/%s/complete" % job_id,
                                   json_body=payload)
        return resp.json() or {}

    def _probe(self, job_id: str, relpath: str) -> Dict[str, Any]:
        """``probe=1`` 只读探针（v1.3）：返回服务端已收字节与是否已定稿，**不截断 .part**。"""
        q = urllib.parse.urlencode({"relpath": relpath, "offset": 0, "probe": 1})
        try:
            resp = self.client.stream_put("/api/v1/archive/jobs/%s/files?%s" % (job_id, q),
                                          iter(()), total_size=0)
            return resp.json() or {}
        except ApiError as exc:
            if exc.status in (400, 404, 405, 501):
                return {}
            raise

    def _put_chunk(self, job_id: str, relpath: str, offset: int, data_iter: Iterator[bytes],
                   length: int, *, total_size: int, link_to: Optional[str] = None,
                   transfer_encoding_range: bool = True) -> Dict[str, Any]:
        q = {"relpath": relpath, "offset": offset}
        if link_to:
            q["link_to"] = link_to
        headers = {}
        if link_to:
            headers["Content-Length"] = "0"
        elif transfer_encoding_range:
            headers["Content-Range"] = "bytes %d-%d/%d" % (
                offset, offset + max(0, length - 1), total_size)
        resp = self.client.stream_put(
            "/api/v1/archive/jobs/%s/files?%s" % (job_id, urllib.parse.urlencode(q)),
            data_iter, total_size=length, extra_headers=headers)
        return resp.json() or {}

    def _link(self, job_id: str, relpath: str, primary: str) -> Dict[str, Any]:
        return self._put_chunk(job_id, relpath, 0, iter(()), 0, total_size=0, link_to=primary)

    # ------------------------------------------------------------------ #
    # 单作业执行
    # ------------------------------------------------------------------ #
    def run_job(self, job: Dict[str, Any]) -> Dict[str, Any]:
        job_id = job["job_id"]
        source = job["source_path"]
        target_path = job.get("target_path") or "?"
        self.log("== 领取作业 %s：%s → %s", job_id, source, target_path)

        if not os.path.isdir(source):
            self._progress(job_id, {"log_tail": ["源目录不存在：%s" % source]})
            return self._complete(job_id, {"ok": False, "error": "source_missing:%s" % source})

        # ---- F13 可搬性判据：写了一半的 checkpoint 绝不能搬走（会丢数据）----
        if not self.skip_readiness_check:
            ready = self._check_readiness(job_id, source)
            if ready is not None and not ready["ready"]:
                self.log("拒绝归档：%s", "; ".join(ready["reasons"]), level="error")
                self._progress(job_id, {
                    "readiness": ready,
                    "log_tail": ["疑似未写完，拒绝归档：%s" % "; ".join(ready["reasons"])],
                })
                return self._complete(job_id, {
                    "ok": False,
                    "error": "checkpoint_not_ready: " + "; ".join(ready["reasons"]),
                })

        started = time.monotonic()
        manifest = self._scan(source)
        est = estimate_transfer(manifest, bwlimit_kbps=self.bwlimit_kbps)
        self.log("清单：%d 文件 / apparent=%s / unique=%s / 去重率=%.1f%% / 硬链接组=%d",
                 manifest["file_count"], human_bytes(est["apparent_bytes"]),
                 human_bytes(est["unique_bytes"]), est["dedup_ratio"] * 100,
                 est["hardlink_groups"])
        if self.dry_run:
            self.log("--dry-run：只估算不上传")
            self._progress(job_id, {"source_manifest": manifest, "dedup_ratio": est["dedup_ratio"],
                                    "bytes_total": est["unique_bytes"], "files_total": est["file_count"],
                                    "log_tail": ["dry-run：预计需传输 %s（去重 %.1f%%）"
                                                 % (human_bytes(est["bytes_to_send"]),
                                                    est["dedup_ratio"] * 100)]})
            return {"dry_run": True, "estimate": est}

        # 首次 progress 上报清单（服务端据此做容量/复核；追加字段，不改冻结语义）
        self._progress(job_id, {
            "source_manifest": manifest,
            "bytes_total": est["unique_bytes"],
            "files_total": est["file_count"],
            "unique_bytes": est["unique_bytes"],
            "dedup_ratio": est["dedup_ratio"],
            "log_tail": ["dry-run 估算：apparent=%s unique=%s 去重率=%.1f%% 预计耗时=%s"
                         % (human_bytes(est["apparent_bytes"]), human_bytes(est["unique_bytes"]),
                            est["dedup_ratio"] * 100,
                            human_duration(est["eta_s_at_limit"]) if est["eta_s_at_limit"] else "不限速")],
        })

        resume = self._normalize_resume(job)
        groups: Dict[str, List[Dict[str, Any]]] = {}
        for f in manifest["files"]:
            groups.setdefault(f["group"], []).append(f)

        sent_bytes = 0
        done_files = 0
        linked_files = 0
        last_progress = time.monotonic()
        cancelled = False
        order = sorted(groups.items(), key=lambda kv: -max(int(f["size"]) for f in kv[1]))

        for _group, members in order:
            members = sorted(members, key=lambda f: f["relpath"])
            primary_rel = members[0]["relpath"]
            primary_done = False
            primary_blob = None
            for idx, f in enumerate(members):
                rel = f["relpath"]
                known = resume.get(rel) or {}
                if known.get("done"):
                    done_files += 1
                    primary_done = primary_done or idx == 0
                    f["blob_sha256"] = known.get("blob_sha256")
                    f["uploaded"] = True
                    if idx == 0:
                        primary_blob = known.get("blob_sha256")
                    continue
                if idx > 0 and primary_done:
                    # 同 inode 组：零字节硬链接还原（仅当服务端认这个约定）
                    try:
                        res = self._link(job_id, rel, primary_rel)
                        if res.get("linked") or res.get("done"):
                            linked_files += 1
                            done_files += 1
                            self.log("硬链接 %s ← %s（0 字节）", rel, primary_rel)
                            f["blob_sha256"] = res.get("blob_sha256") or primary_blob
                            f["uploaded"] = True
                            continue
                        self.log("服务端不支持 link_to（响应无 linked/done），回落为独立上传：%s", rel,
                                 level="warn")
                    except ApiError as exc:
                        self.log("硬链接登记失败（回落为独立上传）：%s", exc, level="warn")
                state = self._upload_file(job_id, source, f, known)
                sent_bytes += state["sent"]
                done_files += state["files"]
                if state.get("blob_sha256"):
                    f["blob_sha256"] = state["blob_sha256"]
                    f["uploaded"] = True
                    if idx == 0:
                        primary_blob = state["blob_sha256"]
                if idx == 0 and state["files"]:
                    primary_done = True
                if state.get("cancel"):
                    cancelled = True
                    break
                now = time.monotonic()
                if now - last_progress >= 5 or state["files"]:
                    last_progress = now
                    elapsed = max(1e-6, now - started)
                    rate = sent_bytes / elapsed
                    remaining = max(0, est["unique_bytes"] - sent_bytes)
                    payload = {
                        "bytes_done": sent_bytes,
                        "files_done": done_files,
                        "rate_bps": int(rate),
                        "eta_s": int(remaining / rate) if rate > 0 else None,
                        "current_file": rel,
                        "log_tail": self.log.tail_lines(5),
                    }
                    resp = self._progress(job_id, payload)
                    if resp.get("cancel_requested"):
                        self.log("服务端请求取消作业 %s", job_id, level="warn")
                        cancelled = True
                        break
            if cancelled:
                break

        elapsed = max(1e-6, time.monotonic() - started)
        rate = sent_bytes / elapsed
        manifest_dst = manifest_sha256(manifest["files"])
        self._progress(job_id, {"bytes_done": sent_bytes, "files_done": done_files,
                                "rate_bps": int(rate), "log_tail": self.log.tail_lines(8)})

        result = self._complete(job_id, {
            "ok": not cancelled,
            "manifest_sha256_dst": manifest_dst,
            "delete_source_done": False,
            "error": "canceled_by_server" if cancelled else None,
            "source_manifest": manifest,
        })
        verify = result.get("verification") or result.get("verify") or {}
        if result.get("ok") is False or result.get("state") == "failed":
            self.log("M8 复核未通过：%s（state=%s）",
                     result.get("error") or verify.get("reason") or "unknown", result.get("state"),
                     level="error")
        else:
            self.log("M8 结果：state=%s 复核=%s", result.get("state"),
                     "通过" if (verify.get("ok") or result.get("ok")) else verify.get("reason"))

        if result.get("delete_source_authorized") and self.allow_delete_source \
                and not self.dry_run:
            self._delete_source(job, job_id)
        elif result.get("delete_source_authorized") and not self.allow_delete_source:
            self.log("服务端授权删除源目录，但 agent 未开 --allow-delete-source，跳过", level="warn")

        return {
            "job_id": job_id,
            "state": result.get("state"),
            "verification": result.get("verification"),
            "sent_bytes": sent_bytes,
            "apparent_bytes": est["apparent_bytes"],
            "unique_bytes": est["unique_bytes"],
            "dedup_ratio": est["dedup_ratio"],
            "dedup_saved_bytes": est["apparent_bytes"] - sent_bytes,
            "files": done_files,
            "hardlinked": linked_files,
            "elapsed_s": round(elapsed, 3),
            "rate_bps": int(rate),
        }

    # ------------------------------------------------------------------ #
    def _check_readiness(self, job_id: str, source: str) -> Optional[Dict[str, Any]]:
        """F13：``iter_N`` 类 checkpoint 必须"写完了"才允许上传。

        非 ``iter_N`` 目录（日志/配置/数据集）不做该判据，返回 ``None`` 表示不适用。
        """
        if parse_iteration(source) is None:
            self.log("目录名不含 iter_N，跳过 F13 可搬性判据：%s", source)
            return None
        res = check_readiness(source)
        c = res["checks"]
        self.log("F13 判据：tracker=%s 本次=%s .metadata=%s 分片=%s/预期=%s → %s",
                 c.get("tracker_value"), c.get("iteration"), c.get("metadata_exists"),
                 c.get("shard_count"), c.get("expected_shards"),
                 "就绪" if res["ready"] else "未就绪")
        for w in res.get("warnings") or []:
            self.log("F13 提示：%s", w, level="warn")
        return res

    # ------------------------------------------------------------------ #
    def _scan(self, source: str) -> Dict[str, Any]:
        t0 = time.monotonic()
        man = build_manifest(source)
        self.log("扫描完成 %d 文件，用时 %.2fs", man["file_count"], time.monotonic() - t0)
        return man

    def _upload_file(self, job_id: str, source: str, f: Dict[str, Any],
                     known: Dict[str, Any]) -> Dict[str, Any]:
        rel = f["relpath"]
        path = os.path.join(source, rel)
        size = int(f["size"])
        try:
            st = os.stat(path)
            if int(st.st_size) != size:
                size = int(st.st_size)
        except OSError as exc:
            self.log("文件消失，跳过：%s (%s)", rel, exc, level="warn")
            return {"sent": 0, "files": 0}

        if known.get("done"):
            self.log("服务端已完成，跳过：%s", rel)
            return {"sent": 0, "files": 1, "blob_sha256": known.get("blob_sha256")}

        # 断点：优先用作业载荷里的 resume 信息（服务端给了就不用探针）
        start_offset = int(known.get("received") or 0)
        if not known and self.resume_probe:
            probe = self._probe(job_id, rel)
            if probe:
                if probe.get("done"):
                    self.log("目标已定稿，跳过：%s", rel)
                    return {"sent": 0, "files": 1, "blob_sha256": probe.get("blob_sha256")}
                start_offset = int(probe.get("next_offset") or 0)

        sent = 0
        offset = start_offset
        attempt = 0
        full_tries = 0
        # 内容哈希：从 0 顺序上传时顺带计算（零额外 IO）；续传/重试/被服务端重置后必须整读
        digest = {"h": hashlib.sha256() if offset == 0 else None}
        while True:
            length = min(self.chunk, size - offset)
            try:
                def _gen(off: int = offset, ln: int = length) -> Iterator[bytes]:
                    nonlocal sent
                    produced = 0
                    with open(path, "rb") as fh:
                        fh.seek(off)
                        while produced < ln:
                            block = fh.read(min(CHUNK, ln - produced))
                            if not block:
                                break
                            produced += len(block)
                            sent += len(block)
                            if digest["h"] is not None:
                                digest["h"].update(block)
                            self.rate.consume(len(block))
                            yield block
                res = self._put_chunk(job_id, rel, offset, _gen(), length, total_size=size)
                nxt = res.get("next_offset")
                if res.get("done"):
                    offset = size
                elif nxt is not None and int(nxt) != offset + length:
                    # 服务端那边该文件的 .part 与我们的偏移不一致（它选择从头写），
                    # 若继续追加会得到一个"只有尾巴"的坏文件 → 整文件重传。
                    full_tries += 1
                    if full_tries > 3:
                        raise ApiError(0, "offset_desync",
                                       "服务端偏移反复不一致（%s）" % rel, path=rel)
                    self.log("服务端偏移不一致（期望 %d 实得 %s）→ 整文件重传 %s",
                             offset + length, nxt, rel, level="warn")
                    sent = max(0, sent - length)
                    offset = 0
                    digest["h"] = hashlib.sha256()
                    attempt = 0
                    continue
                else:
                    offset = int(nxt) if nxt is not None else offset + length
                attempt = 0
            except ApiError as exc:
                digest["h"] = None            # 断过就不能再信任流式哈希
                if exc.status == 409 and isinstance(exc.body, (bytes, bytearray)):
                    try:
                        detail = json.loads(exc.body.decode("utf-8"))
                        new_off = int(detail.get("detail", {}).get("expected_offset", offset))
                        self.log("offset 校准到 %d（%s）", new_off, rel, level="warn")
                        offset = new_off
                        continue
                    except Exception:
                        pass
                if exc.status in (400, 403, 404, 413, 422):
                    raise
                attempt += 1
                if attempt > 6:
                    raise ApiError(exc.status, "retry_exhausted",
                                   "上传 %s 重试 %d 次仍失败：%s" % (rel, attempt, exc.message), path=rel)
                delay = min(2 ** attempt, 30)
                self.log("上传 %s 失败（%s），%ds 后重试", rel, exc.message, delay, level="warn")
                time.sleep(delay)
            if offset >= size:
                break

        self._finalize_file(job_id, rel, size)
        if digest["h"] is not None:
            blob = digest["h"].hexdigest()
        else:
            self.log("续传文件 %s：整读一遍计算 sha256（用于服务端独立复核）", rel)
            blob = sha256_file(path)
        self.log("已上传 %s（%s, sha256=%s…）", rel, human_bytes(size), blob[:12])
        return {"sent": sent, "files": 1, "blob_sha256": blob}

    def _finalize_file(self, job_id: str, relpath: str, size: int) -> None:
        """显式定稿（部分实现——如 server-core 的 M6——不会自动 rename）。

        调用成功 → 已定稿；404/405/501 → 该服务端自行定稿（如本仓库的 mock 执行器），忽略。
        """
        try:
            self.client.request("POST", "/api/v1/archive/jobs/%s/files/finalize" % job_id,
                                json_body={"relpath": relpath, "size_bytes": size})
        except ApiError as exc:
            if exc.status in (404, 405, 501):
                return
            if exc.status == 400:
                raise
            self.log("定稿接口异常（%s），继续由服务端自行复核：%s", exc.status, exc.message,
                     level="warn")

    def _delete_source(self, job: Dict[str, Any], job_id: str) -> None:
        """把源目录 rename 为 ``<src>.deleted.<ts>``（保留 24h，真删走 --purge-deleted）。"""
        src = job["source_path"].rstrip("/")
        dst = "%s%s%d" % (src, DELETE_SUFFIX, now_ms())
        try:
            os.rename(src, dst)
            self.log("源目录已改名（保留 24h）：%s → %s", src, dst, level="warn")
            self._progress(job_id, {"delete_source_done": True,
                                    "log_tail": ["源目录已改名：%s" % os.path.basename(dst)]})
            self._complete(job_id, {"ok": True, "delete_source_done": True,
                                    "manifest_sha256_dst": None})
        except OSError as exc:
            self.log("源目录改名失败：%s", exc, level="warn")

    # ------------------------------------------------------------------ #
    def loop(self) -> int:
        jobs_done = 0
        probe_mode = self._resolve_resume_probe()
        self.log("agent 启动：node=%s server=%s bwlimit=%s chunk=%dMiB 断点探针=%s%s",
                 self.node_id, "%s://%s:%d" % (self.client.scheme, self.client.host, self.client.port),
                 self.bwlimit_kbps or "不限", self.chunk // 1024 // 1024,
                 "开" if probe_mode else "关（服务端未声明 archive.file-state-probe）",
                 " once" if self.once else "")
        while not self._stop:
            try:
                job = self._lease()
            except ApiError as exc:
                self.log("领取作业失败：%s", exc, level="warn")
                if self.once:
                    return 1
                time.sleep(self.poll_s)
                continue
            if not job:
                if self.once:
                    self.log("无待办作业")
                    return 3
                time.sleep(self.poll_s)
                continue
            try:
                self.run_job(job)
                jobs_done += 1
            except Exception as exc:                      # 绝不因归档失败退出循环
                self.log("作业执行异常（已忽略，不影响训练）：%r", exc, level="error")
                try:
                    self._complete(job["job_id"], {"ok": False, "error": repr(exc)[:500]})
                except Exception:
                    pass
            if self.once or (self.max_jobs and jobs_done >= self.max_jobs):
                return 0
        return 0


# --------------------------------------------------------------------------- #
# 离线工具
# --------------------------------------------------------------------------- #
def estimate_path(path: str, *, bwlimit_kbps: Optional[int] = None) -> Dict[str, Any]:
    man = build_manifest(path)
    est = estimate_transfer(man, bwlimit_kbps=bwlimit_kbps)
    est["manifest_sha256"] = man["manifest_sha256"]
    est["hardlink_groups_detail"] = man["hardlink_groups"]
    return est


def purge_deleted(root: str, *, older_than_s: int = PURGE_AFTER_S, apply: bool = False,
                  log: Optional[LogBuffer] = None) -> List[Dict[str, Any]]:
    """真删 ``<name>.deleted.<ts>`` 目录（仅超过 24h 的）。``apply=False`` 为预览。"""
    log = log or LogBuffer("purge")
    out: List[Dict[str, Any]] = []
    cutoff = now_ms() - older_than_s * 1000
    for name in sorted(os.listdir(root)):
        full = os.path.join(root, name)
        if DELETE_SUFFIX not in name or not os.path.isdir(full):
            continue
        try:
            ts = int(name.rsplit(DELETE_SUFFIX, 1)[1])
        except (IndexError, ValueError):
            continue
        if ts > cutoff:
            out.append({"path": full, "age_s": (now_ms() - ts) // 1000, "action": "keep"})
            continue
        size = 0
        try:
            from .common import dir_size_bytes
            size = dir_size_bytes(full)
        except OSError:
            pass
        if apply:
            shutil.rmtree(full, ignore_errors=True)
            log("已删除 %s（%s）", full, human_bytes(size), level="warn")
            out.append({"path": full, "bytes": size, "action": "deleted"})
        else:
            out.append({"path": full, "bytes": size, "action": "would-delete"})
    return out


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _read_token(token_file: Optional[str], token: Optional[str]) -> Optional[str]:
    if token:
        return token
    if token_file:
        with open(token_file, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    env = os.environ.get("TRAINLIVE_NODE_TOKEN")
    return env.strip() if env else None


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python3 -m archiver.agent",
                                description="trainlive 节点侧归档 agent（纯标准库）")
    p.add_argument("--server", default=os.environ.get("TRAINLIVE_SERVER", "https://172.16.12.75:15001"))
    p.add_argument("--node", default=os.environ.get("NODE_ID"), help="节点 id（F1：必须显式指定）")
    p.add_argument("--token-file", default=os.environ.get("TRAINLIVE_TOKEN_FILE", "/root/.trainlive_token"))
    p.add_argument("--token", help="直接给 token（默认读 token-file / TRAINLIVE_NODE_TOKEN）")
    p.add_argument("--ca-file", default=default_ca_file(),
                   help="内部 CA；缺省按 TRAINLIVE_CA_FILE > REQUESTS_CA_BUNDLE > SSL_CERT_FILE")
    p.add_argument("--insecure", action="store_true", help="跳过证书校验（仅排障用）")
    p.add_argument("--bwlimit-kbps", type=int, default=None, help="限速（千比特/秒）；默认不限")
    p.add_argument("--chunk-mib", type=int, default=DEFAULT_CHUNK_MIB, help="分块大小 MiB（默认 64）")
    p.add_argument("--poll-interval", type=int, default=DEFAULT_POLL_S, help="无作业时的轮询间隔秒")
    p.add_argument("--lease-s", type=int, default=300, help="租约秒数")
    p.add_argument("--once", action="store_true", help="跑一个作业就退出（无作业返回 3）")
    p.add_argument("--max-jobs", type=int, default=None, help="最多处理 N 个作业后退出")
    p.add_argument("--dry-run", action="store_true", help="只估算并上报，不上传")
    p.add_argument("--allow-delete-source", action="store_true",
                   help="允许在服务端授权后把源目录改名为 *.deleted.<ts>（默认不允许）")
    p.add_argument("--skip-readiness-check", action="store_true",
                   help="跳过 F13 可搬性判据（仅排障用；正常不要开，会把写了一半的 ckpt 搬走）")
    p.add_argument("--resume-probe", choices=["auto", "on", "off"], default="auto",
                   help="断点探针（空体 PUT）：auto=仅当服务端声明 archive.file-state-probe 时启用")
    p.add_argument("--state-dir", default=None, help="本地状态/日志目录（默认 ~/.trainlive-archive）")
    p.add_argument("--retries", type=int, default=5)
    p.add_argument("--timeout", type=float, default=30.0)
    p.add_argument("--estimate", metavar="PATH", help="离线 dry-run：只估算目录，不联网")
    p.add_argument("--purge-deleted", metavar="ROOT",
                   help="清理 24h 前被改名的已删除源目录（默认预览，加 --apply 才真删）")
    p.add_argument("--apply", action="store_true", help="与 --purge-deleted 搭配：真正删除")
    p.add_argument("--version", action="version", version="trainlive archiver %s" % VERSION)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    log = LogBuffer("agent")

    if args.estimate:
        est = estimate_path(args.estimate, bwlimit_kbps=args.bwlimit_kbps)
        print(json.dumps(est, ensure_ascii=False, indent=2))
        return 0

    if args.purge_deleted:
        for row in purge_deleted(args.purge_deleted, apply=args.apply, log=log):
            print(json.dumps(row, ensure_ascii=False))
        return 0

    if not args.node:
        log("必须显式指定 --node（F1：禁止用 machine-id 自动探测）", level="error")
        return 2
    token = _read_token(args.token_file, args.token)
    if not token:
        log("缺少 token：--token-file 不存在或为空", level="error")
        return 2

    agent = Agent(server=args.server, node_id=args.node, token=token,
                  ca_file=args.ca_file, insecure=args.insecure,
                  bwlimit_kbps=args.bwlimit_kbps,
                  chunk_mib=args.chunk_mib, poll_s=args.poll_interval, lease_s=args.lease_s,
                  once=args.once, max_jobs=args.max_jobs,
                  allow_delete_source=args.allow_delete_source, dry_run=args.dry_run,
                  skip_readiness_check=args.skip_readiness_check,
                  resume_probe=(None if args.resume_probe == "auto" else args.resume_probe == "on"),
                  log=log, state_dir=args.state_dir, timeout=args.timeout, retries=args.retries)
    try:
        os.makedirs(agent.state_dir, exist_ok=True)
        atomic_write_json(os.path.join(agent.state_dir, "agent.json"),
                          {"node_id": args.node, "server": args.server, "pid": os.getpid(),
                           "started_at_ms": now_ms(), "version": VERSION})
    except OSError:
        pass
    try:
        return agent.loop()
    except KeyboardInterrupt:
        log("收到中断，退出")
        return 130


if __name__ == "__main__":
    sys.exit(main())
