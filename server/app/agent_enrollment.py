"""Machine enrollment and user credential scopes for TrainLive."""

import base64
import binascii
import hashlib
import json
import re
import secrets
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, UUID, uuid5

from fastapi import APIRouter, Body, Depends, Header, Request

from .api.errors import ApiError
from .db import pool

router = APIRouter(prefix='/api/v1/agent')
NODE = re.compile(r'[a-z0-9][a-z0-9-]{0,31}')
USERNAME = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}')
AGENT_PREFIX = 'tlu_'
WINDOW = 120


def deny(message='agent credential is not authorized', status=403):
    raise ApiError('agent_enrollment', message, status=status)


def openssl(*args, data=None):
    return subprocess.run(['openssl', *args], input=data, capture_output=True, timeout=4)


def valid_audience(value):
    try:
        url = urlsplit(value)
        url.port
    except ValueError:
        return False
    return url.scheme == 'https' and bool(url.hostname) and not any(
        (url.username, url.password, url.path, url.query, url.fragment))


def validate_claims(claims):
    fields = {'version', 'node_id', 'uid', 'username', 'issued_at', 'nonce', 'audience'}
    if not isinstance(claims, dict) or set(claims) != fields:
        deny('invalid enrollment request', 400)
    node, uid, username = claims['node_id'], claims['uid'], claims['username']
    nonce, issued_at = claims['nonce'], claims['issued_at']
    if (claims['version'] != 1 or not isinstance(node, str) or not NODE.fullmatch(node)
        or type(uid) is not int or not 1000 <= uid < 2**31 or uid == 65534
        or not isinstance(username, str) or not USERNAME.fullmatch(username)
        or not isinstance(claims['audience'], str) or len(claims['audience']) > 255
        or not isinstance(nonce, str) or not re.fullmatch(r'[0-9a-f]{32}', nonce)
        or type(issued_at) is not int or abs(time.time() - issued_at) > WINDOW):
        deny('invalid or expired enrollment request', 400)
    return node, uid, username, nonce


def signed_claims(claims, signature, public_key):
    if not isinstance(signature, str) or len(signature) != 88:
        return False
    try:
        signature_bytes = base64.b64decode(signature, validate=True)
    except binascii.Error:
        return False
    with TemporaryDirectory() as directory:
        root = Path(directory)
        key, message, sig = root / 'key', root / 'message', root / 'signature'
        key.write_text(public_key, encoding='ascii')
        message.write_bytes(json.dumps(claims, sort_keys=True, separators=(',', ':')).encode())
        sig.write_bytes(signature_bytes)
        return openssl('pkeyutl', '-verify', '-pubin', '-inkey', str(key), '-rawin',
                       '-in', str(message), '-sigfile', str(sig)).returncode == 0


def require_admin(x_tl_admin_token: str | None = Header(default=None)):
    from .api.deps import check_admin_token
    check_admin_token(x_tl_admin_token)


@router.post('/admin/machines', dependencies=[Depends(require_admin)])
def bind_machine(payload: dict = Body(...)):
    node, audience, public = (payload.get(key) for key in ('node_id', 'audience', 'public_key'))
    if not isinstance(node, str) or not NODE.fullmatch(node):
        deny('invalid node ID', 400)
    if (not isinstance(audience, str) or len(audience) > 255 or not valid_audience(audience)
        or not isinstance(public, str) or not public.isascii() or len(public) > 200):
        deny('HTTPS origin and an Ed25519 public key are required', 400)
    key = openssl('pkey', '-pubin', '-noout', '-text', data=public.encode())
    if key.returncode or not key.stdout.startswith(b'ED25519 Public-Key:'):
        deny('invalid Ed25519 public key', 400)
    with pool.connect() as con, con.cursor() as cur:
        if not cur.execute('SELECT 1 FROM nodes WHERE node_id=%s AND enabled', (node,)).fetchone():
            deny('the node must already exist and be enabled', 404)
        current = cur.execute('SELECT * FROM agent_machines WHERE node_id=%s', (node,)).fetchone()
        if current and (current['public_key'] != public or current['audience'] != audience) and payload.get('replace') is not True:
            deny('node already has a machine key; use explicit replacement', 409)
        cur.execute('''INSERT INTO agent_machines (node_id,public_key,audience) VALUES (%s,%s,%s)
                       ON CONFLICT (node_id) DO UPDATE SET public_key=EXCLUDED.public_key,
                           audience=EXCLUDED.audience,enabled=true''', (node, public, audience))
    return {'node_id': node, 'bound': True}


@router.post('/admin/users/{node_id}/{uid}', dependencies=[Depends(require_admin)])
def set_user_enabled(node_id: str, uid: int, payload: dict = Body(...)):
    enabled = payload.get('enabled')
    if type(enabled) is not bool:
        deny('enabled must be a boolean', 400)
    with pool.connect() as con, con.cursor() as cur:
        row = cur.execute('''UPDATE agent_users SET enabled=%s, token_sha256=%s
                           WHERE node_id=%s AND uid=%s RETURNING uid''',
                          (enabled, 'revoked:' + secrets.token_hex(32), node_id, uid)).fetchone()
        if not row:
            deny('user has not enrolled', 404)
    return {'node_id': node_id, 'uid': uid, 'enabled': enabled}


@router.post('/enroll')
def enroll(payload: dict = Body(...)):
    claims = payload.get('claims')
    node, uid, username, nonce = validate_claims(claims)
    with pool.connect() as con, con.cursor() as cur:
        machine = cur.execute('''SELECT m.public_key,m.audience FROM agent_machines m
                               JOIN nodes n USING(node_id) WHERE m.node_id=%s AND m.enabled AND n.enabled
                               FOR SHARE OF m, n''', (node,)).fetchone()
        if not machine or machine['audience'] != claims['audience'] or not signed_claims(
            claims, payload.get('signature'), machine['public_key']):
            deny('machine identity could not be verified')
        cur.execute("DELETE FROM agent_nonces WHERE issued_at < now() - interval '10 minutes'")
        if not cur.execute('''INSERT INTO agent_nonces (node_id,nonce) VALUES (%s,%s)
                              ON CONFLICT DO NOTHING RETURNING nonce''', (node, nonce)).fetchone():
            deny('enrollment request has already been used', 409)
        token = AGENT_PREFIX + secrets.token_urlsafe(32)
        project = f'{node}-{username}-{uid}'
        result = cur.execute('''INSERT INTO agent_users (node_id,uid,username,project,token_sha256)
             VALUES (%s,%s,%s,%s,%s) ON CONFLICT (node_id,uid) DO UPDATE
             SET token_sha256=EXCLUDED.token_sha256,issued_at=now()
             WHERE agent_users.enabled AND agent_users.username=EXCLUDED.username
             RETURNING project''', (node, uid, username, project, digest(token))).fetchone()
        if not result:
            deny('this user is disabled or the machine UID has changed owner')
    return {'node_id': node, 'username': username, 'uid': uid,
            'endpoint': machine['audience'], 'project': result['project'], 'token': token}


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def use_agent_token(request: Request, token: str):
    if not token.startswith(AGENT_PREFIX):
        return None
    route = request.scope.get('route')
    path = getattr(route, 'path', None)
    allowed = {('GET', '/api/v1/capabilities'), ('POST', '/api/v1/runs'),
               ('POST', '/api/v1/runs/{run_id}/batches')}
    if (request.method, path) not in allowed:
        deny()
    with pool.connect() as con, con.cursor() as cur:
        user = cur.execute('''SELECT n.*, u.uid AS agent_uid, u.project AS agent_project
            FROM agent_users u JOIN agent_machines m USING(node_id) JOIN nodes n USING(node_id)
            WHERE u.token_sha256=%s AND u.enabled AND m.enabled AND n.enabled''', (digest(token),)).fetchone()
    if not user:
        deny('invalid or revoked agent token', 401)
    return user


def scope_registration(node, record):
    if 'agent_uid' not in node:
        if str(record.get('client_run_id')).startswith('agent:'):
            deny('agent run identifiers are reserved')
        return
    try:
        key = str(UUID(record['client_run_id']))
    except (KeyError, TypeError, ValueError, AttributeError):
        deny('invalid agent client run ID', 400)
    record.update(client_run_id=f"agent:{node['node_id']}:{node['agent_uid']}:{key}",
                  project=node['agent_project'], nodes=[{'node_id': node['node_id'], 'role': 'trainer'}])


def save_owner(cur, run_id, node):
    if 'agent_uid' in node:
        cur.execute('''INSERT INTO agent_run_owners (run_id,node_id,uid) VALUES (%s,%s,%s)
                    ON CONFLICT (run_id) DO NOTHING''', (run_id, node['node_id'], node['agent_uid']))
        require_owner(cur, run_id, node)


def require_owner(cur, run_id, node):
    if 'agent_uid' in node and not cur.execute('''SELECT 1 FROM agent_run_owners
            WHERE run_id=%s AND node_id=%s AND uid=%s''', (run_id, node['node_id'], node['agent_uid'])).fetchone():
        deny()


def scope_batch(node, run_id, envelope, accepted):
    if 'agent_uid' not in node:
        return
    if any(item.get('type') not in ('metrics', 'run.heartbeat', 'run.finish') for item in accepted):
        deny('agent tokens can only submit metrics and training status')
    if envelope['client']['node_id'] != node['node_id']:
        deny('batch node does not match the agent token')
    namespace = uuid5(NAMESPACE_URL, f"agent:{node['node_id']}:{node['agent_uid']}:{run_id}")
    try:
        for key in ('batch_id', 'session_id'):
            envelope[key] = str(uuid5(namespace, f'{key}:{UUID(envelope[key])}'))
    except (TypeError, ValueError, AttributeError):
        deny('invalid batch or session ID', 400)
