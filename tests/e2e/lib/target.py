"""被测目标解析：真实部署 vs 自建参照服务端（两者结论必须分开标注）。

环境变量：
  TL_BASE          默认 https://10.26.15.53:15001
  TL_MOCK=1        使用 verifier 自写的契约参照服务端（控制组，不作为产品结论）
  TL_NODE_TOKEN   上报用的 Bearer token（明文，绝不写入报告/日志）
  TL_NODE_TOKEN_FILE  从 0600 文件读 token
  TL_ADMIN_TOKEN  管理员 token（O3/O4/O6 用）
  TL_INSECURE=0    关闭证书校验豁免（默认豁免自签 CA）
"""
from __future__ import annotations

import os

DEFAULT_BASE = "https://10.26.15.53:15001"


def base():
    return os.environ.get("TL_BASE", DEFAULT_BASE).rstrip("/")


def use_mock():
    return os.environ.get("TL_MOCK", "").strip() in ("1", "true", "yes")


def target_label():
    return f"契约参照服务端(MOCK, 非产品结论) base={base()}" if use_mock() else f"真实部署 base={base()}"


def node_token():
    t = os.environ.get("TL_NODE_TOKEN")
    if t:
        return t.strip()
    p = os.environ.get("TL_NODE_TOKEN_FILE")
    if p and os.path.exists(p):
        with open(p) as f:
            return f.read().strip()
    return None


def admin_token():
    return (os.environ.get("TL_ADMIN_TOKEN") or "").strip() or None


def insecure():
    return os.environ.get("TL_INSECURE", "1").strip() not in ("0", "false", "no")


def node_id():
    return os.environ.get("TL_NODE", "e2e-verifier-node")
