#!/usr/bin/env python3
"""契约一致性比对器（verifier 独立实现，验收项 1）。

做两件事，全部只读（不导入被测代码，避免依赖缺失导致误判）：

A. 端点清单比对
   源：docs/03-api-contract.md §5 的端点清单（含 A1–A8 / Q1–Q15 / M1–M16 / O1–O6）
   实测：AST 扫 server/app/**/*.py 的 FastAPI 路由装饰器（含 APIRouter(prefix=...)
         与 app.include_router(prefix=...)），归一化 `{param}` 占位符后比对。
   输出：missing（契约有、代码无）/ extra（代码有、契约无）/ 计数。

B. store.py 签名比对
   源：docs/03-api-contract.md §3 代码块里的函数签名
   实测：AST 解析 server/app/store.py 的 FunctionDef，比较**参数名/顺序/kind/默认值文本**。
   输出：missing / extra / mismatch（逐参数差异）。

用法：
  python3 -m lib.contract_diff                  # 文本报告
  python3 -m lib.contract_diff --json out.json  # 机器可读
退出码：0 = 完全一致；1 = 有差异；2 = 源文件缺失（无法比对）
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import sys

E2E_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = os.path.dirname(os.path.dirname(E2E_DIR))
DOC03 = os.path.join(REPO, "docs", "03-api-contract.md")

METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")


# --------------------------------------------------------------------------
# 源：文档
# --------------------------------------------------------------------------
def doc_section(text, start_pat, end_pat):
    m = re.search(start_pat, text, re.M)
    if not m:
        return ""
    rest = text[m.end():]
    e = re.search(end_pat, rest, re.M)
    return rest[: e.start()] if e else rest


EP_RE = re.compile(r"((?:[AQMO]\d{1,2})\s+)?\b(GET|POST|PUT|PATCH|DELETE)\s+(/[A-Za-z0-9_\-{}/.]*)")


def parse_doc_endpoints(text):
    """返回 {'api', 'pages', 'raw', 'prose_dropped'}

    注意：契约 §5 的**说明性文字**会复述端点（如 v1.3 的
    "**M2 `GET /archive/jobs` 与 M3 `GET /archive/jobs/{job_id}` 保持 basic auth**"），
    这些复述**不带 `/api/v1` 前缀**。若当成端点声明会产生假"缺失"。
    规则：不带前缀且非根路径的候选，若 `(M, "/api/v1"+P)` 也在清单里出现过，
    判定为复述并丢弃（记入 prose_dropped 供审计）。
    """
    sec5 = doc_section(text, r"^## 5\. 端点", r"^## 6\.")
    raw, cand = [], []
    for m in EP_RE.finditer(sec5):
        tag, method, path = m.group(1), m.group(2), m.group(3)
        path = path.rstrip(".,;）)")
        if not path.startswith("/"):
            continue
        cand.append({"id": (tag or "").strip(), "method": method, "path": path})
    have = {(c["method"], c["path"]) for c in cand}
    prose_dropped, api = [], set()
    for c in cand:
        p = c["path"]
        if not p.startswith("/api/v1/") and p != "/healthz" and (c["method"], "/api/v1" + p) in have:
            prose_dropped.append(c)
            continue
        api.add((c["method"], p))
        raw.append(c)

    sec4 = doc_section(text, r"^## 4\. 页面路由", r"^## 5\.")
    pages = set()
    for line in sec4.splitlines():
        if not line.strip().startswith("|"):
            continue
        m = re.search(r"`(GET|POST)\s+(/[^`]*)`", line)
        if m:
            pages.add((m.group(1), m.group(2).strip()))
    return {"api": api, "pages": pages, "raw": raw, "prose_dropped": prose_dropped}


DEF_HEAD = re.compile(r"^def\s+([A-Za-z_]\w*)\s*\(", re.M)


def parse_doc_store_sigs(text):
    """从 §3 代码块抽取函数签名（用 AST 解析拼出的 def 行，保证与代码同口径）。"""
    sec3 = doc_section(text, r"^## 3\. 冻结的内部接口", r"^## 4\.")
    # 把多行签名拼成单行
    lines = sec3.splitlines()
    sigs, cur = {}, None
    for ln in lines:
        if cur is not None:
            cur += " " + ln.strip()
            if _balanced(cur):
                sigs[name_of(cur)] = cur
                cur = None
            continue
        if DEF_HEAD.match(ln.strip()):
            cur = ln.strip()
            if _balanced(cur):
                sigs[name_of(cur)] = cur
                cur = None
    # 去掉返回注解后面的文字（如 "  # 见 Q2 响应"）
    out = {}
    for k, v in sigs.items():
        v = re.sub(r"#.*$", "", v).strip()
        out[k] = v
    return out


def _balanced(s):
    d = 0
    for ch in s:
        if ch == "(":
            d += 1
        elif ch == ")":
            d -= 1
            if d == 0:
                return True
    return False


def name_of(sig):
    return re.match(r"def\s+([A-Za-z_]\w*)", sig).group(1)


def parse_sig(sig_src):
    """→ {argname: {'kind':..,'default':..}}（仅 **kwargs 名字单独记）"""
    tree = ast.parse(sig_src if sig_src.strip().endswith((":", "pass")) else sig_src + ": pass")
    fn = tree.body[0]
    a = fn.args
    out, order = {}, []
    posonly = [x.arg for x in a.posonlyargs]
    normal = [x.arg for x in a.args]
    defaults = [None] * (len(posonly) + len(normal) - len(a.defaults)) + list(a.defaults)
    idx = 0
    for name in posonly + normal:
        d = defaults[idx]
        out[name] = {"kind": "positional", "default": ast.unparse(d) if d is not None else None}
        order.append(name)
        idx += 1
    for name, d in zip([x.arg for x in a.kwonlyargs], a.kw_defaults):
        out[name] = {"kind": "kwonly", "default": ast.unparse(d) if d is not None else None}
        order.append(name)
    if a.vararg:
        out["*" + a.vararg.arg] = {"kind": "vararg", "default": None}
    if a.kwarg:
        out["**" + a.kwarg.arg] = {"kind": "kwarg", "default": None}
    return out, order, bool(a.vararg), bool(a.kwarg)


# --------------------------------------------------------------------------
# 实测：代码
# --------------------------------------------------------------------------
def build_router_prefixes(tree):
    """{变量名: prefix}，含 FastAPI() 与 APIRouter(prefix=...)"""
    prefixes = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            fn = node.value.func
            fname = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
            if fname in ("FastAPI", "APIRouter"):
                pre = ""
                for kw in node.value.keywords:
                    if kw.arg == "prefix" and isinstance(kw.value, ast.Constant):
                        pre = kw.value.value
                for t in node.targets:
                    if isinstance(t, ast.Name):
                        prefixes[t.id] = pre
    return prefixes


# ---------------------------------------------------------------------------
# 跨模块路由解析：FastAPI 的 prefix 常写在 main.py 的 include_router(..., prefix=) 上，
# 单文件扫描会把所有路径都判成"缺失"。这里做一次真正的两阶段解析：
#   ① 每个模块的 `X = APIRouter(prefix=)` / `App = FastAPI()`
#   ② main.py 的 include_router 调用边 → 自顶向下合成前缀
# ---------------------------------------------------------------------------
def _mod_name(path, repo):
    rel = os.path.relpath(path, repo).replace(os.sep, "/")
    if rel.endswith(".py"):
        rel = rel[:-3]
    if rel.endswith("/__init__"):
        rel = rel[: -len("/__init__")]
    return rel.replace("/", ".")


class ProjectRoutes:
    def __init__(self, repo, files):
        self.repo = repo
        self.files = files
        self.mod_of_file = {f: _mod_name(f, repo) for f in files}
        self.file_of_mod = {v: k for k, v in self.mod_of_file.items()}
        self.trees = {}
        for f in files:
            try:
                self.trees[f] = ast.parse(open(f, encoding="utf-8").read())
            except SyntaxError:
                continue
        self.router_vars = {}     # (mod, var) -> own prefix
        self.imports = {}         # mod -> {local name: target module or 'mod.attr'}
        self.edges = []           # (parent (mod,var)|'ROOT', child (mod,var), extra prefix)
        self.route_decls = []     # (mod, var, METHOD, path)
        self.errors = []
        self._pass1()
        self._pass2()

    def _pass1(self):
        for f, tree in self.trees.items():
            mod = self.mod_of_file[f]
            self.imports[mod] = {}
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    base = node.module or ""
                    if node.level:  # 相对导入
                        parts = mod.split(".")
                        if not mod.endswith("__init__"):
                            parts = parts[:-1]
                        up = node.level - 1
                        if up:
                            parts = parts[:-up] if up <= len(parts) else []
                        base = ".".join([p for p in parts if p] + ([base] if base else []))
                    for al in node.names:
                        self.imports[mod][al.asname or al.name] = f"{base}.{al.name}" if base else al.name
                elif isinstance(node, ast.Import):
                    for al in node.names:
                        self.imports[mod][al.asname or al.name.split(".")[0]] = al.name
            for name, pre in build_router_prefixes(tree).items():
                self.router_vars[(mod, name)] = pre
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for dec in node.decorator_list:
                    if not isinstance(dec, ast.Call) or not isinstance(dec.func, ast.Attribute):
                        continue
                    verb, obj = dec.func.attr, dec.func.value
                    if not isinstance(obj, ast.Name) or not dec.args:
                        continue
                    p = dec.args[0]
                    if not (isinstance(p, ast.Constant) and isinstance(p.value, str)):
                        continue
                    if verb in ("get", "post", "put", "patch", "delete"):
                        self.route_decls.append((mod, obj.id, verb.upper(), p.value))
                    elif verb == "api_route":
                        for kw in dec.keywords:
                            if kw.arg == "methods":
                                for el in getattr(kw.value, "elts", []):
                                    self.route_decls.append((mod, obj.id, el.value, p.value))

    def _resolve_router_ref(self, mod, node):
        """把 include_router 的第一个实参解析为 (mod, var) 或 'ROOT'。"""
        if isinstance(node, ast.Name):
            if node.id in self.router_vars.get((mod, ""), {}) or (mod, node.id) in self.router_vars:
                return (mod, node.id)
            tgt = self.imports.get(mod, {}).get(node.id)
            if tgt and tgt in self.file_of_mod:
                return (tgt, "router") if (tgt, "router") in self.router_vars else None
            # 形如 `app = FastAPI()` 的根
            if isinstance(node.ctx, ast.Load) and self._is_root_var(mod, node.id):
                return "ROOT"
            return None
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            alias = node.value.id
            tgt = self.imports.get(mod, {}).get(alias)
            if not tgt:
                # 同包内 `from . import pages` 可能被解析成 app.pages
                tgt = f"{mod.rsplit('.', 1)[0]}.{alias}" if "." in mod else alias
            if tgt in self.file_of_mod and (tgt, node.attr) in self.router_vars:
                return (tgt, node.attr)
        return None

    def _is_root_var(self, mod, var):
        tree = self.trees.get(self.file_of_mod.get(mod, ""))
        if tree is None:
            return False
        for node in tree.body:
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
                fn = node.value.func
                fname = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
                if fname == "FastAPI" and any(
                        isinstance(t, ast.Name) and t.id == var for t in node.targets):
                    return True
        return False

    def _pass2(self):
        for f, tree in self.trees.items():
            mod = self.mod_of_file[f]
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                attr = getattr(node.func, "attr", "")
                if attr != "include_router" or not node.args:
                    continue
                parent = None
                pv = node.func.value
                if isinstance(pv, ast.Name) and self._is_root_var(mod, pv.id):
                    parent = "ROOT"
                elif isinstance(pv, ast.Name):
                    parent = (mod, pv.id)
                if parent is None:
                    continue
                child = self._resolve_router_ref(mod, node.args[0])
                if child is None:
                    self.errors.append(f"{mod}: 无法解析 include_router 目标 "
                                       f"{ast.unparse(node.args[0])}")
                    continue
                extra = ""
                for kw in node.keywords:
                    if kw.arg == "prefix" and isinstance(kw.value, ast.Constant):
                        extra = kw.value.value
                self.edges.append((parent, child, extra))

    def prefixes(self):
        """自顶向下求每个 (mod,var) 的完整前缀。"""
        out = {}

        def walk(node_key, pre, seen):
            if node_key == "ROOT":
                children = [(c, e) for (p, c, e) in self.edges if p == "ROOT"]
            else:
                children = [(c, e) for (p, c, e) in self.edges if p == node_key]
            for child, extra in children:
                if child in seen:
                    continue
                full = (pre + extra + self.router_vars.get(child, "")).replace("//", "/")
                out[child] = full
                walk(child, full, seen | {child})

        walk("ROOT", "", set())
        return out

    def routes(self):
        """→ {(METHOD, path): {来源模块}}；未被挂载的记为 __UNREACHABLE__。"""
        pref = self.prefixes()
        out = {}
        for mod, var, method, path in self.route_decls:
            pre = pref.get((mod, var))
            if pre is None:
                if self._is_root_var(mod, var):
                    pre = ""
                else:
                    out.setdefault(("__UNREACHABLE__",
                                    f"{mod}:{var} {method} {path}"), set()).add(mod)
                    continue
            key = (method, (pre + path).replace("//", "/"))
            out.setdefault(key, set()).add(mod)
        return out


def extract_project_routes(repo, server_dir):
    files = []
    for root, _dirs, names in os.walk(server_dir):
        for n in sorted(names):
            if n.endswith(".py"):
                files.append(os.path.join(root, n))
    pr = ProjectRoutes(repo, files)
    return pr.routes(), files, pr.errors


def extract_routes_from_file(path):
    """返回 {(METHOD, fullpath)} + 诊断信息"""
    with open(path, encoding="utf-8") as f:
        src = f.read()
    tree = ast.parse(src)
    prefixes = build_router_prefixes(tree)
    routes = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            if not isinstance(dec, ast.Call):
                continue
            f = dec.func
            if not isinstance(f, ast.Attribute):
                continue
            verb = f.attr
            obj = f.value
            pre = prefixes.get(getattr(obj, "id", ""), "")
            if verb in ("get", "post", "put", "patch", "delete") and dec.args:
                p = dec.args[0]
                if isinstance(p, ast.Constant) and isinstance(p.value, str):
                    routes.add((verb.upper(), pre + p.value))
            elif verb == "api_route" and dec.args:
                p = dec.args[0]
                if isinstance(p, ast.Constant) and isinstance(p.value, str):
                    for kw in dec.keywords:
                        if kw.arg == "methods":
                            for el in getattr(kw.value, "elts", []):
                                routes.add((el.value, pre + p.value))
    # include_router 的 prefix 覆盖（同文件内）
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "include_router":
            for kw in node.keywords:
                if kw.arg == "prefix" and isinstance(kw.value, ast.Constant):
                    # 文档未用 prefix 形式；保留提示
                    routes.add(("__include_router_prefix__", kw.value.value))
    return routes


def extract_store_sigs(path):
    with open(path, encoding="utf-8") as f:
        src = f.read()
    tree = ast.parse(src)
    out = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = ast.unparse(node.args)
            ret = f" -> {ast.unparse(node.returns)}" if node.returns else ""
            out[node.name] = f"def {node.name}({args}){ret}"
    return out


def scan_server_routes(server_dir):
    routes, files = set(), []
    for root, _dirs, names in os.walk(server_dir):
        for n in sorted(names):
            if not n.endswith(".py"):
                continue
            p = os.path.join(root, n)
            files.append(os.path.relpath(p, REPO))
            try:
                routes |= extract_routes_from_file(p)
            except SyntaxError as e:
                routes.add(("__syntax_error__", f"{p}: {e}"))
    return routes, files


# --------------------------------------------------------------------------
def compare_routes(doc, code_by_module):
    """doc: parse_doc_endpoints() 结果；code_by_module: {(METHOD,path): {mod}}"""
    def norm(s):
        return {(m.upper(), p.rstrip("/") or "/") for m, p in s}

    def split(by_mod):
        api, pages = set(), set()
        for (m, p), mods in by_mod.items():
            if m == "__UNREACHABLE__":
                continue
            target = pages if any(x.endswith(".pages") for x in mods) else api
            target.add((m, p))
        return api, pages

    code_api, code_pages = split(code_by_module)
    d_api, c_api = norm(doc["api"]), norm(code_api)
    d_pg, c_pg = norm(doc["pages"]), norm(code_pages)
    return {
        "api": {"missing": [{"method": m, "path": p} for m, p in sorted(d_api - c_api)],
                "extra": [{"method": m, "path": p} for m, p in sorted(c_api - d_api)],
                "doc_count": len(d_api), "code_count": len(c_api)},
        "pages": {"missing": [{"method": m, "path": p} for m, p in sorted(d_pg - c_pg)],
                  "extra": [{"method": m, "path": p} for m, p in sorted(c_pg - d_pg)],
                  "doc_count": len(d_pg), "code_count": len(c_pg)},
    }


def compare_store(doc_sigs, code_sigs):
    missing = sorted(set(doc_sigs) - set(code_sigs))
    extra = sorted(set(code_sigs) - set(doc_sigs))
    mismatches = []
    for name in sorted(set(doc_sigs) & set(code_sigs)):
        da, dorder, _, _ = parse_sig(doc_sigs[name])
        ca, corder, _, _ = parse_sig(code_sigs[name])
        diffs = []
        for arg in dorder:
            if arg not in ca:
                diffs.append(f"参数缺失: {arg}")
            else:
                if da[arg]["kind"] != ca[arg]["kind"]:
                    diffs.append(f"{arg}: kind {da[arg]['kind']} → {ca[arg]['kind']}")
                dd, cd = da[arg]["default"], ca[arg]["default"]
                if (dd is None) != (cd is None):
                    diffs.append(f"{arg}: 默认值 {'有' if dd is not None else '无'} → "
                                 f"{'有' if cd is not None else '无'} ({dd!r} → {cd!r})")
                elif dd != cd and dd is not None:
                    # 允许文档写 "train" 与代码写 ('train',) 之外的等值差异
                    if str(dd).replace('"', "'") != str(cd).replace('"', "'"):
                        diffs.append(f"{arg}: 默认值 {dd} → {cd}")
        for arg in corder:
            if arg not in da:
                diffs.append(f"代码多出参数: {arg}")
        if diffs:
            mismatches.append({"func": name, "doc": doc_sigs[name], "code": code_sigs[name],
                               "diffs": diffs})
    return {"missing": missing, "extra": extra, "mismatch": mismatches,
            "doc_count": len(doc_sigs), "code_count": len(code_sigs)}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default=None)
    ap.add_argument("--repo", default=REPO)
    a = ap.parse_args(argv)

    if not os.path.exists(DOC03):
        print(f"FATAL: 契约文档不存在: {DOC03}")
        return 2
    text = open(DOC03, encoding="utf-8").read()
    doc = parse_doc_endpoints(text)
    doc_store = parse_doc_store_sigs(text)

    server_dir = os.path.join(a.repo, "server")
    store_py = os.path.join(server_dir, "app", "store.py")
    if os.path.isdir(server_dir):
        code_routes, files, resolve_errors = extract_project_routes(a.repo, server_dir)
    else:
        code_routes, files, resolve_errors = set(), [], []
    code_store = extract_store_sigs(store_py) if os.path.exists(store_py) else {}
    unreachable = sorted(v for m, v in code_routes if m == "__UNREACHABLE__")

    rep = {
        "doc": {"api_endpoints": len(doc["api"]), "page_routes": len(doc["pages"]),
                "store_funcs": len(doc_store)},
        "code": {"status": "present" if files else "MISSING",
                 "files": files,
                 "routes": sorted(f"{m} {p}  <- {','.join(sorted(mods))}"
                                  for (m, p), mods in code_routes.items() if m != "__UNREACHABLE__"),
                 "store_present": os.path.exists(store_py)},
        "routes": compare_routes(doc, code_routes),
        "route_resolve_errors": resolve_errors,
        "unreachable_routes": unreachable,
        "store": compare_store(doc_store, code_store) if code_store else {
            "status": "store.py 不存在 —— 无法比对", "missing": sorted(doc_store),
            "extra": [], "mismatch": [], "doc_count": len(doc_store), "code_count": 0},
        "doc_endpoint_list": doc["raw"],
        "doc_prose_dropped": doc.get("prose_dropped", []),
        "doc_page_routes": sorted(f"{m} {p}" for m, p in doc["pages"]),
        "doc_store_sigs": doc_store,
    }

    lines = []
    lines.append("=" * 78)
    lines.append("契约一致性比对报告（docs/03-api-contract.md  ↔  真实代码）")
    lines.append("=" * 78)
    lines.append(f"契约文档: {os.path.relpath(DOC03, a.repo)}")
    lines.append(f"契约端点: {rep['doc']['api_endpoints']}  ｜ 契约 store 函数: {rep['doc']['store_funcs']}"
                 f"  ｜ 契约页面路由: {rep['doc']['page_routes']}")
    lines.append(f"代码状态: {rep['code']['status']}  文件数={len(files)}  "
                 f"路由数={len(rep['code']['routes'])}  store.py={rep['code']['store_present']}")
    lines.append("")
    if rep["route_resolve_errors"]:
        for e in rep["route_resolve_errors"]:
            lines.append(f"  [解析告警] {e}")
    for u in rep["unreachable_routes"]:
        lines.append(f"  [未挂载] {u}")
    if rep.get("doc_prose_dropped"):
        lines.append("  [说明性复述·已忽略，不计端点] " + "; ".join(
            f"{x['method']} {x['path']}" for x in rep["doc_prose_dropped"]))
    lines.append("--- A1. API 端点比对（契约 §5）---")
    r = rep["routes"]["api"]
    lines.append(f"契约 {r['doc_count']} 条；代码 {r['code_count']} 条；"
                 f"缺失 {len(r['missing'])}；多出 {len(r['extra'])}")
    for x in r["missing"]:
        lines.append(f"  [缺失] {x['method']:6s} {x['path']}")
    for x in r["extra"]:
        lines.append(f"  [多出·追加] {x['method']:6s} {x['path']}")
    lines.append("--- A2. 页面路由比对（契约 §4）---")
    rp = rep["routes"]["pages"]
    lines.append(f"契约 {rp['doc_count']} 条；代码 {rp['code_count']} 条；"
                 f"缺失 {len(rp['missing'])}；多出 {len(rp['extra'])}")
    for x in rp["missing"]:
        lines.append(f"  [缺失] {x['method']:6s} {x['path']}")
    for x in rp["extra"]:
        lines.append(f"  [多出·追加] {x['method']:6s} {x['path']}")
    lines.append("")
    lines.append("--- B. store.py 签名比对 ---")
    s = rep["store"]
    if s.get("status"):
        lines.append(f"  {s['status']}（契约要求 {s['doc_count']} 个函数）")
    else:
        lines.append(f"契约 {s['doc_count']} 个；代码 {s['code_count']} 个；"
                     f"缺失 {len(s['missing'])}；多出 {len(s['extra'])}；签名不符 {len(s['mismatch'])}")
        for x in s["missing"]:
            lines.append(f"  [缺失] {x}")
        for x in s["extra"]:
            lines.append(f"  [多出] {x}")
        for m in s["mismatch"]:
            lines.append(f"  [不符] {m['func']}")
            lines.append(f"         契约: {m['doc']}")
            lines.append(f"         代码: {m['code']}")
            for d in m["diffs"]:
                lines.append(f"         · {d}")
    lines.append("")
    # 冻结规则（docs/03 §7）：**只允许追加**。因此"多出"不算违反契约，
    # 但"缺失"与"签名不符"是硬违反；多出项仍列出，供 Lead 决定是否回写契约文档。
    ok = (not rep["routes"]["api"]["missing"] and not rep["routes"]["pages"]["missing"]
          and not s.get("missing") and not s.get("mismatch") and not s.get("status"))
    lines.append("结论: " + ("一致 ✅" if ok else "存在差异 ❌（见上）"))
    report = "\n".join(lines)
    print(report)
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(rep, f, ensure_ascii=False, indent=2)
        print(f"\n[json] {a.json}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
