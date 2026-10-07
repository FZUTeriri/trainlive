#!/usr/bin/env bash
# cpu75 真实文件端到端验收（P3 归档）
# ---------------------------------------------------------------------------
# 在 cpu75 上用**真实文件**跑完整链路：
#   构造含硬链接的假 checkpoint（模仿 CP0 的 iter_N 结构 + tracker 时序）
#   → mock 服务端（独立进程，HTTP）→ tlive-archive create → archiver.agent 分块上传
#   → 服务端独立复核 → archived
# 并断言：逐文件 sha256 一致、硬链接组在目标侧共享 inode、实际传输字节 < apparent。
#
# 目标根默认落在**真实 /share NFS** 上（/share/users/liangzhu/trainlive-archive/tests-e2e-*），
# 结束后整目录删除，不留残留。
#
# 用法： bash tests/archiver/e2e_cpu75.sh [工作根] [归档根]
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
work="${1:-$HOME/.tlive-e2e-$$}"
arch_root="${2:-/share/users/liangzhu/trainlive-archive}"
target="$arch_root/tests-e2e-$$"
port="${PORT:-15002}"
token="e2e-token-$$"
state="$work/jobs.json"
mock_pid=""

cleanup() {
  local rc=$?
  [[ -n "$mock_pid" ]] && kill "$mock_pid" 2>/dev/null || true
  wait "$mock_pid" 2>/dev/null || true
  rm -rf "$work" "$target"
  echo "== 清理完成：$work / $target 已删除 =="
  exit $rc
}
trap cleanup EXIT

cd "$repo_root"
echo "==================== cpu75 归档端到端验收 ===================="
echo "repo=$repo_root"
echo "python=$(python3 -V 2>&1)"
echo "target=$target   （/share NFS：$(df -hT "$arch_root" 2>/dev/null | tail -1 | awk '{print $1,$2}')）"

# ---------- 1. 造真实文件（含硬链接）----------
save_root="$work/src/chemcot"
iter="$save_root/iter_0000010"
mkdir -p "$iter" "$target"
shards=6
bytes_per_shard=$((4 * 1024 * 1024))
for i in $(seq 0 $((shards - 1))); do
  head -c "$bytes_per_shard" /dev/urandom > "$iter/__0_${i}.distcp"
done
# 3 个分片共享同一 inode（模拟 DCP 跨 iter 复用）
for k in 0 1 2; do ln "$iter/__0_${k}.distcp" "$iter/__1_${k}.distcp"; done
head -c 65536 /dev/urandom > "$iter/.metadata"
sleep 0.05
echo "10" > "$save_root/latest_checkpointed_iteration.txt"   # tracker 最后写（F13 时序）

echo
echo "---- 源目录（真实文件 + 硬链接）----"
ls -l --time-style=+ "$iter" | head -12
apparent=$(du -sb --apparent-size "$iter" | awk '{print $1}')
unique=$(du -sb "$iter" | awk '{print $1}')
echo "文件数=$(find "$iter" -type f | wc -l)  apparent=${apparent}B  du(去重后)=${unique}B"

# ---------- 2. 起 mock 服务端（独立进程）----------
python3 tests/archiver/mock_server.py --host 127.0.0.1 --port "$port" \
        --root "$target" --state "$state" --token "$token" > "$work/mock.log" 2>&1 &
mock_pid=$!
for _ in $(seq 1 50); do
  curl -s -o /dev/null -m 1 "http://127.0.0.1:$port/healthz" && break
  sleep 0.2
done
echo
echo "---- mock 服务端 ----"
curl -s "http://127.0.0.1:$port/healthz"; echo

# ---------- 3. 用 CLI 发起归档（M1）----------
echo
echo "---- [CLI] tlive-archive create ----"
export PYTHONPATH="$repo_root"
create_out=$(python3 tools/tlive-archive create --server "http://127.0.0.1:$port" \
      --token "$token" --asset-id "asset-e2e-$$" --source "$iter" \
      --target-root "$target" --run-name chemcot --project qwen \
      --node cp0 --needed-bytes "$apparent" --json)
echo "$create_out"
job_id=$(python3 -c "import json,sys; print(json.loads(sys.argv[1])['job_id'])" "$create_out")
echo "job_id=$job_id"

# ---------- 4. 跑 agent（分块上传 + F13 判据）----------
echo
echo "---- [agent] 分块上传（chunk=2MiB, bwlimit=200MB/s）----"
python3 -m archiver.agent --server "http://127.0.0.1:$port" --node cp0 --token "$token" \
        --once --chunk-mib 2 --bwlimit-kbps 1600000 --state-dir "$work/state" 2>&1 | grep -vE '^\[info\] agent 启动'

# ---------- 5. 查状态（M3）----------
echo
echo "---- [CLI] tlive-archive status ----"
python3 tools/tlive-archive status --server "http://127.0.0.1:$port" --token "$token" \
        --job-id "$job_id" --json | python3 -c '
import json,sys
j = json.load(sys.stdin)
v = j.get("verification") or {}
print("state           :", j["state"])
print("target_path     :", j["target_path"])
print("bytes_done      :", j["bytes_done"])
print("unique_bytes    :", j.get("unique_bytes"))
print("dedup_ratio     :", j.get("dedup_ratio"))
print("复核 ok          :", v.get("ok"), "| 文件数:", v.get("file_count"), "| 字节:", v.get("bytes"))
print("内容抽样哈希     :", v.get("hashes_checked"), "个")
print("硬链接组校验     :", v.get("hardlink_groups"))
print("问题            :", v.get("problems"))
'
dst=$(python3 -c "import json,sys; print(json.loads(sys.stdin.read())['target_path'])" <<< "$(python3 tools/tlive-archive status --server http://127.0.0.1:$port --token "$token" --job-id "$job_id" --json)")

# ---------- 6. 独立断言：逐文件 sha256 + 硬链接 + 去重字节 ----------
echo
echo "---- 独立断言 ----"
fail=0
while IFS= read -r rel; do
  a=$(sha256sum "$iter/$rel" | awk '{print $1}')
  b=$(sha256sum "$dst/$rel" | awk '{print $1}')
  if [[ "$a" == "$b" ]]; then echo "  OK   sha256 一致  $rel"; else echo "  FAIL sha256 不一致 $rel"; fail=1; fi
done < <(cd "$iter" && find . -type f -printf '%P\n' | sort)

ino_a=$(stat -c %i "$dst/__0_0.distcp"); ino_b=$(stat -c %i "$dst/__1_0.distcp"); ino_c=$(stat -c %i "$dst/__1_2.distcp")
nlink=$(stat -c %h "$dst/__1_0.distcp")
if [[ "$ino_a" == "$ino_b" && "$ino_a" == "$ino_c" && "$nlink" == "4" ]]; then
  echo "  OK   硬链接组已还原：__0_0/__1_0/__1_2 共享 inode=$ino_a，nlink=$nlink"
else
  echo "  FAIL 硬链接组未还原：inode=$ino_a/$ino_b/$ino_c nlink=$nlink"; fail=1
fi

sent=$(python3 -c "
import json
d=json.load(open('$state'))
j=[x for x in d['jobs'].values() if x['job_id']=='$job_id'][0]
recv=sum(int(v.get('received') or 0) for v in (j.get('received') or {}).values() if v.get('done'))
print(recv)")
echo "  去重证据：apparent=${apparent}B  实际传输=${sent}B  节省=$((apparent - sent))B"
if (( sent < apparent )); then echo "  OK   实际传输 < apparent（硬链接去重生效）"; else echo "  FAIL 未去重"; fail=1; fi

# ---------- 7. tlive-doctor ----------
echo
echo "---- [CLI] tlive-doctor（真实 HTTP 体检）----"
python3 tools/tlive-doctor --server "http://127.0.0.1:$port" --token "$token" --node cp0 \
        --archive-root "$arch_root" --skip-tls --check-checkpoint "$iter" | tail -14 || true

echo
if [[ "$fail" == "0" ]]; then
  echo "========== 结论：PASS（端到端 + 硬链接去重 + 独立复核 全部通过）=========="
else
  echo "========== 结论：FAIL =========="
  exit 1
fi
