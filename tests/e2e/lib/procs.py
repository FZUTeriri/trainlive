"""后台进程管理 + 证据落盘（独立验证脚手架）。"""
from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import time

E2E_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO_ROOT = os.path.dirname(os.path.dirname(E2E_DIR))  # trainlive/
ARTIFACT_DIR = os.path.join(E2E_DIR, "artifacts")


def artifact(name):
    os.makedirs(ARTIFACT_DIR, exist_ok=True)
    return os.path.join(ARTIFACT_DIR, name)


def dump(name, text):
    """把原始输出落盘，返回路径（报告里的'证据位置'）。"""
    p = artifact(name)
    with open(p, "w", encoding="utf-8") as f:
        f.write(text if isinstance(text, str) else str(text))
    return p


def dump_json(name, obj):
    return dump(name, json.dumps(obj, ensure_ascii=False, indent=2, default=str))


class Proc:
    """一个被托管的后台进程，stdout/stderr 汇总到内存 + 文件。"""

    def __init__(self, args, *, name=None, env=None, cwd=None, log_name=None):
        self.args = args
        self.name = name or os.path.basename(str(args[0]))
        self.log_path = artifact(log_name or f"{self.name}.log")
        self._f = open(self.log_path, "wb")
        e = dict(os.environ)
        e.setdefault("PYTHONUNBUFFERED", "1")
        if env:
            e.update(env)
        self.popen = subprocess.Popen(
            args, stdout=self._f, stderr=subprocess.STDOUT,
            env=e, cwd=cwd or REPO_ROOT, start_new_session=True,
        )

    @property
    def pid(self):
        return self.popen.pid

    def alive(self):
        return self.popen.poll() is None

    def log(self):
        try:
            with open(self.log_path, "r", encoding="utf-8", errors="replace") as f:
                return f.read()
        except OSError:
            return ""

    def wait_exit(self, timeout=10.0):
        try:
            return self.popen.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None

    def stop(self, sig=signal.SIGTERM, timeout=8.0):
        if self.popen.poll() is not None:
            return self.popen.returncode
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(os.getpgid(self.popen.pid), sig)
        rc = self.wait_exit(timeout)
        if rc is None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(os.getpgid(self.popen.pid), signal.SIGKILL)
            rc = self.wait_exit(5.0)
        with contextlib.suppress(Exception):
            self._f.close()
        return rc

    def kill9(self):
        return self.stop(sig=signal.SIGKILL, timeout=5.0)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.stop()


def spawn_module(module, args, *, py=None, **kw):
    py = py or sys.executable
    return Proc([py, "-m", module, *args], name=module, **kw)


def spawn_script(path, args, *, py=None, **kw):
    py = py or sys.executable
    return Proc([py, path, *args], name=os.path.basename(path), **kw)


def wait_port(host, port, timeout=15.0, interval=0.1):
    import socket
    deadline = time.time() + timeout
    while time.time() < deadline:
        s = socket.socket()
        s.settimeout(0.5)
        try:
            s.connect((host, port))
            return True
        except OSError:
            time.sleep(interval)
        finally:
            s.close()
    return False


def free_port():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def run(cmd, *, timeout=60, cwd=None, shell=False, env=None):
    """前台命令，返回 (rc, stdout, stderr)；永不抛异常。"""
    e = dict(os.environ)
    if env:
        e.update(env)
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout, cwd=cwd or REPO_ROOT,
                           shell=shell, env=e)
        return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")
    except subprocess.TimeoutExpired as ex:
        return 124, (ex.stdout or b"").decode("utf-8", "replace"), f"TIMEOUT after {timeout}s"
    except Exception as ex:  # noqa: BLE001
        return 127, "", f"{ex.__class__.__name__}: {ex}"


NOISE = ("hostfile_replace_entries", "Warning: Permanently added",
        "setlocale: LC_ALL", "cannot change locale")

_SSH_CACHE = {}


def _clean(text):
    return "\n".join(l for l in (text or "").splitlines() if not any(n in l for n in NOISE)).strip()


def _ssh_candidates(host):
    """cpu75 别名走校园 NAT(10.26.15.53:22)，该路径会间歇性 refused；
    回退到内网 172.16.12.75 + 显式私钥。可用 TL_SSH_ALIAS / TL_SSH_HOST / TL_SSH_KEY 覆盖。"""
    alias = os.environ.get("TL_SSH_ALIAS")
    if alias:
        return [["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", alias, "{cmd}"]]
    hostenv = os.environ.get("TL_SSH_HOST")
    key = os.environ.get("TL_SSH_KEY", os.path.expanduser("~/.ssh/id_ed25519_liangzhu_claw"))
    if hostenv:
        base = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
        if os.path.exists(key):
            base += ["-i", key, "-o", "StrictHostKeyChecking=accept-new",
                     "-o", "UserKnownHostsFile=/tmp/tl-known-hosts"]
        return [base + [hostenv, "{cmd}"]]
    cands = [["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, "{cmd}"]]
    if host in ("cpu75", "CPU75"):
        user = os.environ.get("TL_SSH_USER", "liangzhu")
        for ip in ("172.16.12.75", "10.13.13.2"):
            base = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=12"]
            if os.path.exists(key):
                base += ["-i", key, "-o", "StrictHostKeyChecking=accept-new",
                         "-o", "UserKnownHostsFile=/tmp/tl-known-hosts"]
            cands.append(base + [f"{user}@{ip}", "{cmd}"])
    return cands


_SSH_OKFILE = "/tmp/.tl-ssh-working-host"


def ssh(host, remote_cmd, *, timeout=60, strict=False):
    """ssh 到远端执行；自动回退并把可用候选**持久化**到 /tmp，避免每次进程都重试坏路径。"""
    key = host
    cands = _SSH_CACHE.get(key)
    if cands is None and os.path.exists(_SSH_OKFILE):
        try:
            with open(_SSH_OKFILE) as f:
                saved = json.load(f)
            if saved.get("host") == host:
                cands = [saved["argv"]]
        except Exception:  # noqa: BLE001
            cands = None
    if cands is None:
        cands = _ssh_candidates(host)
    last = (255, "")
    for cand in cands:
        argv = [remote_cmd if a == "{cmd}" else a for a in cand]
        rc, out, err = run(argv, timeout=timeout)
        text = _clean(out + "\n" + err)
        if rc == 0:
            _SSH_CACHE[key] = [cand]
            try:
                with open(_SSH_OKFILE, "w") as f:
                    json.dump({"host": host, "argv": cand}, f)
            except Exception:  # noqa: BLE001
                pass
            return rc, text
        last = (rc, text)
    if strict:
        raise RuntimeError(f"ssh {host} failed rc={last[0]}: {last[1]}")
    return last
