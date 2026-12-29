"""User-owned training instances, independent of physical node enrollment."""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import time
from uuid import UUID, NAMESPACE_URL, uuid5

from fastapi import APIRouter, Body, Depends, Header, Request, Response

from ..db import pool
from .errors import ApiError
from .user_keys import _require_user, find_user_key, key_digest

router = APIRouter(tags=["training instances"])
OFFLINE_MS = 180_000
_HEARTBEAT_PATH = re.compile(r"/api/v1/instances/([^/]+)/heartbeat$")
_RUN_PATH = re.compile(r"/api/v1/runs(?:/[^/]+/(?:batches|heartbeat|finish))?$")


def now_ms():
    return time.time_ns() // 1_000_000


def bearer(authorization):
    parts = (authorization or "").split()
    return parts[1] if len(parts) == 2 and parts[0].lower() == "bearer" else ""


def _text(payload, key, limit, required=False):
    value = payload.get(key)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > limit:
        raise ApiError("invalid_schema", f"invalid {key}", status=400)
    return value.strip()


def derive_token(api_key, registration_id, instance_id):
    # A retried request can recover the same server-issued token without storing any plaintext.
    message = f"trainlive-instance-v1:{registration_id}:{instance_id}".encode()
    return "tli_" + hmac.new(api_key.encode(), message, hashlib.sha256).hexdigest()


def principal(row):
    return {"node_id": row["instance_id"], "instance_id": row["instance_id"],
            "auth_kind": "instance", "username": row["username"], "key_id": row["key_id"], "enabled": True}


def guard_route(request, instance_id=None):
    path = request.url.path
    heartbeat = _HEARTBEAT_PATH.fullmatch(path)
    if heartbeat and request.method == "POST" and heartbeat[1] == instance_id:
        return
    if request.method == "GET" and path == "/api/v1/capabilities":
        return
    if request.method == "POST" and _RUN_PATH.fullmatch(path):
        return
    raise ApiError("forbidden", "credential cannot access this endpoint", status=403)


def authenticate(request, token):
    if not token.startswith("tli_"):
        return None
    with pool.connect() as conn, conn.cursor() as cur:
        row = cur.execute(
            """SELECT i.instance_id, i.key_id, k.username FROM training_instances i
               JOIN user_api_keys k ON k.key_id=i.key_id
               WHERE i.token_sha256=%s AND i.revoked_at_ms IS NULL AND i.archived_at_ms IS NULL AND k.enabled""",
            (key_digest(token),),
        ).fetchone()
        if not row:
            raise ApiError("unauthorized", "invalid or revoked instance token", status=401)
        guard_route(request, row["instance_id"])
        cur.execute("UPDATE training_instances SET last_seen_ms=%s WHERE instance_id=%s", (now_ms(), row["instance_id"]))
    return principal(row)


@router.post("/instances/register")
def register_instance(response: Response, payload: dict = Body(...), authorization: str | None = Header(default=None)):
    response.headers["Cache-Control"] = "no-store"
    api_key = bearer(authorization)
    key = find_user_key(api_key)
    if not key:
        raise ApiError("unauthorized", "a valid user API key is required", status=401)
    try:
        registration_id = str(UUID(_text(payload, "registration_id", 36, True)))
    except (ValueError, TypeError):
        raise ApiError("invalid_schema", "registration_id must be a UUID", status=400)
    hostname = _text(payload, "hostname", 255, True)
    os_user = _text(payload, "os_user", 128, True)
    arch = _text(payload, "architecture", 64, True)
    name = _text(payload, "display_name", 120) or hostname[:120]
    ip = _text(payload, "ip", 100)
    container = _text(payload, "container_id", 255)
    with pool.connect() as conn, conn.cursor() as cur:
        # Serialize retry registration and key revocation on the issuing key.
        active = cur.execute("SELECT key_id FROM user_api_keys WHERE key_id=%s AND enabled FOR UPDATE", (key["key_id"],)).fetchone()
        if not active:
            raise ApiError("unauthorized", "API key was revoked", status=401)
        row = cur.execute("SELECT instance_id, revoked_at_ms, archived_at_ms FROM training_instances WHERE key_id=%s AND registration_id=%s",
                          (key["key_id"], registration_id)).fetchone()
        if row:
            if row["revoked_at_ms"] is not None or row["archived_at_ms"] is not None:
                raise ApiError("forbidden", "instance registration was revoked", status=403)
            instance_id = row["instance_id"]
            token = derive_token(api_key, registration_id, instance_id)
            cur.execute("UPDATE training_instances SET last_seen_ms=%s WHERE instance_id=%s", (now_ms(), instance_id))
            response.status_code = 200
        else:
            instance_id = "i-" + secrets.token_hex(15)
            token = derive_token(api_key, registration_id, instance_id)
            now = now_ms()
            cur.execute("""INSERT INTO training_instances (instance_id, registration_id, key_id, token_sha256,
                        display_name, hostname, os_user, architecture, reported_ip, container_id, created_at_ms, last_seen_ms)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                        (instance_id, registration_id, key["key_id"], key_digest(token), name, hostname, os_user, arch, ip, container, now, now))
            response.status_code = 201
    return {"instance_id": instance_id, "token": token, "heartbeat_seconds": 30}


@router.post("/instances/{instance_id}/heartbeat")
def heartbeat(instance_id: str, request: Request, authorization: str | None = Header(default=None)):
    node = authenticate(request, bearer(authorization))
    if not node:
        raise ApiError("unauthorized", "instance token required", status=401)
    return {"ok": True, "instance_id": instance_id}


def _admin(username):
    return username in {item.strip() for item in os.environ.get("TRAINLIVE_INSTANCE_ADMINS", "").split(",") if item.strip()}


def instance_status(row, now):
    if row["archived_at_ms"] is not None:
        return "archived"
    if not row["key_enabled"] or row["revoked_at_ms"] is not None:
        return "revoked"
    return "online" if now - row["last_seen_ms"] < OFFLINE_MS else "offline"


@router.get("/user/instances")
def list_instances(include_archived: bool = False, username: str = Depends(_require_user)):
    with pool.connect() as conn, conn.cursor() as cur:
        rows = cur.execute("""SELECT i.instance_id,i.display_name,i.hostname,i.os_user,i.architecture,i.reported_ip,
                       i.container_id,i.created_at_ms,i.last_seen_ms,i.revoked_at_ms,i.archived_at_ms,
                       k.username,k.enabled AS key_enabled,k.label AS key_label,
                       COALESCE((SELECT jsonb_agg(jsonb_build_object('run_id', r.run_id, 'run_name', r.run_name,
                       'status', r.status, 'project', r.project) ORDER BY r.started_at_ms DESC)
                       FROM user_run_owners o JOIN runs r ON r.run_id=o.run_id WHERE o.instance_id=i.instance_id), '[]'::jsonb) AS runs
                       FROM training_instances i JOIN user_api_keys k ON i.key_id=k.key_id
                       WHERE (%s OR k.username=%s) AND (%s OR i.archived_at_ms IS NULL) ORDER BY i.last_seen_ms DESC""",
                       (_admin(username), username, include_archived)).fetchall()
    now = now_ms()
    return {"instances": [{**row, "status": instance_status(row, now)} for row in rows], "admin": _admin(username)}


def _require_action(x_tl_instance_action: str | None = Header(default=None)):
    if x_tl_instance_action != "1":
        raise ApiError("forbidden", "instance management requires the action header", status=403)


@router.patch("/user/instances/{instance_id}", dependencies=[Depends(_require_action)])
def rename(instance_id: str, payload: dict = Body(...), username: str = Depends(_require_user)):
    name = _text(payload, "display_name", 120, True)
    return _change(instance_id, username, "display_name=%s", (name,))


@router.post("/user/instances/{instance_id}/revoke", dependencies=[Depends(_require_action)])
def revoke(instance_id: str, username: str = Depends(_require_user)):
    return _change(instance_id, username, "revoked_at_ms=COALESCE(i.revoked_at_ms,%s)", (now_ms(),))


@router.delete("/user/instances/{instance_id}", dependencies=[Depends(_require_action)])
def archive(instance_id: str, username: str = Depends(_require_user)):
    now = now_ms()
    return _change(instance_id, username, "archived_at_ms=COALESCE(i.archived_at_ms,%s), revoked_at_ms=COALESCE(i.revoked_at_ms,%s)",
                   (now, now), archive_before=now-OFFLINE_MS)


def _change(instance_id, username, assignments, values, archive_before=None):
    with pool.connect() as conn, conn.cursor() as cur:
        row = cur.execute("""SELECT i.last_seen_ms,i.revoked_at_ms,i.archived_at_ms,k.enabled AS key_enabled
                           FROM training_instances i JOIN user_api_keys k ON k.key_id=i.key_id
                           WHERE i.instance_id=%s AND (%s OR k.username=%s) FOR UPDATE OF i""",
                          (instance_id, _admin(username), username)).fetchone()
        if not row:
            raise ApiError("not_found", "instance not found", status=404)
        if archive_before is not None and row["key_enabled"] and row["revoked_at_ms"] is None and row["last_seen_ms"] > archive_before:
            raise ApiError("conflict", "revoke or wait until the instance is offline before archiving", status=409)
        cur.execute(f"UPDATE training_instances i SET {assignments} WHERE instance_id=%s", (*values, instance_id))
    return {"ok": True, "instance_id": instance_id}


def scope_registration(node, record):
    client_id = record.get("client_run_id")
    if node.get("auth_kind") != "instance":
        if str(client_id or record.get("run_name") or "").startswith("instance:"):
            raise ApiError("forbidden", "instance run identifiers are reserved", status=403)
        return
    try:
        client_id = str(UUID(client_id))
    except (ValueError, TypeError, AttributeError):
        raise ApiError("invalid_schema", "instance client_run_id must be a UUID", status=400)
    record.update(client_run_id=f"instance:{node['instance_id']}:{client_id}",
                  nodes=[{"node_id": node["instance_id"], "role": "trainer"}])


def scope_batch(node, run_id, envelope, accepted):
    if node.get("auth_kind") != "instance":
        return
    if envelope["client"]["node_id"] != node["instance_id"] or any(item["type"] not in ("metrics", "run.heartbeat", "run.finish") for item in accepted):
        raise ApiError("forbidden", "instance can only upload its training metrics and status", status=403)
    namespace = uuid5(NAMESPACE_URL, f"instance:{node['instance_id']}:{run_id}")
    try:
        for field in ("batch_id", "session_id"):
            envelope[field] = str(uuid5(namespace, f"{field}:{UUID(envelope[field])}"))
    except (ValueError, AttributeError, TypeError):
        raise ApiError("invalid_schema", "invalid batch or session ID", status=400)
