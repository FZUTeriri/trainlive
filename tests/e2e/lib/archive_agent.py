"""在 cpu75 上跑节点侧归档 agent（verifier 自用夹具；不改产品代码）。

为什么在 cpu75 上跑：归档目标根 `/share/users/liangzhu/trainlive-archive/` 只在 cpu75 上挂着。
token 通过 **ssh stdin** 传到远端 0600 文件，**不打印、不落仓库**。
"""
from __future__ import annotations

import os
import shlex
import subprocess

from lib import procs, target

REPO_ON_CPU75 = os.environ.get("TL_SRC_ON_CPU75", "/home/liangzhu/trainlive-src")
REMOTE_TOKEN = "/tmp/.tl-e2e-agent-token"
REMOTE_LOG = "/tmp/.tl-e2e-agent.log"
REMOTE_PID = "/tmp/.tl-e2e-agent.pid"


def _ssh_argv(host="cpu75"):
    """取 procs.ssh 已解析出的可用候选 argv（复用回退逻辑，避免重复探测）。"""
    procs.ssh(host, "true")
    cands = procs._SSH_CACHE.get(host) or procs._ssh_candidates(host)
    return cands[0]


def push_token(token, host="cpu75"):
    argv = [a for a in _ssh_argv(host) if a != "{cmd}"]
    cmd = f"umask 077; cat > {REMOTE_TOKEN}; chmod 600 {REMOTE_TOKEN}; wc -c < {REMOTE_TOKEN}"
    p = subprocess.run(argv + [cmd], input=token.encode(), capture_output=True, timeout=60)
    return p.returncode == 0, procs._clean(p.stdout.decode() + p.stderr.decode())


# agent 跑在 cpu75 上，必须用**内网 IP**：实测 cpu75 自己访问 10.26.15.53（校园 1:1 NAT）
# 是 TIMEOUT，而 172.16.12.75 → 200。用 NAT IP 会让 agent 一直重试领不到作业。
AGENT_BASE = os.environ.get("TL_AGENT_BASE", "https://172.16.12.75:15001")
AGENT_CA = os.environ.get("TL_AGENT_CA", "/home/liangzhu/trainlive-prod/certs/ca.crt")


def start_agent(node_id, base=None, host="cpu75", *, extra=None, wait_s=3.0):
    tok_ok, info = push_token(target.node_token() or "", host)
    if not tok_ok:
        raise RuntimeError(f"推送 token 到 cpu75 失败: {info[:200]}")
    # 先清掉可能还在跑的旧 agent（否则旧进程用错 server 会一直抢不到作业、日志混淆）
    procs.ssh(host, "pkill -f 'archiver.agent' 2>/dev/null; sleep 0.5; true")
    args = [f"cd {REPO_ON_CPU75} &&",
            f"nohup python3 -m archiver.agent --server {shlex.quote(base or AGENT_BASE)}",
            f"--node {shlex.quote(node_id)} --token-file {REMOTE_TOKEN}",
            f"--ca-file {shlex.quote(AGENT_CA)}"]
    if extra:
        args += [shlex.quote(str(x)) for x in extra]
    args += [f"> {REMOTE_LOG} 2>&1 & echo $! > {REMOTE_PID}; sleep {wait_s}; cat {REMOTE_PID}"]
    rc, out = procs.ssh(host, " ".join(args), timeout=60)
    pid = (out or "").strip().splitlines()[-1].strip() if out.strip() else ""
    return {"rc": rc, "pid": pid, "log_path": REMOTE_LOG}


def agent_log(host="cpu75", tail=200):
    rc, out = procs.ssh(host, f"tail -n {tail} {REMOTE_LOG} 2>&1")
    return out


def agent_alive(host="cpu75"):
    rc, out = procs.ssh(host, f"cat {REMOTE_PID} 2>/dev/null | xargs -r kill -0 && echo ALIVE || echo DEAD")
    return "ALIVE" in (out or "")


def stop_agent(host="cpu75"):
    rc, out = procs.ssh(host, f"cat {REMOTE_PID} 2>/dev/null | xargs -r kill 2>/dev/null; "
                              f"sleep 1; rm -f {REMOTE_PID}; echo stopped")
    return out


def cleanup_remote(host="cpu75"):
    procs.ssh(host, f"rm -f {REMOTE_TOKEN} {REMOTE_LOG} {REMOTE_PID}")
