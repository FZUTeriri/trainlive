"""User-scoped API keys and session endpoints.

UI authentication remains nginx Basic Auth. Training uploads use a separate ``tlk_``
key that is tied to the username which created it and can be revoked independently.
"""
from __future__ import annotations

import hashlib
import secrets
import time
import uuid

from fastapi import APIRouter, Body, Depends, Header, Response

from ..db import pool
from .errors import ApiError

router = APIRouter(tags=["session"])


def _now_ms() -> int:
    return int(time.time() * 1000)


def _current_user(x_tl_user: str | None = Header(default=None)) -> str | None:
    return x_tl_user


def _require_user(x_tl_user: str | None = Depends(_current_user)) -> str:
    username = (x_tl_user or "").strip()
    if not username:
        raise ApiError("unauthorized", "网页登录认证已失效", status=401)
    return username


def key_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def find_user_key(token: str) -> dict | None:
    if not token.startswith("tlk_"):
        return None
    with pool.connect() as conn, conn.cursor() as cur:
        row = cur.execute(
            "SELECT key_id, username, label, enabled FROM user_api_keys "
            "WHERE token_sha256 = %s AND enabled",
            (key_digest(token),),
        ).fetchone()
        if row:
            cur.execute(
                "UPDATE user_api_keys SET last_used_at_ms = %s WHERE key_id = %s",
                (_now_ms(), row["key_id"]),
            )
        return row


def user_key_node(key: dict) -> dict:
    return {
        "node_id": f"user-api:{key['key_id']}",
        "auth_kind": "user_api_key",
        "username": key["username"],
        "key_id": key["key_id"],
        "enabled": True,
    }


def is_user_principal(node: dict) -> bool:
    return node.get("auth_kind") in ("user_api_key", "instance")


def save_run_owner(cur, *, run_id: str, node: dict) -> None:
    if not is_user_principal(node):
        return
    cur.execute(
        """INSERT INTO user_run_owners (run_id, username, key_id, instance_id)
           VALUES (%s, %s, %s, %s) ON CONFLICT (run_id) DO NOTHING""",
        (run_id, node["username"], node["key_id"], node.get("instance_id")),
    )
    require_run_owner(cur, run_id=run_id, node=node)


def require_run_owner(cur, *, run_id: str, node: dict) -> None:
    row = cur.execute(
        "SELECT username, key_id, instance_id FROM user_run_owners WHERE run_id = %s",
        (run_id,),
    ).fetchone()
    if not is_user_principal(node):
        if not row:
            return
    elif row and row["username"] == node["username"] and row["instance_id"] == node.get("instance_id"):
        return
    raise ApiError("forbidden_run", "当前上传凭据无权访问此训练任务", status=403)


def guard_registration(cur, record, node):
    # Match both candidate lookups in upsert_run_register and serialize new claims.
    project = record.get("project") or "default"
    client_id = record.get("client_run_id") or record.get("run_name")
    if not client_id:
        return
    cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (client_id,))
    row = cur.execute("SELECT run_id FROM runs WHERE project=%s AND client_run_id=%s", (project, client_id)).fetchone()
    if row is None:
        row = cur.execute("SELECT run_id FROM runs WHERE client_run_id=%s AND provisional ORDER BY created_at_ms LIMIT 1", (client_id,)).fetchone()
    if row:
        require_run_owner(cur, run_id=row["run_id"], node=node)


def require_key_action(x_tl_key_action: str | None = Header(default=None)) -> None:
    if x_tl_key_action != "1":
        raise ApiError("forbidden", "缺少账户操作确认头", status=403)


@router.get("/session")
def session(response: Response, username: str = Depends(_require_user)) -> dict:
    response.headers["Cache-Control"] = "no-store"
    return {"authenticated": True, "username": username}


@router.get("/user/api-keys")
def list_keys(username: str = Depends(_require_user)) -> dict:
    with pool.connect() as conn, conn.cursor() as cur:
        rows = cur.execute(
            """SELECT key_id, label, enabled, issued_at_ms, last_used_at_ms
               FROM user_api_keys WHERE username = %s ORDER BY issued_at_ms DESC""",
            (username,),
        ).fetchall()
    return {"keys": [
        {"key_id": r["key_id"], "label": r["label"], "enabled": r["enabled"],
         "issued_at_ms": r["issued_at_ms"], "last_used_at_ms": r["last_used_at_ms"]}
        for r in rows
    ]}


@router.post("/user/api-keys", dependencies=[Depends(require_key_action)])
def create_key(response: Response, payload: dict = Body(default={}), username: str = Depends(_require_user)) -> dict:
    response.headers["Cache-Control"] = "no-store"
    label = str(payload.get("label") or "training-container").strip()[:120]
    if not label:
        raise ApiError("invalid_schema", "label 不能为空", status=400)
    key_id = uuid.uuid4().hex
    token = "tlk_" + secrets.token_urlsafe(32)
    now = _now_ms()
    with pool.connect() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO user_api_keys
               (key_id, username, label, token_sha256, enabled, issued_at_ms)
               VALUES (%s, %s, %s, %s, TRUE, %s)""",
            (key_id, username, label, key_digest(token), now),
        )
    return {"key_id": key_id, "label": label, "token": token, "issued_at_ms": now}


@router.delete("/user/api-keys/{key_id}", dependencies=[Depends(require_key_action)])
def revoke_key(key_id: str, username: str = Depends(_require_user)) -> dict:
    with pool.connect() as conn, conn.cursor() as cur:
        row = cur.execute(
            """UPDATE user_api_keys SET enabled = FALSE
               WHERE key_id = %s AND username = %s RETURNING key_id""",
            (key_id, username),
        ).fetchone()
    if not row:
        raise ApiError("not_found", "API key 不存在或不属于当前用户", status=404)
    return {"ok": True, "key_id": key_id, "enabled": False}
