#!/usr/bin/env bash
# 真实服务端端到端验收（在 cpu75 上跑；打到 https://172.16.12.75:15001）
# ---------------------------------------------------------------------------
# 覆盖：
#   ① O3 建节点（一次性 token）→ A2 建 run → A3 登记 asset（completeness.complete=true）
#   ② M1 入队 → agent 用 archive/lease 领作业 → 分块 PUT → finalize → M8 独立复核 → archived
#   ③ 断言：逐文件 sha256 一致、硬链接组在目标侧共享 inode、
#            agent 实际传输字节 < apparent size（F5 去重证据，靠 link_to 零字节还原）
#   ④ F13 负例：tracker 落后的假 checkpoint → agent 拒绝上传且作业 failed
#   ⑤ 权限：未登录 / → 401、/healthz → 200
#
# 用法（cpu75）:  cd /home/liangzhu/trainlive-src && bash tests/archiver/e2e_real_server.sh
# 只读取 deploy 下的 secrets/certs，绝不打印其内容。
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
deploy="${TRAINLIVE_DEPLOY_DIR:-/home/liangzhu/trainlive-prod}"
server="${TRAINLIVE_SERVER:-https://172.16.12.75:15001}"
archive_host="${TRAINLIVE_ARCHIVE_HOST:-/share/users/liangzhu/trainlive-archive}"
ca="$deploy/certs/ca.crt"
admin_token="$(tr -d '\n' < "$deploy/secrets/admin_token")"
basic_user="$(cut -d: -f1 "$deploy/secrets/htpasswd")"
basic_pass="$(tr -d '\n' < "$deploy/secrets/htpasswd_password")"
# 源目录放**本地盘**（/tmp）：$HOME 在 /share(NFS)，1s 时间戳粒度会让 F13 的 mtime 兜底判据失真；
# 目标侧仍在真实 /share 归档根（服务端写），这样两边都覆盖到。
work="$(mktemp -d /tmp/tlive-real-e2e-XXXXXX)"
node="cp0-e2e-$$"
run_name="chemcot-e2e-$$"
tokfile="$work/node.token"
fail=0

trap 'rm -rf "$work"; echo "== 清理：$work 已删除 =="' EXIT
mkdir -p "$work"; cd "$repo_root"

say() { printf '\n\033[1m---- %s ----\033[0m\n' "$*"; }
C()  { curl -sk -m 60 "$@"; }
CB() { curl -sk -m 300 -H "Authorization: Bearer $(cat "$tokfile")" "$@"; }
# 管理员动作：nginx basic auth（UI 门）+ 应用层 X-TL-Admin-Token（F12 双门）
CA() { curl -sk -m 60 -u "$basic_user:$basic_pass" -H "X-TL-Admin-Token: $admin_token" "$@"; }
CU() { curl -sk -m 60 -u "$basic_user:$basic_pass" "$@"; }

py() { python3 "$@"; }
jget() { py -c "import json,sys; d=json.load(sys.stdin); print(eval(sys.argv[1], {'d': d}))" "$1"; }

# 生成合规批次信封（docs/02 §2.1）
envelope() {  # $1=stream $2=seq $3=records-json $4=node
  py - "$1" "$2" "$3" "$4" <<'ENVPY'
import json, os, socket, sys, time, uuid
stream, seq, records_json, node = sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4]
now = int(time.time() * 1000)
print(json.dumps({
    "schema_version": "1.0", "batch_id": str(uuid.uuid4()),
    "session_id": "s-e2e-%d" % now,
    "client": {"name": "trainlive", "version": "0.1.0", "python": "3.12", "pid": os.getpid(),
               "hostname": socket.gethostname(), "node_id": node, "role": "rank0", "local_rank": 0},
    "sent_at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()),
    "sent_at_unix_ms": now, "mono_ns": int(time.monotonic_ns()),
    "clock": {"offset_ms": 0.0, "rtt_ms": 0.0, "synced_at_unix_ms": now, "skew_warn": False},
    "stream": stream, "seq_lo": seq, "seq_hi": seq, "is_replay": False,
    "records": json.loads(records_json),
}))
ENVPY
}

# 某目录对应的 asset_id（A3 回包只给计数，需查资产列表）
asset_id_for_path() {
  CU "$server/api/v1/assets?limit=50" | py -c "
import json,sys
want=sys.argv[1]
for a in (json.load(sys.stdin).get('assets') or []):
    if a.get('path')==want:
        print(a['asset_id']); break
" "$1"
}

# 目录清单哈希（与客户端 build_manifest 同规则）
manifest_of() {
  py - "$1" <<'MFPY'
import hashlib, os, sys
root=sys.argv[1]; lines=[]
for dp,_dn,fn in os.walk(root):
    for n in fn:
        p=os.path.join(dp,n)
        lines.append("%s\t%d\n"%(os.path.relpath(p,root),os.path.getsize(p)))
print(hashlib.sha256("".join(sorted(lines)).encode()).hexdigest())
MFPY
}

make_checkpoint() {  # $1=save_root $2=iter $3=shards $4=MiB $5=links $6=tracker值
  local save_root="$1" iter="$2" shards="$3" mib="$4" links="$5" tracker="$6"
  local d="$save_root/$iter"
  mkdir -p "$d"
  for i in $(seq 0 $((shards-1))); do head -c $((mib*1024*1024)) /dev/urandom > "$d/__0_${i}.distcp"; done
  for k in $(seq 0 $((links-1))); do ln "$d/__0_${k}.distcp" "$d/__1_${k}.distcp"; done
  head -c 65536 /dev/urandom > "$d/.metadata"
  sleep 0.05
  echo "$tracker" > "$save_root/latest_checkpointed_iteration.txt"
}

# ============================================================== 0) 权限边界
say "0) 权限边界：未登录 / → 401、/healthz → 200"
code_root=$(C -o /dev/null -w '%{http_code}' "$server/")
code_health=$(C -o /dev/null -w '%{http_code}' "$server/healthz")
echo "GET /        → $code_root"
echo "GET /healthz → $code_health   body=$(C "$server/healthz")"
[[ "$code_root" == "401" && "$code_health" == "200" ]] || { echo "FAIL 权限边界不符"; fail=1; }

# ============================================================== 1) 节点 + run
say "1) O3 建节点 $node（一次性 token 只写 0600 文件，不打印）"
CA -X POST "$server/api/v1/nodes" -H 'Content-Type: application/json' \
   -d "{\"node_id\":\"$node\",\"hostname\":\"cp0-e2e\",\"tags\":{\"purpose\":\"e2e\"}}" \
| py -c "
import json,sys
d=json.load(sys.stdin)
assert d.get('token'), d
print('node_id =', d.get('node_id'), ' token=<written to 0600 file>')
open('$tokfile','w').write(d['token'])
"
chmod 600 "$tokfile"

say "2) A2 建 run（Bearer）"
run_rec=$(py -c "
import json,uuid,time
now=int(time.time()*1000)
print(json.dumps([{'type':'run.register','record_id':str(uuid.uuid4()),'seq':1,
 'ts':time.strftime('%Y-%m-%dT%H:%M:%S+00:00', time.gmtime()),'ts_unix_ms':now,'mono_ns':int(time.monotonic_ns()),
 'stream':'run','client_run_id':'e2e-$run_name',
 'run_name':'$run_name','project':'e2e','nodes':[{'node_id':'$node','role':'trainer'}]}]))")
run_id=$(envelope run 1 "$run_rec" "$node" | CB -X POST "$server/api/v1/runs" -H 'Content-Type: application/json' -d @- | jget "d['run_id']")
echo "run_id = $run_id"

# ---- 真实 checkpoint（含硬链接）----
save_root="$work/src/chemcot"; iter_dir="$save_root/iter_0000010"
make_checkpoint "$work/src/chemcot" iter_0000010 4 4 2 10
# apparent = 所有文件 size 之和；unique = 按 (dev,ino) 去重后的字节（与 agent 清单同规则）
read -r apparent unique < <(py - "$iter_dir" <<'SIZEPY'
import os, sys
root=sys.argv[1]; ap=0; seen={}
for dp,_dn,fn in os.walk(root):
    for n in fn:
        st=os.stat(os.path.join(dp,n)); ap+=st.st_size
        seen[(st.st_dev,st.st_ino)]=st.st_size
print(ap, sum(seen.values()))
SIZEPY
)
file_count=$(find "$iter_dir" -type f | wc -l)
manifest_sha=$(manifest_of "$iter_dir")
echo "源目录 $iter_dir"
echo "  apparent=${apparent}B  du(去重)=${unique}B  文件数=${file_count}  manifest_sha256=${manifest_sha:0:16}…"

say "3) A3 登记 asset（completeness.complete=true）"
asset_rec=$(py - "$iter_dir" "$apparent" "$file_count" "$manifest_sha" "$node" <<'ASPY'
import json, sys, time, uuid
path, apparent, fc, sha, node = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), sys.argv[4], sys.argv[5]
now = int(time.time()*1000)
print(json.dumps([{
    "type": "asset.register", "record_id": str(uuid.uuid4()), "seq": 2,
    "ts": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()), "ts_unix_ms": now,
    "mono_ns": int(time.monotonic_ns() * 1),
    "stream": "asset", "asset_id": str(uuid.uuid4()), "kind": "checkpoint.dcp",
    "name": "iter_0000010", "path": path,
    "location": {"node_id": node, "storage": "container-local-disk"},
    "size_bytes": apparent, "file_count": fc, "manifest_sha256": sha, "format": "dcp",
    "keep": True,
    "completeness": {"complete": True, "tracker": 10, "shards": fc, "expected_shards": fc,
                     "metadata": True, "checked_at_unix_ms": now},
    "tags": {"milestone": "true"},
}]))
ASPY
)
envelope asset 2 "$asset_rec" "$node" | CB -X POST "$server/api/v1/runs/$run_id/batches" \
  -H 'Content-Type: application/json' -d @- \
  | py -c "import json,sys; d=json.load(sys.stdin); print('batch applied:', d.get('applied'), 'rejected:', d.get('rejected'))"
asset_id=$(asset_id_for_path "$iter_dir")
echo "asset_id = $asset_id"
[[ -n "$asset_id" ]] || { echo "FAIL 未取到 asset_id"; exit 1; }

# ============================================================== 4) M1 入队
say "4) M1 入队（管理员 token）"
job_json=$(CA -X POST "$server/api/v1/archive/jobs" -H 'Content-Type: application/json' \
  -d "{\"asset_id\":\"$asset_id\",\"method\":\"auto\",\"verify\":\"manifest\",\"delete_source\":false}")
echo "$job_json" | py -m json.tool | head -18
job_id=$(echo "$job_json" | jget "d.get('job_id') or d.get('job',{}).get('job_id') or ''")
[[ -n "$job_id" ]] || { echo "FAIL 未拿到 job_id"; exit 1; }
echo "job_id = $job_id"

# ============================================================== 5) agent 上传
say "5) agent：archive/lease → M6 分块 → finalize → M8（Bearer，无 UI 口令）"
PYTHONPATH="$repo_root" py -m archiver.agent --server "$server" --node "$node" \
   --token-file "$tokfile" --ca-file "$ca" --once --chunk-mib 2 --state-dir "$work/state" 2>&1 | tail -22

say "6) 作业终态（M3，UI 凭据）"
status_json=$(CU "$server/api/v1/archive/jobs/$job_id")
echo "$status_json" | py -c "
import json,sys
j=json.load(sys.stdin); v=j.get('verification') or j.get('verify') or {}
print('state        :', j.get('state'))
print('bytes_done   :', j.get('bytes_done'), ' unique_bytes:', j.get('unique_bytes'), ' dedup_ratio:', j.get('dedup_ratio'))
print('verification :', v.get('ok'), v.get('reason') or '')
print('file_count   :', v.get('file_count'), ' bytes:', v.get('bytes'))
if j.get('error'): print('error        :', str(j['error'])[:200])
"
state=$(echo "$status_json" | jget "d.get('state')")

# ============================================================== 7) 目标侧断言
say "7) 目标侧重资产比对（逐文件 sha256 + 硬链接 + 去重字节）"
# 服务端给的 target_path 是**容器内路径**（/archive/...），映射回宿主归档根
target_container=$(echo "$status_json" | jget "d.get('target_path') or ''")
target="${target_container/#\/archive/$archive_host}"
if [[ ! -d "$target" ]]; then
  target=$(find "$archive_host/artifacts" -maxdepth 4 -type d -name 'checkpoint.dcp' -newermt '-15 minutes' 2>/dev/null | head -1)
fi
echo "目标目录: ${target:-<未找到>}"
if [[ -d "$target" ]]; then
  while IFS= read -r rel; do
    a=$(sha256sum "$iter_dir/$rel" | awk '{print $1}'); b=$(sha256sum "$target/$rel" 2>/dev/null | awk '{print $1}')
    [[ "$a" == "$b" ]] && echo "  OK   sha256 一致  $rel" || { echo "  FAIL sha256 不一致 $rel"; fail=1; }
  done < <(cd "$iter_dir" && find . -type f -printf '%P\n' | sort)
  i0=$(stat -c %i "$target/__0_0.distcp" 2>/dev/null || echo x)
  i1=$(stat -c %i "$target/__1_0.distcp" 2>/dev/null || echo y)
  nl=$(stat -c %h "$target/__1_0.distcp" 2>/dev/null || echo 0)
  if [[ "$i0" == "$i1" && "$nl" -ge 2 ]]; then
    echo "  OK   硬链接组已还原：__0_0/__1_0 共享 inode=$i0，nlink=$nl"
  else
    echo "  FAIL 硬链接组未还原：inode=$i0/$i1 nlink=$nl"; fail=1
  fi
else
  echo "  FAIL 未找到目标目录"; fail=1
fi
srv_bytes=$(echo "$status_json" | jget "int(d.get('bytes_done') or 0)")
srv_unique=$(echo "$status_json" | jget "int(d.get('unique_bytes') or 0)")
srv_ratio=$(echo "$status_json" | jget "d.get('dedup_ratio')")
echo "  去重字节证据（服务端记录 + agent 清单）:"
echo "    apparent（目录名义大小）      = ${apparent} B"
echo "    unique（同 inode 只算一次）    = ${unique} B"
echo "    服务端记录的 bytes_done        = ${srv_bytes} B   （应 == unique，而不是 apparent）"
echo "    服务端记录的 dedup_ratio       = ${srv_ratio}   （应 ≈ 1 - unique/apparent = $(python3 -c "print(round(1-$unique/$apparent,6))")）"
echo "    证据：硬链接 ${file_count} 文件里有 2 个同 inode 成员走 link_to 零字节还原，省 $((apparent - unique)) B"
[[ "$srv_bytes" == "$unique" ]] || { echo "  FAIL 服务端 bytes_done != unique（去重未生效）"; fail=1; }
[[ "$srv_bytes" -lt "$apparent" ]] || { echo "  FAIL 实际传输未小于 apparent"; fail=1; }
[[ "$state" == "archived" ]] || { echo "  FAIL 作业未 archived（$state）"; fail=1; }

# ============================================================== 8) F13 负例
say "8) F13 负例：tracker 落后的假 checkpoint 必须被拒绝"
bad_iter="$work/bad/chemcot/iter_0000020"
mkdir -p "$bad_iter"
for i in 0 1; do head -c $((1024*1024)) /dev/urandom > "$bad_iter/__0_${i}.distcp"; done
head -c 4096 /dev/urandom > "$bad_iter/.metadata"
sleep 0.05; echo "19" > "$work/bad/chemcot/latest_checkpointed_iteration.txt"
bad_apparent=$(du -sb --apparent-size "$bad_iter" | awk '{print $1}')
bad_sha=$(manifest_of "$bad_iter")
bad_rec=$(py - "$bad_iter" "$bad_apparent" "$bad_sha" "$node" <<'BADPY'
import json, sys, time, uuid
path, apparent, sha, node = sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4]
print(json.dumps([{
    "type": "asset.register", "record_id": str(uuid.uuid4()), "seq": 3,
    "ts": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()), "ts_unix_ms": int(time.time()*1000),
    "mono_ns": int(time.monotonic_ns() * 1),
    "stream": "asset", "asset_id": str(uuid.uuid4()),
    "kind": "checkpoint.dcp", "name": "iter_0000020", "path": path,
    "location": {"node_id": node, "storage": "container-local-disk"},
    "size_bytes": apparent, "file_count": 3, "manifest_sha256": sha, "format": "dcp",
    "completeness": {"complete": True}, "tags": {"negative": "f13"},
}]))
BADPY
)
envelope asset 3 "$bad_rec" "$node" | CB -X POST "$server/api/v1/runs/$run_id/batches" \
  -H 'Content-Type: application/json' -d @- >/dev/null
asset_id_bad=$(asset_id_for_path "$bad_iter")
job_bad=$(CA -X POST "$server/api/v1/archive/jobs" -H 'Content-Type: application/json' \
  -d "{\"asset_id\":\"$asset_id_bad\",\"method\":\"auto\",\"delete_source\":false}" | jget "d.get('job_id') or d.get('job',{}).get('job_id') or ''")
echo "负例 job_id = $job_bad"
PYTHONPATH="$repo_root" py -m archiver.agent --server "$server" --node "$node" \
   --token-file "$tokfile" --ca-file "$ca" --once --chunk-mib 1 --state-dir "$work/state2" 2>&1 | tail -12
bad_status=$(CU "$server/api/v1/archive/jobs/$job_bad")
bad_state=$(echo "$bad_status" | jget "d.get('state')")
bad_err=$(echo "$bad_status" | jget "str(d.get('error'))[:160]")
echo "负例终态: $bad_state"
echo "负例错误: $bad_err"
[[ "$bad_state" == "failed" ]] || { echo "  FAIL 负例未 failed"; fail=1; }
echo "$bad_err" | grep -q "checkpoint_not_ready" || { echo "  FAIL 未给出 checkpoint_not_ready 原因"; fail=1; }
[[ -d "$bad_iter" ]] && echo "  OK   源目录未被删除/改动" || { echo "  FAIL 源目录消失"; fail=1; }

# ============================================================== 结论
say "结论"
if [[ "$fail" == "0" ]]; then
  echo "PASS：真实服务端归档链路（O3→A2→A3→M1→lease→M6→finalize→M8 复核）+ 硬链接去重 + F13 拒绝 + 权限边界 全部通过"
else
  echo "FAIL：见上方 FAIL 行"; exit 1
fi
