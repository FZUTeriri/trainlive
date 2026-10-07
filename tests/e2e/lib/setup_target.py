#!/usr/bin/env python3
"""为 verifier 的 e2e 造一个独立节点与一次性 token（O3）。

**token 只写入 0600 文件，绝不 print。** 输出仅含节点名与文件路径。
用法：python3 tests/e2e/lib/setup_target.py [node_id]
"""
from __future__ import annotations
import os, stat, sys
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
from lib import live, target  # noqa: E402


def main():
    node = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("TL_NODE", "e2e-verifier-node")
    tok = live.basic_pw()
    if not tok:
        print("FAIL: 读不到 basic-auth 口令（TL_BASIC_PW / TL_BASIC_PW_FILE / cpu75 secrets）")
        return 2
    admin = target.admin_token()
    if not admin:
        print("FAIL: 需要 TL_ADMIN_TOKEN（cpu75 secrets/admin_token）")
        return 2
    r = live.post_json("/api/v1/nodes", {"node_id": node, "hostname": os.uname().nodename,
                                         "tags": {"role": "verifier-e2e"}},
                       headers={"X-TL-Admin-Token": admin, "Content-Type": "application/json"})
    if r.status not in (200, 201):
        print(f"FAIL: O3 → {r.status} {r.text[:300]}")
        return 1
    j = r.json()
    token = j.get("token")
    if not token:
        print(f"FAIL: O3 未返回 token（可能节点已存在）: {list(j)}")
        return 1
    p = os.environ.get("TL_NODE_TOKEN_FILE", "/tmp/tl-e2e-node-token")
    with open(p, "w") as f:
        f.write(token)
    os.chmod(p, stat.S_IRUSR | stat.S_IWUSR)
    print(f"OK node_id={j.get('node_id')} token_file={p} (0600, 内容不打印)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
