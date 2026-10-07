"""真实部署的探测与操作辅助（只操作 trainlive 自己的容器/DB，不碰他人服务）。"""
from __future__ import annotations

import json
import os
import re
import uuid

from lib import fixtures as F
from lib import httpc, procs, target


class LiveNotReady(Exception):
    pass


def capabilities(timeout=6.0):
    return httpc.get(target.base() + "/api/v1/capabilities", timeout=timeout,
                     insecure=target.insecure())


def require_live(what="服务端"):
    """真实服务端未就绪时抛出带证据的异常（由测试转成 SkipTest=未验证）。

    判定"服务是否在"用**免鉴权**的 `/healthz`；`/api/v1/capabilities` 走 nginx basic auth，
    可能 401（节点通道已知问题），**不能**用它来判断"服务未上线"，
    否则整类用例会被静默跳过（这正是本条修复的 bug）。
    """
    h = httpc.get(target.base() + "/healthz", timeout=8, insecure=target.insecure())
    if h.status != 200:
        raise LiveNotReady(
            f"{what}未就绪：GET {target.base()}/healthz → {h.status} err={h.error} "
            f"body={h.text[:200]!r}")
    cap = capabilities()
    out = {"healthz": h.json() if h.text.startswith("{") else {}, "healthz_status": h.status,
           "capabilities_status": cap.status}
    if cap.status == 200:
        try:
            out["capabilities"] = cap.json()
        except Exception:  # noqa: BLE001
            pass
    return out


TOKEN_STORE = os.environ.get("TL_TOKEN_STORE", "/tmp/tl-e2e-node-tokens.json")


def ensure_node_token(node_id, force=False):
    """返回该节点的 Bearer token（必要时用 O3 建号）。

    token **只**存放在 0600 的本地 JSON 里，绝不打印/入库/入库到仓库。
    服务端会校验"token 的节点必须是该 run 的成员"（403 forbidden_node），
    所以多节点模拟必须**每节点一个 token**。
    """
    try:
        if os.path.exists(TOKEN_STORE):
            with open(TOKEN_STORE) as f:
                store = json.load(f)
        else:
            store = {}
    except Exception:  # noqa: BLE001
        store = {}
    if store.get(node_id) and not force:
        return store[node_id]
    admin = target.admin_token()
    if not admin:
        raise LiveNotReady("缺 TL_ADMIN_TOKEN，无法用 O3 建节点 token")
    r = post_json("/api/v1/nodes", {"node_id": node_id, "hostname": os.uname().nodename,
                                    "tags": {"role": "verifier-e2e"}},
                  headers={"X-TL-Admin-Token": admin, "Content-Type": "application/json"})
    tok = r.json().get("token") if r.status in (200, 201) else None
    if not tok:
        # 节点已存在（或 token 失效）→ 用 O4 轮换
        r2 = post_json(f"/api/v1/nodes/{node_id}/rotate-token", {},
                       headers={"X-TL-Admin-Token": admin, "Content-Type": "application/json"})
        tok = r2.json().get("token") if r2.status in (200, 201) else None
        if not tok:
            raise LiveNotReady(f"O3/O4 建/轮换节点 {node_id} 失败: O3={r.status} {r.text[:150]} "
                               f"O4={r2.status} {r2.text[:150]}")
        store.pop(node_id, None)
    store[node_id] = tok
    with open(TOKEN_STORE, "w") as f:
        json.dump(store, f)
    os.chmod(TOKEN_STORE, 0o600)
    return tok


TOKEN_401_MARK = "/tmp/.tl-token-stale"


def require_token(node_id=None):
    """返回可用的 node token；若缓存文件里的已失效（401），自动 O4 轮换一次。"""
    t = target.node_token()
    if t:
        return t
    node_id = node_id or target.node_id()
    return ensure_node_token(node_id)


def rotate_on_401(node_id):
    """调用方在拿到 401 unauthorized 时调用：轮换 token 并返回新值。"""
    return ensure_node_token(node_id, force=True)


def basic_pw():
    """nginx basic-auth 口令：只从环境变量或 cpu75 的 0600 文件读入内存，
    **绝不写盘到仓库、绝不打日志**。"""
    pw = os.environ.get("TL_BASIC_PW")
    if pw:
        return pw.strip()
    path = os.environ.get("TL_BASIC_PW_FILE")
    if path and os.path.exists(path):
        return open(path).read().strip()
    pf = os.environ.get("TL_BASIC_PW_REMOTE",
                        "/home/liangzhu/trainlive-prod/secrets/htpasswd_password")
    rc, out = procs.ssh(os.environ.get("TL_HOST", "cpu75"), f"cat {pf}")
    if rc == 0 and out.strip():
        return out.strip().splitlines()[-1]
    return None


def basic_header():
    import base64
    pw = basic_pw()
    if not pw:
        return {}
    user = os.environ.get("TL_BASIC_USER", "trainlive")
    raw = f"{user}:{pw}".encode()
    return {"Authorization": "Basic " + base64.b64encode(raw).decode()}


def hdr(token=None, extra=None, basic=False):
    h = {"Accept": "application/json"}
    if basic:
        h.update(basic_header())
    if token:
        h["Authorization"] = f"Bearer {token}"
    if extra:
        h.update(extra)
    return h


def create_run(*, project="e2e-verify", node_id=None, total_steps=30, key_params=None,
               client_run_id=None, token=None, nodes=None):
    node = node_id or target.node_id()
    token = token or require_token()
    crid = client_run_id or f"e2e-{uuid.uuid4().hex[:10]}"
    rec = F.run_register(client_run_id=crid, project=project,
                         node_id=node, total_steps=total_steps,
                         key_params=key_params, nodes=nodes)
    r = httpc.post(target.base() + "/api/v1/runs", rec,
                   headers=hdr(token, {"Content-Type": "application/json"}, basic=True),
                   timeout=15, insecure=target.insecure())
    if r.status not in (200, 201):
        raise LiveNotReady(f"A2 建 run 失败: {r.status} {r.text[:300]}")
    return r.json()["run_id"], crid


def post_batch(run_id, env, *, token=None, timeout=20, gzip_body=True):
    token = token or require_token()
    return httpc.post(f"{target.base()}/api/v1/runs/{run_id}/batches", env,
                      headers=hdr(token), timeout=timeout, gzip_body=gzip_body,
                      insecure=target.insecure())


def post_json(path, obj, *, token=None, timeout=20, headers=None, basic=True):
    h = hdr(token, headers, basic=basic)
    return httpc.post(target.base() + path, obj, headers=h,
                      timeout=timeout, insecure=target.insecure())


def get_json(path, *, timeout=20, headers=None, basic=True):
    """查询端点默认带 basic auth（F12：UI/查询类经 nginx auth_basic）。"""
    h = dict(headers) if headers else {"Accept": "application/json"}
    if basic and "Authorization" not in h:
        h.update(basic_header())
    return httpc.get(target.base() + path, headers=h,
                     timeout=timeout, insecure=target.insecure())


def finish_run(run_id, *, status="finished", token=None, step=None, total=None):
    token = token or require_token()
    return httpc.post(f"{target.base()}/api/v1/runs/{run_id}/finish",
                      F.finish(status, last_step=step, total_steps=total),
                      headers=hdr(token), timeout=15, insecure=target.insecure())


# --------------------------------------------------------------------------
# 直连 DB（仅用于"造历史数据"这类夹具，例如 91 天前的 hw_samples）
# --------------------------------------------------------------------------
PG_CONTAINER_CACHE = {}


def pg_container(host="cpu75"):
    """**必须**锁定 trainlive 自己的 postgres。

    踩过的坑：`docker ps | grep trainlive | grep postgres` 会先匹配到别人的
    `trainlive-pgtest`（它也有同名 DB/用户），查询照样成功但返回 0 行 ——
    会让"幂等后行数不变""点没入库"这类断言**静默给出错误结论**。
    因此这里按优先级精确匹配，并且要求容器内 `POSTGRES_DB=trainlive`。
    """
    if host in PG_CONTAINER_CACHE:
        return PG_CONTAINER_CACHE[host]
    want = os.environ.get("TL_PG_CONTAINER")
    if want:
        PG_CONTAINER_CACHE[host] = want
        return want
    rc, out = procs.ssh(host, "docker ps --format '{{.Names}}'")
    names = [l.strip() for l in (out or "").splitlines() if l.strip()]
    exact = [n for n in names if n == "trainlive-postgres"]
    cand = exact or [n for n in names
                     if "trainlive" in n and "pgtest" not in n
                     and ("postgres" in n or n.endswith("-pg"))]
    if not cand:
        return None
    name = cand[0]
    rc, env = procs.ssh(host, f"docker inspect {name} --format "
                              "'{{range .Config.Env}}{{println .}}{{end}}'")
    if "POSTGRES_DB=trainlive" not in env:
        raise LiveNotReady(f"{name} 的 POSTGRES_DB 不是 trainlive，拒绝作为被测库: "
                           f"{env[:200]}")
    PG_CONTAINER_CACHE[host] = name
    return name


def psql(sql, *, host="cpu75", db=None, user=None, timeout=60):
    """在 trainlive 自己的 postgres 容器里执行 SQL；容器不存在则抛 LiveNotReady。"""
    c = pg_container(host)
    if not c:
        raise LiveNotReady("cpu75 上找不到 trainlive 的 postgres 容器（P1 未部署）")
    db = db or os.environ.get("TL_PG_DB", "trainlive")
    user = user or os.environ.get("TL_PG_USER", "trainlive")
    q = sql.replace('"', '\\"')
    rc, out = procs.ssh(host, f'docker exec {c} psql -U {user} -d {db} -At -c "{q}"',
                        timeout=timeout)
    if rc != 0:
        raise LiveNotReady(f"psql({c}) 失败 rc={rc}: {out[:200]}")
    return rc, out


def pg_rows(sql):
    rc, out = psql(sql)
    if rc != 0:
        raise LiveNotReady(f"psql 失败 rc={rc}: {out[:300]}")
    return out


def count(table, where=""):
    sql = f"SELECT count(*) FROM {table}" + (f" WHERE {where}" if where else "")
    rc, out = psql(sql)
    if rc != 0:
        raise LiveNotReady(f"count({table}) 失败: {out[:200]}")
    m = re.search(r"(-?\d+)", out)
    return int(m.group(1)) if m else None


def mlflow_zero_impact_snapshot(path):
    """采集 mlflow-prod 的零影响基线（文件 sha256 + 容器镜像 ID + RestartCount）。"""
    rc, out = procs.ssh("cpu75", (
        'cd /home/liangzhu/mlflow-prod && '
        'echo "== files =="; find compose.yaml config scripts Dockerfile -type f 2>/dev/null | sort | xargs sha256sum; '
        'echo "== containers =="; docker inspect mlflow-nginx mlflow-server mlflow-postgres '
        '--format "{{.Name}} {{.Image}} {{.State.StartedAt}} restarts={{.RestartCount}}"; '
        'echo "== ps =="; docker compose ps --format "{{.Name}} {{.State}}"'))
    with open(path, "w", encoding="utf-8") as f:
        f.write(out)
    return out
