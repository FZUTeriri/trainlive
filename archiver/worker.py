"""服务端归档执行器：作业状态机 + 分块落盘 + 独立复核 + 删除二次确认。

状态机（docs/02 §7.3）
----------------------
::

    queued ──lease──► leased ──agent start──► running ──copy ok──► verifying ──ok──► archived
       │                 │                       │                     │
       │                 └─lease 过期(默认 300s)──┘                     └─不一致──► failed
       └─cancel──────────────────────────────────► canceled                （可 retry，幂等续传）

关键实现约定
------------
1. **落盘原子化**：分块先写 ``<target>/.trainlive-tmp/<relpath>.part``，收到最后一个字节、
   算完内容哈希后才 ``os.replace`` 定稿（不会出现"半个 checkpoint 被当成完整存档"）。
2. **硬链接还原（F5）**：同一 inode 组只传一次；后续成员走
   ``?link_to=<首个 relpath>`` 的空体 PUT，服务端在目标侧 ``os.link`` 还原硬链接，**零字节**。
3. **独立复核（不信客户端）**：M8 之后服务端自己扫描目标目录，核对文件数 / 总字节 /
   抽样 sha256 / 硬链接组，全部一致才置 ``archived``。
4. **delete_source 二次确认**：默认 false；为 true 时必须 ``confirm_run_name`` 与 run 名完全相等，
   且**只有复核通过后**服务端才返回 ``delete_source_authorized``；真正的删除由**节点侧 agent**
   执行（源目录在 CP0，服务端碰不到），且只做 ``rename`` 为 ``<src>.deleted.<ts>`` 保留 24h。
5. **数据落盘位置（F10）**：``target_root`` 必须在白名单内；服务端临时文件与 PostgreSQL
   都在**根盘**，只有归档 blob 落 ``/share``。
"""

from __future__ import annotations

import io
import os
import re
import shutil
import threading
import time
import uuid
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from . import capacity as cap
from .common import (CHUNK, atomic_write_json, build_manifest, dir_size_bytes, human_bytes,
                     iso_utc, join_under, now_ms, parse_content_range, read_json, safe_relpath,
                     scan_tree, sha256_file)

# 状态常量
S_QUEUED = "queued"
S_LEASED = "leased"
S_RUNNING = "running"
S_VERIFYING = "verifying"
S_ARCHIVED = "archived"
S_FAILED = "failed"
S_CANCELED = "canceled"

TERMINAL = frozenset((S_ARCHIVED, S_FAILED, S_CANCELED))
ACTIVE = frozenset((S_QUEUED, S_LEASED, S_RUNNING, S_VERIFYING))

TMP_DIRNAME = ".trainlive-tmp"
MAX_ATTEMPTS = 5          # docs/02 §7.3：>5 次自动 failed
LEASE_S_DEFAULT = 300
ALLOWED_STATE_TRANSITIONS = {
    S_QUEUED: {S_LEASED, S_CANCELED, S_FAILED},
    S_LEASED: {S_RUNNING, S_QUEUED, S_CANCELED, S_FAILED},   # 租约过期回到 queued
    S_RUNNING: {S_VERIFYING, S_FAILED, S_CANCELED, S_QUEUED},
    S_VERIFYING: {S_ARCHIVED, S_FAILED, S_CANCELED},
    S_ARCHIVED: set(),
    S_FAILED: {S_QUEUED},          # retry
    S_CANCELED: {S_QUEUED},        # retry
}

_SAFE_COMPONENT = re.compile(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+")


def sanitize_component(name: str, *, fallback: str = "unnamed") -> str:
    """把 run/asset 名变成安全的单层目录名（防 ``..``/``/``/空）。"""
    out = _SAFE_COMPONENT.sub("-", (name or "").strip()).strip("-.")
    return out[:120] or fallback


class ArchiveError(Exception):
    code = "internal_error"
    http_status = 500

    def __init__(self, message: str, *, code: Optional[str] = None,
                 http_status: Optional[int] = None, detail: Any = None) -> None:
        self.code = code or self.code
        self.http_status = http_status or self.http_status
        self.detail = detail
        super().__init__(message)


class NotFound(ArchiveError):
    code, http_status = "not_found", 404


class Conflict(ArchiveError):
    code, http_status = "conflict", 409


class Forbidden(ArchiveError):
    code, http_status = "forbidden", 403


class BadRequest(ArchiveError):
    code, http_status = "invalid_request", 400


# --------------------------------------------------------------------------- #
# 存储抽象
# --------------------------------------------------------------------------- #
class JobStore:
    """归档作业的持久化接口（**server-core 用 PostgreSQL 实现**；测试用内存实现）。

    必须保证 ``claim`` 的**原子性**（并发下同一作业只能被一个节点领走）。
    实现须支持「同一节点重领自己的在途作业」（agent 被 kill / 节点重启后续传，不用干等租约过期）。
    参考 SQL::

        UPDATE archive_jobs SET state='leased', lease_owner=%(node)s, lease_token=%(tok)s,
               lease_expires_ms=%(exp)s, attempts=attempts+1
         WHERE job_id = (
             SELECT job_id FROM archive_jobs
              WHERE (state='queued' AND (node_id IS NULL OR node_id=%(node)s))
                 OR (state IN ('leased','running') AND lease_owner=%(node)s)
              ORDER BY (state <> 'queued'), created_at_ms
              FOR UPDATE SKIP LOCKED LIMIT 1)
        RETURNING *;
    """

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        raise NotImplementedError

    def put_job(self, job: Dict[str, Any]) -> Dict[str, Any]:
        raise NotImplementedError

    def list_jobs(self, *, state: Optional[str] = None, asset_id: Optional[str] = None,
                  node_id: Optional[str] = None, limit: int = 50,
                  cursor: Optional[str] = None) -> Dict[str, Any]:
        raise NotImplementedError

    def claim_job(self, node_id: str, lease_s: int) -> Optional[Dict[str, Any]]:
        raise NotImplementedError

    def active_job_for_asset(self, asset_id: str) -> Optional[Dict[str, Any]]:
        raise NotImplementedError


class MemoryJobStore(JobStore):
    """内存实现（测试 / mock server）。可选 ``path`` 落盘，便于跨进程复用。"""

    def __init__(self, path: Optional[str] = None) -> None:
        self._jobs: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.RLock()
        self._path = path
        if path and os.path.exists(path):
            data = read_json(path, {}) or {}
            self._jobs = data.get("jobs", {})

    # -- 持久化 --
    def flush(self) -> None:
        if not self._path:
            return
        with self._lock:
            atomic_write_json(self._path, {"jobs": self._jobs})

    # -- 接口 --
    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            job = self._jobs.get(job_id)
            return dict(job) if job else None

    def put_job(self, job: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            self._jobs[job["job_id"]] = dict(job)
            self.flush()
            return dict(job)

    def list_jobs(self, *, state: Optional[str] = None, asset_id: Optional[str] = None,
                  node_id: Optional[str] = None, limit: int = 50,
                  cursor: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            jobs = [dict(j) for j in self._jobs.values()]
        jobs.sort(key=lambda j: j.get("created_at_ms", 0), reverse=True)
        if state:
            jobs = [j for j in jobs if j["state"] == state]
        if asset_id:
            jobs = [j for j in jobs if j.get("asset_id") == asset_id]
        if node_id:
            jobs = [j for j in jobs if j.get("node_id") in (None, node_id)]
        total = len(jobs)
        limit = max(1, min(int(limit or 50), 500))
        return {"jobs": jobs[:limit], "next_cursor": None, "total_estimate": total}

    def claim_job(self, node_id: str, lease_s: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            now = now_ms()
            # ① 优先「同一节点重领自己的作业」：agent 被 kill / 节点重启后应立即续传，
            #    而不是干等租约过期（docs/03 §7.3 至少一次语义 + 文件级断点）。
            own = [j for j in self._jobs.values()
                   if j["state"] in (S_LEASED, S_RUNNING) and j.get("lease_owner") == node_id]
            own.sort(key=lambda j: j.get("created_at_ms", 0))
            if own:
                job = own[0]
                job["lease_token"] = uuid.uuid4().hex
                job["lease_expires_ms"] = now + int(lease_s) * 1000
                self.flush()
                return dict(job)

            candidates = [
                j for j in self._jobs.values()
                if j["state"] == S_QUEUED and j.get("node_id") in (None, node_id)
            ]
            candidates.sort(key=lambda j: j.get("created_at_ms", 0))
            if not candidates:
                return None
            job = candidates[0]
            if int(job.get("attempts") or 0) >= MAX_ATTEMPTS:
                job["state"] = S_FAILED
                job["error"] = "attempts_exceeded"
                job["finished_at_ms"] = now
                self.flush()
                return None
            job["state"] = S_LEASED
            job["lease_owner"] = node_id
            job["lease_token"] = uuid.uuid4().hex
            job["lease_expires_ms"] = now + int(lease_s) * 1000
            job["attempts"] = int(job.get("attempts") or 0) + 1
            job["started_at_ms"] = job.get("started_at_ms") or now
            self.flush()
            return dict(job)

    def active_job_for_asset(self, asset_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            for j in self._jobs.values():
                if j.get("asset_id") == asset_id and j["state"] in ACTIVE:
                    return dict(j)
        return None


# --------------------------------------------------------------------------- #
# 执行器
# --------------------------------------------------------------------------- #
class ArchiveExecutor:
    """归档作业执行器。HTTP 层（server-core 的 M1–M8 路由）直接调用这些方法。"""

    def __init__(self, store: JobStore, *, allowed_roots: Iterable[str],
                 quota_bytes: Optional[int] = None, guard_ratio: Optional[float] = None,
                 logger: Optional[Callable[..., None]] = None,
                 on_archived: Optional[Callable[[Dict[str, Any]], None]] = None,
                 clock: Callable[[], int] = now_ms) -> None:
        self.store = store
        self.allowed_roots = [os.path.realpath(p) for p in allowed_roots]
        self.quota_bytes = quota_bytes
        self.guard_ratio = guard_ratio
        self.log = logger or (lambda *a, **k: None)
        self.on_archived = on_archived
        self.clock = clock
        if not self.allowed_roots:
            raise ValueError("allowed_roots must not be empty")

    # ------------------------------------------------------------------ #
    # 路径与白名单（M1 前置校验 ②）
    # ------------------------------------------------------------------ #
    def resolve_target_root(self, target_root: Optional[str]) -> str:
        if not target_root:
            return self.allowed_roots[0]
        real = os.path.realpath(target_root)
        for root in self.allowed_roots:
            if real == root or real.startswith(root + os.sep):
                return real
        raise Forbidden("target_root 不在白名单内：%s" % target_root,
                        code="path_not_allowed", http_status=403,
                        detail={"allowed_roots": self.allowed_roots})

    def plan_target_path(self, target_root: str, *, project: Optional[str], run_name: Optional[str],
                         asset_name: str) -> str:
        """``<target_root>/<project>/<run_name>/<asset_name>``；已存在则加 ``_2/_3`` 后缀。"""
        base = os.path.join(
            self.resolve_target_root(target_root),
            sanitize_component(project or "runs", fallback="runs"),
            sanitize_component(run_name or "run", fallback="run"),
            sanitize_component(asset_name, fallback="asset"),
        )
        if not os.path.exists(base):
            return base
        for n in range(2, 100):
            cand = "%s_%d" % (base, n)
            if not os.path.exists(cand):
                return cand
        raise Conflict("目标路径冲突过多：%s" % base)

    # ------------------------------------------------------------------ #
    # M1 创建作业（含容量预检 + 幂等）
    # ------------------------------------------------------------------ #
    def create_job(self, *, asset_id: str, source_path: str, run_name: Optional[str] = None,
                   project: Optional[str] = None, asset_name: Optional[str] = None,
                   target_root: Optional[str] = None, method: str = "auto",
                   verify: str = "manifest", delete_source: bool = False,
                   confirm_run_name: Optional[str] = None,
                   bwlimit_kbps: Optional[int] = None, actor: str = "ui",
                   node_id: Optional[str] = None, needed_bytes: Optional[int] = None,
                   run_id: Optional[str] = None, file_count: Optional[int] = None,
                   now: Optional[int] = None) -> Dict[str, Any]:
        ts = now if now is not None else self.clock()
        # delete_source 二次确认（F6）：UI 必须回填与 run 名完全一致的 confirm_run_name
        delete_confirmed = False
        if delete_source:
            want = (run_name or asset_name or "").strip()
            got = (confirm_run_name or "").strip()
            if not want or got != want:
                raise BadRequest(
                    "delete_source=true 需要二次确认：confirm_run_name 必须等于 run 名 %r" % want,
                    code="delete_source_not_confirmed",
                    detail={"expected_run_name": want, "received": got})
            delete_confirmed = True

        existing = self.store.active_job_for_asset(asset_id)
        if existing:
            return {"job": existing, "created": False, "precheck": existing.get("precheck")}

        root = self.resolve_target_root(target_root)
        needed = int(needed_bytes or 0)
        pre = cap.precheck(root, needed, quota=self.quota_bytes, ratio=self.guard_ratio)

        name = asset_name or os.path.basename(os.path.normpath(source_path)) or "asset"
        target_path = self.plan_target_path(root, project=project, run_name=run_name, asset_name=name)
        job = {
            "job_id": "aj-" + uuid.uuid4().hex[:20],
            "asset_id": asset_id,
            "run_id": run_id,
            "node_id": node_id,
            "method": method,
            "source_path": os.path.abspath(source_path),
            "target_root": root,
            "target_path": target_path,
            "state": S_QUEUED,
            "delete_source": bool(delete_source),
            "delete_source_confirmed": delete_confirmed,
            "verify_mode": verify,
            "bwlimit_kbps": bwlimit_kbps,
            "bytes_total": needed or None,
            "bytes_done": 0,
            "unique_bytes": None,
            "files_total": int(file_count) if file_count else None,
            "files_done": 0,
            "rate_bps": None,
            "eta_s": None,
            "dedup_ratio": None,
            "lease_owner": None,
            "lease_token": None,
            "lease_expires_ms": None,
            "attempts": 0,
            "precheck": pre,
            "source_manifest": None,
            "readiness": None,
            "error": None,
            "log_tail": [],
            "cancel_requested": False,
            "created_at_ms": ts,
            "started_at_ms": None,
            "finished_at_ms": None,
            "actor": actor,
            "name": name,
            "project": project,
            "run_name": run_name,
            "received": {},        # relpath -> {size,received,blob_sha256,done,linked_to}
        }
        self.store.put_job(job)
        self.log("job created %s asset=%s target=%s needed=%s",
                 job["job_id"], asset_id, target_path, human_bytes(needed))
        return {"job": job, "created": True, "precheck": pre}

    # ------------------------------------------------------------------ #
    # M2 领取（原子）/ M3 查询
    # ------------------------------------------------------------------ #
    def lease_job(self, *, node_id: str, lease_s: int = LEASE_S_DEFAULT,
                  job_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        job = None
        if job_id:
            cand = self.store.get_job(job_id)
            if cand and cand["state"] == S_QUEUED and cand.get("node_id") in (None, node_id):
                job = self._claim_specific(cand, node_id, lease_s)
        if job is None:
            job = self.store.claim_job(node_id, lease_s)
        return job

    def _claim_specific(self, job: Dict[str, Any], node_id: str, lease_s: int) -> Optional[Dict[str, Any]]:
        now = self.clock()
        job["state"] = S_LEASED
        job["lease_owner"] = node_id
        job["lease_token"] = uuid.uuid4().hex
        job["lease_expires_ms"] = now + int(lease_s) * 1000
        job["attempts"] = int(job.get("attempts") or 0) + 1
        job["started_at_ms"] = job.get("started_at_ms") or now
        return self.store.put_job(job)

    def get_job(self, job_id: str) -> Dict[str, Any]:
        job = self.store.get_job(job_id)
        if not job:
            raise NotFound("job not found: %s" % job_id)
        return self._with_progress(job)

    def list_jobs(self, **kw: Any) -> Dict[str, Any]:
        res = self.store.list_jobs(**kw)
        res["jobs"] = [self._with_progress(j) for j in res["jobs"]]
        return res

    def _with_progress(self, job: Dict[str, Any]) -> Dict[str, Any]:
        out = dict(job)
        total = job.get("bytes_total")
        done = int(job.get("bytes_done") or 0)
        out["progress"] = {
            "bytes_done": done,
            "bytes_total": total,
            "files_done": int(job.get("files_done") or 0),
            "files_total": job.get("files_total"),
            "rate_bps": job.get("rate_bps"),
            "eta_s": job.get("eta_s"),
            "dedup_ratio": job.get("dedup_ratio"),
            "pct": round(done / total, 6) if total else None,
        }
        # v1.3：lease 响应带逐文件续传状态（agent 重启后无需逐个探针）
        pending = [
            {"relpath": rel, "bytes_done": int(v.get("received") or 0),
             "done": bool(v.get("done")), "blob_sha256": v.get("blob_sha256"),
             "link_to": v.get("linked_to")}
            for rel, v in (job.get("received") or {}).items()
        ]
        out["resume"] = {"files": pending}
        out.pop("received", None)
        return out

    # ------------------------------------------------------------------ #
    # M4 取消 / M5 重试
    # ------------------------------------------------------------------ #
    def cancel_job(self, job_id: str) -> Dict[str, Any]:
        job = self.store.get_job(job_id) or self._raise_not_found(job_id)
        if job["state"] in (S_ARCHIVED, S_VERIFYING):
            raise Conflict("作业已进入 %s，无法取消" % job["state"])
        job["cancel_requested"] = True
        if job["state"] in (S_QUEUED, S_LEASED):
            job["state"] = S_CANCELED
            job["finished_at_ms"] = self.clock()
        self.store.put_job(job)
        return {"job_id": job_id, "state": job["state"], "cancel_requested": True}

    def retry_job(self, job_id: str, *, force_verify: bool = False) -> Dict[str, Any]:
        job = self.store.get_job(job_id) or self._raise_not_found(job_id)
        if job["state"] in ACTIVE:
            raise Conflict("作业仍在进行中：%s" % job["state"])
        job["state"] = S_QUEUED
        job["cancel_requested"] = False
        job["error"] = None
        job["finished_at_ms"] = None
        job["lease_owner"] = None
        job["lease_token"] = None
        job["lease_expires_ms"] = None
        if force_verify:
            job["verify_mode"] = "sha256"
        self.store.put_job(job)
        self.log("job %s retried (attempts=%s, 已传文件将按 size 一致跳过)", job_id, job.get("attempts"))
        return {"job_id": job_id, "state": job["state"]}

    @staticmethod
    def _raise_not_found(job_id: str) -> Any:
        raise NotFound("job not found: %s" % job_id)

    # ------------------------------------------------------------------ #
    # M6 接收分块
    # ------------------------------------------------------------------ #
    def receive_chunk(self, job_id: str, relpath: str, offset: int, stream: Optional[Any], *,
                      content_length: int = 0, content_range: Optional[str] = None,
                      lease_token: Optional[str] = None, link_to: Optional[str] = None,
                      total_size: Optional[int] = None, probe: bool = False) -> Dict[str, Any]:
        """落一个分块（或探针 / 硬链接登记）。返回 ``{received, next_offset, done}``。

        v1.3 语义（docs/03 §5）：
        * ``probe=True``（空体 PUT + ``?probe=1``）**只读**，返回已收字节与是否定稿，**绝不截断**；
        * 偏移不匹配 ⇒ ``409 offset_mismatch`` + ``expected_offset``（禁止静默截断重写）；
        * ``link_to`` ⇒ 目标侧 ``os.link`` 还原硬链接，零字节。
        """
        job = self.store.get_job(job_id) or self._raise_not_found(job_id)
        self._check_lease(job, lease_token)
        if job["state"] == S_CANCELED or job.get("cancel_requested"):
            raise Conflict("作业已取消", code="canceled")
        if job["state"] in terminal_ok():
            raise Conflict("作业已结束：%s" % job["state"])

        target_root = job["target_path"]
        final_path = join_under(target_root, relpath)
        rel = os.path.relpath(final_path, target_root).replace(os.sep, "/")
        part_path = os.path.join(target_root, TMP_DIRNAME, rel + ".part")

        received = job.setdefault("received", {})

        # --- 只读探针（probe=1）：绝不写盘 ---
        if probe and not link_to:
            st = received.get(rel) or {}
            cur = int(st.get("received") or 0)
            if os.path.exists(part_path):
                cur = int(os.path.getsize(part_path))
            done = os.path.exists(final_path)
            if done:
                cur = int(os.path.getsize(final_path))
            return {"received": 0, "next_offset": cur, "done": bool(done),
                    "state": job["state"], "blob_sha256": st.get("blob_sha256")}

        if job["state"] == S_LEASED:
            self._transition(job, S_RUNNING)

        # --- 硬链接登记：同一 inode 只传一次，后续成员零字节还原 ---
        if link_to:
            src_final = join_under(target_root, link_to)
            return self._link_existing(job, rel, src_final, final_path, offset)

        offset = int(offset or 0)
        # 文件总大小：优先用显式参数，其次从 Content-Range 解析（契约里只有 Content-Range）
        if not total_size:
            rng = parse_content_range(content_range)
            if rng:
                total_size = rng.get("total")
                if rng.get("start") is not None and int(offset) != int(rng["start"]):
                    offset = int(rng["start"])
        os.makedirs(os.path.dirname(part_path), exist_ok=True)
        os.makedirs(os.path.dirname(final_path), exist_ok=True)

        cur_size = os.path.getsize(part_path) if os.path.exists(part_path) else 0
        if offset != cur_size:
            # v1.3：偏移不匹配必须显式报错（静默截断会造出"只有尾巴"的坏文件）
            raise Conflict("offset %d 与服务端已收 %d 不一致" % (offset, cur_size),
                           code="offset_mismatch", detail={"expected_offset": cur_size})
        mode = "r+b" if os.path.exists(part_path) else "w+b"
        written = 0
        with open(part_path, mode) as fh:
            fh.seek(offset)
            remaining = int(content_length or 0)
            while remaining > 0:
                block = stream.read(min(CHUNK, remaining))
                if not block:
                    break
                fh.write(block)
                written += len(block)
                remaining -= len(block)
            fh.flush()
            os.fsync(fh.fileno())
        new_size = os.path.getsize(part_path)

        st = received.setdefault(rel, {"size": None, "received": 0, "blob_sha256": None, "done": False})
        st["received"] = new_size
        if total_size:
            st["size"] = int(total_size)

        done = False
        if st.get("size") and new_size >= int(st["size"]):
            blob = self._finalize(job, rel, part_path, final_path, st)
            done = True
            st["blob_sha256"] = blob

        job["bytes_done"] = int(job.get("bytes_done") or 0) + written
        if done:
            job["files_done"] = int(job.get("files_done") or 0) + 1
        self.store.put_job(job)
        return {"received": written, "next_offset": new_size, "done": done,
                "blob_sha256": st.get("blob_sha256"), "state": job["state"]}

    def _finalize(self, job: Dict[str, Any], rel: str, part_path: str, final_path: str,
                  st: Dict[str, Any]) -> str:
        """算内容哈希 → 原子 rename 定稿 → 还原同组硬链接。返回 blob_sha256。"""
        blob = sha256_file(part_path)
        if os.path.exists(final_path):
            existing = os.path.getsize(final_path)
            if existing == os.path.getsize(part_path):
                os.unlink(part_path)
                self.log("job %s %s 目标已存在且 size 一致，跳过", job["job_id"], rel)
                return blob
            raise Conflict("目标已存在且 size 不同：%s" % rel, code="target_exists")
        os.makedirs(os.path.dirname(final_path), exist_ok=True)
        os.replace(part_path, final_path)
        st["blob_sha256"] = blob
        # 同 inode 组的其它成员：目标侧直接 os.link，零字节
        group = self._group_members(job, rel)
        linked: List[str] = []
        for other in group:
            if other == rel:
                continue
            other_state = (job.get("received") or {}).get(other)
            if other_state and other_state.get("done"):
                continue
            peer_final = join_under(job["target_path"], other)
            if not os.path.exists(peer_final):
                os.makedirs(os.path.dirname(peer_final), exist_ok=True)
                try:
                    os.link(final_path, peer_final)
                    rec = job["received"].setdefault(other, {})
                    rec.update({"done": True, "blob_sha256": blob, "linked_to": rel,
                                "received": st.get("size") or 0, "size": st.get("size")})
                    linked.append(other)
                except OSError:
                    pass
        if linked:
            job["files_done"] = int(job.get("files_done") or 0) + len(linked)
            self.log("job %s 硬链接还原 %d 个：%s", job["job_id"], len(linked), ", ".join(linked))
        return blob

    def _group_members(self, job: Dict[str, Any], rel: str) -> List[str]:
        man = job.get("source_manifest") or {}
        files = man.get("files") or []
        me = next((f for f in files if f.get("relpath") == rel), None)
        if not me or not me.get("group"):
            return []
        return [f["relpath"] for f in files if f.get("group") == me["group"]]

    def _link_existing(self, job: Dict[str, Any], rel: str, src_final: str, final_path: str,
                       offset: int) -> Dict[str, Any]:
        if not os.path.exists(src_final):
            raise Conflict("link_to 目标不存在：%s" % src_final, code="link_source_missing")
        os.makedirs(os.path.dirname(final_path), exist_ok=True)
        if os.path.exists(final_path):
            os.unlink(final_path)
        os.link(src_final, final_path)
        size = os.path.getsize(src_final)
        blob = None
        for v in (job.get("received") or {}).values():
            if v.get("done") and v.get("blob_sha256"):
                blob = v["blob_sha256"]
                break
        rec = job["received"].setdefault(rel, {})
        rec.update({"size": size, "received": size, "done": True, "blob_sha256": blob,
                    "linked_to": os.path.relpath(src_final, job["target_path"]).replace(os.sep, "/")})
        job["files_done"] = int(job.get("files_done") or 0) + 1
        if job["state"] == S_LEASED:
            self._transition(job, S_RUNNING)
        self.store.put_job(job)
        self.log("job %s 硬链接登记 %s ← %s（0 字节）", job["job_id"], rel, rec["linked_to"])
        return {"received": 0, "next_offset": size, "done": True, "linked": True,
                "blob_sha256": blob, "state": job["state"]}

    def _check_lease(self, job: Dict[str, Any], lease_token: Optional[str]) -> None:
        exp = job.get("lease_expires_ms")
        if exp and int(exp) < self.clock() and job["state"] in (S_LEASED, S_RUNNING):
            job["state"] = S_QUEUED
            job["lease_owner"] = None
            job["lease_token"] = None
            self.store.put_job(job)
            raise Conflict("租约已过期，作业回到 queued", code="lease_expired")
        if lease_token and job.get("lease_token") and lease_token != job["lease_token"]:
            raise Forbidden("lease_token 不匹配", code="bad_lease_token")

    # ------------------------------------------------------------------ #
    # M7 进度
    # ------------------------------------------------------------------ #
    def record_progress(self, job_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        job = self.store.get_job(job_id) or self._raise_not_found(job_id)
        if job["state"] == S_LEASED:
            self._transition(job, S_RUNNING)
        for key in ("bytes_done", "files_done", "rate_bps", "eta_s", "current_file",
                    "dedup_ratio", "bytes_total", "files_total", "unique_bytes"):
            if key in payload and payload[key] is not None:
                job[key] = payload[key]
        if payload.get("readiness") is not None:
            job["readiness"] = payload["readiness"]        # F13 判据明细（供 UI 展示"疑似未写完"）
        if payload.get("source_manifest"):
            man = payload["source_manifest"]
            job["source_manifest"] = man
            job.setdefault("bytes_total", man.get("unique_bytes"))
            job.setdefault("files_total", man.get("file_count"))
            job["unique_bytes"] = man.get("unique_bytes")
            if man.get("apparent_bytes"):
                job["dedup_ratio"] = 1.0 - (float(man["unique_bytes"]) / float(man["apparent_bytes"]))
        tail = payload.get("log_tail") or []
        if tail:
            job["log_tail"] = (list(job.get("log_tail") or []) + [str(x) for x in tail])[-50:]
        if payload.get("delete_source_done"):
            job["delete_source_done"] = True
        self.store.put_job(job)
        return {"cancel_requested": bool(job.get("cancel_requested")), "state": job["state"],
                "bytes_done": job.get("bytes_done"), "files_done": job.get("files_done")}

    # ------------------------------------------------------------------ #
    # M8 完成 + 独立复核
    # ------------------------------------------------------------------ #
    def complete_job(self, job_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        job = self.store.get_job(job_id) or self._raise_not_found(job_id)
        if job["state"] == S_ARCHIVED:
            return {"job_id": job_id, "state": S_ARCHIVED, "already": True,
                    "verification": job.get("verification")}

        if payload.get("source_manifest"):
            job["source_manifest"] = payload["source_manifest"]
        if payload.get("readiness") is not None:
            job["readiness"] = payload["readiness"]
        if payload.get("delete_source_done"):
            job["delete_source_done"] = True
        if not payload.get("ok", True):
            job["state"] = S_FAILED
            job["error"] = str(payload.get("error") or "agent_reported_failure")[:1000]
            job["finished_at_ms"] = self.clock()
            self.store.put_job(job)
            return {"job_id": job_id, "state": S_FAILED, "error": job["error"]}

        self._transition(job, S_VERIFYING)
        self.store.put_job(job)
        result = self.verify_target(job, mode=job.get("verify_mode") or "manifest")
        job["verification"] = result
        if not result["ok"]:
            job["state"] = S_FAILED
            job["error"] = "verification_failed: %s" % result.get("reason")
            job["finished_at_ms"] = self.clock()
            self.store.put_job(job)
            self.log("job %s 复核失败：%s", job_id, result.get("reason"))
            return {"job_id": job_id, "state": S_FAILED, "verification": result,
                    "error": job["error"]}

        job["state"] = S_ARCHIVED
        job["finished_at_ms"] = self.clock()
        job["bytes_done"] = result.get("bytes") or job.get("bytes_done")
        job["files_done"] = result.get("file_count") or job.get("files_done")
        self._cleanup_tmp(job)
        authorized = self._delete_authorized(job, payload)
        job["delete_source_authorized"] = authorized
        self.store.put_job(job)
        if self.on_archived:
            try:
                self.on_archived(job)
            except Exception as exc:      # 回调失败不影响归档结论
                self.log("on_archived hook failed: %s", exc, level="warn")
        self.log("job %s archived: %s files=%s bytes=%s（复核通过）",
                 job_id, job["target_path"], result.get("file_count"), human_bytes(result.get("bytes")))
        return {"job_id": job_id, "state": S_ARCHIVED, "verification": result,
                "delete_source_authorized": authorized}

    def _cleanup_tmp(self, job: Dict[str, Any]) -> None:
        """归档成功后清掉空的 ``.trainlive-tmp``（残留 .part 说明有文件没传完，保留以便排障）。"""
        tmp = os.path.join(job["target_path"], TMP_DIRNAME)
        if not os.path.isdir(tmp):
            return
        try:
            for dp, dn, fn in os.walk(tmp, topdown=False):
                for name in fn:
                    os.unlink(os.path.join(dp, name))
                for name in dn:
                    os.rmdir(os.path.join(dp, name))
            os.rmdir(tmp)
        except OSError:
            pass

    def _delete_authorized(self, job: Dict[str, Any], payload: Dict[str, Any]) -> bool:
        """delete_source 二次确认（F6）。

        首选：M1 建作业时 UI 已回填 ``confirm_run_name`` == run 名（``delete_source_confirmed``）；
        兼容：M8 报文里再次回填同名 ``confirm_run_name`` 亦视为确认。
        两条都不满足 ⇒ 不授权（源目录绝不删）。
        """
        if not job.get("delete_source"):
            return False
        if job.get("delete_source_confirmed"):
            return True
        want = (job.get("run_name") or job.get("name") or "").strip()
        got = str(payload.get("confirm_run_name") or "").strip()
        if want and got == want:
            job["delete_source_confirmed"] = True
            return True
        job["delete_source_confirm_error"] = "confirm_run_name 不匹配（需要输入 run 名完全相同）"
        self.log("job %s delete_source 已请求但未确认（confirm_run_name 不匹配）", job["job_id"],
                 level="warn")
        return False

    # ------------------------------------------------------------------ #
    # 独立复核
    # ------------------------------------------------------------------ #
    def verify_target(self, job: Dict[str, Any], *, mode: Optional[str] = None,
                      sample_n: int = 8, seed: int = 20261008) -> Dict[str, Any]:
        """服务端自己扫目标目录核对（**不信客户端的"我传完了"**）。

        核对项：文件数、总字节、逐文件 size、硬链接组（同组目标侧须同 inode）、
        抽样内容 sha256（``mode=sha256`` 时全量）。
        """
        target = job["target_path"]
        mode = mode or job.get("verify_mode") or "manifest"
        man = job.get("source_manifest") or {}
        expected_files = man.get("files") or []

        if not os.path.isdir(target):
            return {"ok": False, "reason": "target_missing", "target_path": target}
        actual = scan_tree(target, ignore_names=(TMP_DIRNAME,))
        actual_by_rel = {f["relpath"]: f for f in actual}
        actual_bytes = sum(int(f["size"]) for f in actual)

        # 残留的 .part 说明还有文件没传完
        tmp_dir = os.path.join(target, TMP_DIRNAME)
        residue = []
        if os.path.isdir(tmp_dir):
            residue = [os.path.relpath(os.path.join(dp, n), tmp_dir).replace(os.sep, "/")
                       for dp, _dn, fn in os.walk(tmp_dir) for n in fn]

        problems: List[str] = []
        if residue:
            problems.append("tmp_residue:%d" % len(residue))

        if expected_files:
            exp_n = len(expected_files)
            if len(actual_by_rel) != exp_n:
                problems.append("file_count_mismatch:expected=%d actual=%d" % (exp_n, len(actual_by_rel)))
            for f in expected_files:
                a = actual_by_rel.get(f["relpath"])
                if a is None:
                    problems.append("missing:%s" % f["relpath"])
                elif int(a["size"]) != int(f["size"]):
                    problems.append("size_mismatch:%s(%d!=%d)" % (f["relpath"], a["size"], f["size"]))
            exp_bytes = sum(int(f["size"]) for f in expected_files)
            if exp_bytes != actual_bytes:
                problems.append("bytes_mismatch:expected=%d actual=%d" % (exp_bytes, actual_bytes))
        else:
            # 没有源清单时，只能核对"本作业实际收到的内容"
            rec = job.get("received") or {}
            for rel, st in rec.items():
                if not st.get("done"):
                    problems.append("not_received:%s" % rel)
                elif os.path.exists(join_under(target, rel)):
                    if os.path.getsize(join_under(target, rel)) != int(st.get("size") or -1):
                        problems.append("size_mismatch:%s" % rel)

        # 硬链接组：目标侧同组文件必须共享 inode（传输去重的可见证据）
        hardlink_ok = True
        group_report: List[Dict[str, Any]] = []
        for grp in (man.get("hardlink_groups") or []):
            rels = [r for r in grp.get("relpaths", []) if r in actual_by_rel]
            inodes = {actual_by_rel[r]["ino"] for r in rels}
            ok = bool(rels) and len(inodes) == 1
            hardlink_ok = hardlink_ok and ok
            group_report.append({"relpaths": rels, "target_inodes": sorted(inodes), "ok": ok})
        if group_report and not hardlink_ok:
            problems.append("hardlink_group_not_restored")

        # 内容抽样（大文件优先 + 确定性随机）
        checked = 0
        skipped_no_claim = 0
        hash_mismatch: List[str] = []
        candidates = [f for f in expected_files if f.get("relpath") in actual_by_rel]
        if candidates:
            if mode == "sha256":
                sample = candidates
            else:
                import random
                rnd = random.Random(seed)
                big = sorted(candidates, key=lambda f: -int(f["size"]))[:max(1, sample_n // 2)]
                big_rels = {f["relpath"] for f in big}
                rest = [f for f in candidates if f["relpath"] not in big_rels]
                sample = big + rnd.sample(rest, min(len(rest), max(0, sample_n - len(big))))
            for f in sample:
                want = f.get("blob_sha256")
                if not want:
                    skipped_no_claim += 1
                    continue
                got = sha256_file(join_under(target, f["relpath"]))
                checked += 1
                if got != want:
                    hash_mismatch.append(f["relpath"])
        if hash_mismatch:
            problems.append("sha256_mismatch:%d" % len(hash_mismatch))
        if candidates and skipped_no_claim == len(candidates):
            problems.append("no_hash_claims:客户端未提供任何 blob_sha256，无法做内容级复核")

        return {
            "ok": not problems,
            "reason": problems[0] if problems else None,
            "problems": problems[:20],
            "target_path": target,
            "file_count": len(actual_by_rel),
            "expected_file_count": len(expected_files) or None,
            "bytes": actual_bytes,
            "expected_bytes": (sum(int(f["size"]) for f in expected_files) if expected_files else None),
            "apparent_bytes": man.get("apparent_bytes"),
            "unique_bytes": man.get("unique_bytes"),
            "dedup_ratio": job.get("dedup_ratio"),
            "hashes_checked": checked,
            "hashes_skipped_no_claim": skipped_no_claim,
            "hash_mode": mode,
            "hardlink_groups": group_report,
            "tmp_residue": residue[:10],
            "verified_at_ms": self.clock(),
        }

    # ------------------------------------------------------------------ #
    # 水位（UI 顶栏）
    # ------------------------------------------------------------------ #
    def watermark(self) -> Dict[str, Any]:
        root = self.allowed_roots[0]
        used = None
        try:
            if os.path.isdir(root):
                used = dir_size_bytes(root)
        except OSError:
            used = None
        wm = cap.watermark(root, quota=self.quota_bytes, used_bytes=used)
        wm["jobs_active"] = len(self.store.list_jobs(limit=500)["jobs"])
        return wm

    # ------------------------------------------------------------------ #
    def _transition(self, job: Dict[str, Any], new_state: str) -> Dict[str, Any]:
        cur = job["state"]
        if new_state == cur:
            return job
        if new_state not in ALLOWED_STATE_TRANSITIONS.get(cur, set()):
            raise Conflict("非法状态迁移 %s → %s" % (cur, new_state))
        job["state"] = new_state
        if new_state in TERMINAL:
            job["finished_at_ms"] = self.clock()
        return job


def terminal_ok() -> frozenset:
    return frozenset((S_ARCHIVED, S_FAILED, S_CANCELED))


# --------------------------------------------------------------------------- #
# 本地（同机）归档：模式① nfs-local
# --------------------------------------------------------------------------- #
def archive_local(src_dir: str, target_path: str, *, logger: Optional[Callable[..., None]] = None,
                  delete_source: bool = False) -> Dict[str, Any]:
    """同机/同 NFS 内归档：**保留硬链接**地复制目录（``os.link`` 重建同 inode 组）。

    仅当源与目标在同一 storage 时可用（模式①）。不使用 ``cp -r``（会丢硬链接、翻倍占用）。
    """
    log = logger or (lambda *a, **k: None)
    man = build_manifest(src_dir)
    os.makedirs(target_path, exist_ok=True)
    done_inode: Dict[str, str] = {}
    copied = linked = 0
    for f in man["files"]:
        src = os.path.join(src_dir, f["relpath"])
        dst = join_under(target_path, f["relpath"])
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if f["group"] in done_inode:
            os.link(done_inode[f["group"]], dst)
            linked += 1
        else:
            shutil.copy2(src, dst)
            done_inode[f["group"]] = dst
            copied += 1
    log("local archive: %d copied + %d hardlinked → %s", copied, linked, target_path)
    if delete_source:
        raise Forbidden("本地模式删除源目录需用户显式确认，本函数不执行", code="delete_not_allowed")
    return {"manifest": man, "copied": copied, "linked": linked, "target_path": target_path}
