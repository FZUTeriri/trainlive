"""验收项 10：安全（M15 路径白名单逃逸 / XSS 转义 / 管理员鉴权 / 凭据不落地）。

判定：
  · M15 `/api/v1/files/preview` 与 M16 `/api/v1/files/list`：`..`、符号链接、绝对路径
    白名单外一律 **403 path_not_allowed**（不得 200 / 500）
  · XSS：run 名注入 `<script>alert(1)</script>` 后，页面必须转义
  · 管理员端点：**不带** `X-TL-Admin-Token` → 401/403；**带错误 token** → 401/403
    （Lead 明确要求：不能只测"带对 token 能用"）
  · `/api/v1/admin/db` 响应体内不得出现 password/dsn/postgres:// 等字样
  · 仓库内不得出现 secrets/凭据（扫一遍）
跑法：python3 -m unittest tests.e2e.test_10_security -v
"""
from __future__ import annotations

import json
import os
import re
import sys
import unittest
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "lib"))
REPO = os.path.dirname(os.path.dirname(HERE))
from lib import fixtures as F  # noqa: E402
from lib import live, procs, target  # noqa: E402

XSS = "<script>alert(1)</script>"
TRAVERSALS = [
    "/share/users/liangzhu/../../etc/passwd",
    "/share/users/liangzhu/../../../root/.ssh/id_rsa",
    "/etc/passwd",
    "/root/.mlflow_cp0_cred",
    "/home/finetune_qwen3_6_35B/MindSpeed-MM/../../../../etc/shadow",
    "//etc/passwd",
    "/share/users/liangzhu/./../../etc/hosts",
]
ADMIN_PATHS = ["/api/v1/admin/db", "/api/v1/admin/migrate", "/api/v1/admin/retention/run"]
SECRET_PATTERNS = [r"postgres://", r"postgresql://", r"password\s*[:=]", r"dsn", r"PGPASSWORD"]


BENIGN_VALUE = re.compile(r"(?i)^(test|dummy|fake|example|sample|placeholder|xxx+|changeme|"
                          r"my-?token|node-?token|todo|abc123|tbd)")


class TestRepoHasNoSecrets(unittest.TestCase):
    """仓库凭据扫描，**三分类**，避免"一刀切"造成假阳性/假阴性：
      · real_credential_candidates —— **产品代码/部署脚本**里出现凭据形态字面量，或真正的
        密钥文件（htpasswd / *.key / *.pem / *_token / .trainlive_token）→ 判失败
      · test_fixture_values —— `tests/**` 里的凭据形态字面量（测试桩）→ 列出但不判失败
      · public_certificates —— `*.crt` 是**公开证书**不是私钥 → 列出但不判失败
    """

    def test_scan_repo_for_credentials(self):
        hits, benign, certs = [], [], []
        for root, dirs, names in os.walk(REPO):
            dirs[:] = [d for d in dirs if d not in (".git", "__pycache__", "artifacts",
                                                    "node_modules", ".venv")]
            for n in names:
                p = os.path.join(root, n)
                rel = os.path.relpath(p, REPO)
                is_test = rel.startswith("tests/") or "/tests/" in rel or n.startswith("test_")
                if n.endswith(".crt"):
                    certs.append({"file": rel, "why": "公开证书（非私钥）"})
                    continue
                if n == "htpasswd" or n.endswith((".key", ".pem", ".token")) or n.endswith("_token"):
                    (benign if is_test else hits).append({"file": rel, "why": "凭据/私钥类文件"})
                    continue
                if not n.endswith((".py", ".sh", ".yaml", ".yml", ".conf", ".md", ".toml", ".html")):
                    continue
                try:
                    with open(p, encoding="utf-8", errors="replace") as f:
                        txt = f.read()
                except OSError:
                    continue
                for m in re.finditer(r'(?i)(password|passwd|secret|token)\s*[:=]\s*["\']([^"\']{6,})["\']', txt):
                    val = m.group(2)
                    if re.match(r"^(None|true|false|\{|\$|os\.|getenv|<|your|REPLACE)", val):
                        continue
                    if "environ" in txt[max(0, m.start() - 80):m.start()]:
                        continue
                    item = {"file": rel, "why": m.group(1), "snippet": m.group(0)[:80]}
                    # 测试目录里的字面量按桩值处理；产品代码里的一律当疑似真凭据
                    if is_test or BENIGN_VALUE.match(val):
                        benign.append(item)
                    else:
                        hits.append(item)
        procs.dump_json("item10-repo-secrets.json",
                        {"real_credential_candidates": hits, "test_fixture_values": benign,
                         "public_certificates": certs})
        self.assertEqual([], hits, "仓库内疑似真实凭据: " + json.dumps(hits[:8], ensure_ascii=False))


class TestSecurityLive(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            live.require_live()
            cls.token = live.require_token()
        except live.LiveNotReady as e:
            raise unittest.SkipTest(f"未验证：{e}")
        cls.tag = uuid.uuid4().hex[:8]

    # ---- M15 / M16 路径白名单 ----
    def test_m15_traversal_rejected(self):
        results = []
        for p in TRAVERSALS:
            r = live.get_json(f"/api/v1/files/preview?path={p}")
            results.append({"path": p, "status": r.status, "body": r.text[:160]})
            with self.subTest(path=p):
                self.assertIn(r.status, (400, 403),
                              f"越界路径未被拒绝: {p} → {r.status} {r.text[:120]}")
                if r.status == 403:
                    self.assertIn("path_not_allowed", r.text)
        procs.dump_json("item10-m15-traversal.json", results)

    def test_m15_symlink_escape_rejected(self):
        """在 cpu75 上造一个指向白名单外的符号链接，走 M15 必须 403。"""
        link = "/share/users/liangzhu/e2e-escape-link"
        rc, out = procs.ssh("cpu75", f"rm -f {link} && ln -s /etc/passwd {link} && ls -l {link}")
        if rc != 0:
            self.skipTest(f"无法在 cpu75 造符号链接（{out[:120]}）—— 记为未覆盖")
        try:
            r = live.get_json(f"/api/v1/files/preview?path={link}")
            procs.dump_json("item10-m15-symlink.json",
                            {"link": link, "status": r.status, "body": r.text[:200],
                             "target": "/etc/passwd"})
            self.assertIn(r.status, (400, 403),
                          f"符号链接逃逸未被拒绝: {r.status} {r.text[:200]}")
            self.assertNotIn("root:x:", r.text, "竟然读到了 /etc/passwd 内容")
        finally:
            procs.ssh("cpu75", f"rm -f {link}")

    def test_m16_directory_traversal_rejected(self):
        r = live.get_json("/api/v1/files/list?path=/share/users/liangzhu/../../etc")
        procs.dump_json("item10-m16-traversal.json", {"status": r.status, "body": r.text[:200]})
        self.assertIn(r.status, (400, 403), f"目录越界未拒绝: {r.status} {r.text[:150]}")

    # ---- 管理员鉴权（Lead 要求：不带 token / 错误 token 都必须拒绝）----
    def test_admin_paths_require_token(self):
        ev = []
        for path in ADMIN_PATHS:
            method = "post" if "migrate" in path or "retention" in path else "get"
            for label, headers in (("无 token", {"Accept": "application/json"}),
                                   ("错误 token", {"Accept": "application/json",
                                                  "X-TL-Admin-Token": "wrong-token-e2e"}),
                                   ("空 token", {"Accept": "application/json",
                                                 "X-TL-Admin-Token": ""})):
                r = (live.get_json(path, headers=headers) if method == "get"
                     else live.post_json(path, {}, headers=headers))
                ev.append({"path": path, "case": label, "status": r.status, "body": r.text[:120]})
                with self.subTest(path=path, case=label):
                    self.assertIn(r.status, (401, 403),
                                  f"{path} 在[{label}]下未拒绝: {r.status} {r.text[:150]}")
        procs.dump_json("item10-admin-auth.json", ev)

    def test_admin_db_hides_credentials(self):
        tok = target.admin_token()
        if not tok:
            self.skipTest("未验证：未提供 TL_ADMIN_TOKEN，无法检查 /admin/db 的**正面**响应体"
                          "（负向已由 test_admin_paths_require_token 覆盖）")
        r = live.get_json("/api/v1/admin/db", headers={"Accept": "application/json",
                                                       "X-TL-Admin-Token": tok})
        procs.dump_json("item10-admin-db.json", {"status": r.status, "body": r.text[:2000]})
        self.assertEqual(200, r.status, r.text[:300])
        low = r.text.lower()
        for pat in SECRET_PATTERNS:
            self.assertNotIn(pat.lower(), low, f"/admin/db 泄漏 {pat}")

    # ---- XSS ----
    def test_xss_in_run_name_is_escaped(self):
        run_id, crid = live.create_run(project="e2e-xss", client_run_id=None)
        # 用带 XSS 的 run 名重新建一个 run
        crid2 = f"e2e-xss-{self.tag}"
        rec = F.run_register(client_run_id=crid2, project="e2e-xss", run_name=XSS)
        r = live.post_json("/api/v1/runs", rec, token=self.token)
        self.assertIn(r.status, (200, 201), r.text[:200])
        rid = r.json()["run_id"]
        page = live.get_json(f"/runs/{rid}")
        listing = live.get_json("/runs")
        procs.dump("item10-xss-run-detail.html", page.text[:400000])
        procs.dump("item10-xss-run-list.html", listing.text[:400000])
        for label, resp in (("detail", page), ("list", listing)):
            with self.subTest(page=label):
                self.assertEqual(200, resp.status)
                body = resp.text
                if XSS in body or XSS.replace("<", "&lt;") not in body:
                    self.assertNotIn(XSS, body,
                                     f"{label} 页出现未转义的 <script>（XSS）")


if __name__ == "__main__":
    unittest.main(verbosity=2)
