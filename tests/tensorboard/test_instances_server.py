"""Unit tests for the FastAPI integration using the same cursor contract as TrainLive."""
import importlib.util
import os
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2] / 'server/app/api'
PACKAGE = 'trainlive_test_server'
for package in (PACKAGE, PACKAGE + '.api', PACKAGE + '.db'):
    module = types.ModuleType(package)
    module.__path__ = []
    sys.modules[package] = module


class ApiError(Exception):
    def __init__(self, code, message, status):
        self.code, self.message, self.status = code, message, status


errors = types.ModuleType(PACKAGE + '.api.errors')
errors.ApiError = ApiError
sys.modules[errors.__name__] = errors
pool = types.ModuleType(PACKAGE + '.db.pool')
sys.modules[pool.__name__] = pool


def load(name, path):
    spec = importlib.util.spec_from_file_location(PACKAGE + '.api.' + name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


keys = load('user_keys', ROOT / 'user_keys.py')
instances = load('instances', ROOT / 'instances.py')


class Cursor:
    def __init__(self):
        self.instances = {}
        self.owners = {}
        self.run_ids = {}
        self.enabled = {'key-a': True, 'key-b': True}
        self.users = {'key-a': 'alice', 'key-b': 'bob'}
        self.result = None

    def __enter__(self): return self
    def __exit__(self, *args): pass
    def cursor(self): return self
    def fetchone(self): return self.result
    def fetchall(self): return self.result

    def execute(self, sql, params):
        query = ' '.join(sql.split())
        self.result = None
        if query.startswith('SELECT key_id FROM user_api_keys'):
            self.result = {'key_id': params[0]} if self.enabled[params[0]] else None
        elif query.startswith('SELECT instance_id, revoked_at_ms'):
            self.result = next((r for r in self.instances.values() if (r['key_id'], r['registration_id']) == params), None)
        elif query.startswith('INSERT INTO training_instances'):
            fields = ('instance_id', 'registration_id', 'key_id', 'token_sha256', 'display_name', 'hostname', 'os_user', 'architecture', 'reported_ip', 'container_id', 'created_at_ms', 'last_seen_ms')
            row = dict(zip(fields, params))
            row.update(revoked_at_ms=None, archived_at_ms=None)
            self.instances[row['instance_id']] = row
        elif query.startswith('SELECT i.instance_id, i.key_id, k.username'):
            self.result = next((dict(r, username=self.users[r['key_id']]) for r in self.instances.values() if r['token_sha256'] == params[0] and not r['revoked_at_ms'] and not r['archived_at_ms'] and self.enabled[r['key_id']]), None)
        elif query.startswith('UPDATE training_instances SET last_seen_ms'):
            self.instances[params[1]]['last_seen_ms'] = params[0]
        elif query.startswith('SELECT i.instance_id,i.display_name'):
            admin, user, include_archived = params
            self.result = [dict({k: v for k, v in r.items() if k not in ('token_sha256', 'registration_id', 'key_id')}, username=self.users[r['key_id']], key_enabled=self.enabled[r['key_id']], key_label='test', runs=[])
                           for r in self.instances.values() if (admin or self.users[r['key_id']] == user) and (include_archived or not r['archived_at_ms'])]
        elif query.startswith('SELECT i.last_seen_ms'):
            i, admin, user = params
            r = self.instances.get(i)
            self.result = dict(r, key_enabled=self.enabled[r['key_id']]) if r and (admin or self.users[r['key_id']] == user) else None
        elif query.startswith('UPDATE training_instances i SET'):
            r = self.instances[params[-1]]
            if 'display_name=' in query: r['display_name'] = params[0]
            elif 'archived_at_ms=' in query: r['archived_at_ms'], r['revoked_at_ms'] = params[:2]
            else: r['revoked_at_ms'] = params[0]
        elif query.startswith('INSERT INTO user_run_owners'):
            self.owners.setdefault(params[0], dict(zip(('username', 'key_id', 'instance_id'), params[1:])))
        elif query.startswith('SELECT username, key_id, instance_id'):
            self.result = self.owners.get(params[0])
        elif query.startswith('SELECT pg_advisory_xact_lock'):
            pass
        elif query.startswith('SELECT run_id FROM runs WHERE project='):
            self.result = self.run_ids.get(params)
        elif query.startswith('SELECT run_id FROM runs WHERE client_run_id='):
            self.result = self.run_ids.get(('provisional', params[0]))
        else:
            raise AssertionError(query)
        return self


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.cursor = Cursor()
        pool.connect = lambda: self.cursor
        def find(token):
            key = {'tlk_alice': 'key-a', 'tlk_bob': 'key-b'}.get(token)
            return {'key_id': key, 'username': self.cursor.users[key]} if key and self.cursor.enabled[key] else None
        self.key_patch = patch.object(instances, 'find_user_key', side_effect=find)
        self.key_patch.start()
        self.addCleanup(self.key_patch.stop)
        app = FastAPI()
        @app.exception_handler(ApiError)
        def handle(request, error):
            return JSONResponse(status_code=error.status, content={'error': error.code})
        app.include_router(instances.router, prefix='/api/v1')
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.action = {'X-TL-Instance-Action': '1'}

    def register(self, key='alice', registration=None):
        return self.client.post('/api/v1/instances/register', headers={'Authorization': 'Bearer tlk_' + key}, json={
            'registration_id': registration or str(uuid4()), 'hostname': 'shared-host', 'os_user': 'worker', 'architecture': 'aarch64', 'node_id': 'npu6'})

    def heartbeat(self, instance, token=None):
        return self.client.post(f"/api/v1/instances/{instance['instance_id']}/heartbeat", headers={'Authorization': 'Bearer ' + (token or instance['token'])})

    def test_register_retry_and_independent_instances(self):
        registration = str(uuid4())
        first = self.register(registration=registration)
        retry = self.register(registration=registration)
        self.assertEqual((first.status_code, retry.status_code), (201, 200))
        self.assertEqual(first.json(), retry.json())
        same_user = self.register().json()
        other = self.register('bob', registration).json()
        self.assertEqual(len({first.json()['instance_id'], same_user['instance_id'], other['instance_id']}), 3)
        self.assertNotIn('npu6', self.cursor.instances)
        self.assertNotIn(first.json()['token'], str(self.cursor.instances))
        self.assertEqual(self.register('invalid').status_code, 401)

    def test_heartbeat_revocation_and_permissions(self):
        registration = str(uuid4())
        instance = self.register(registration=registration).json()
        other = self.register().json()
        ident = instance['instance_id']
        self.assertEqual(self.heartbeat(instance).status_code, 200)
        self.assertEqual(self.heartbeat(instance, other['token']).status_code, 403)
        self.assertEqual(self.client.post('/api/v1/user/instances/'+ident+'/revoke', headers={'X-TL-User': 'alice'}).status_code, 403)
        self.assertEqual(self.client.post('/api/v1/user/instances/'+ident+'/revoke', headers={'X-TL-User': 'bob', **self.action}).status_code, 404)
        self.assertEqual(self.client.post('/api/v1/user/instances/'+ident+'/revoke', headers={'X-TL-User': 'alice', **self.action}).status_code, 200)
        self.assertEqual(self.heartbeat(instance).status_code, 401)
        self.assertEqual(self.register(registration=registration).status_code, 403)
        self.assertEqual(self.heartbeat(other).status_code, 200)
        self.cursor.enabled['key-a'] = False
        self.assertEqual(self.heartbeat(other).status_code, 401)

    def test_list_rename_archive_and_admin(self):
        instance = self.register().json()
        self.register('bob')
        ident = instance['instance_id']
        def list_for(user, suffix=''):
            return self.client.get('/api/v1/user/instances'+suffix, headers={'X-TL-User': user}).json()['instances']
        self.assertEqual(len(list_for('alice')), 1)
        self.assertNotIn('token_sha256', list_for('alice')[0])
        with patch.dict(os.environ, {'TRAINLIVE_INSTANCE_ADMINS': 'operator'}):
            self.assertEqual(len(list_for('operator')), 2)
        headers = {'X-TL-User': 'alice', **self.action}
        path = '/api/v1/user/instances/'+ident
        self.assertEqual(self.client.patch(path, headers=headers, json={'display_name': 'updated'}).status_code, 200)
        self.assertEqual(list_for('alice')[0]['display_name'], 'updated')
        self.assertEqual(self.client.delete(path, headers=headers).status_code, 409)
        self.cursor.instances[ident]['last_seen_ms'] -= instances.OFFLINE_MS + 1
        self.assertEqual(list_for('alice')[0]['status'], 'offline')
        self.assertEqual(self.client.delete(path, headers=headers).status_code, 200)
        self.assertFalse(list_for('alice'))
        self.assertEqual(list_for('alice', '?include_archived=true')[0]['status'], 'archived')
        self.assertEqual(self.heartbeat(instance).status_code, 401)

    def test_run_scope_isolated_between_instances_and_legacy_tokens(self):
        one = self.register().json()
        two = self.register().json()
        def node(instance):
            return instances.principal({'instance_id': instance['instance_id'], 'username':'alice', 'key_id':'key-a'})
        first, second = node(one), node(two)
        raw_id = str(uuid4())
        record = {'client_run_id': raw_id, 'nodes': [{'node_id': 'npu6'}]}
        instances.scope_registration(first, record)
        self.assertEqual(record['nodes'][0]['node_id'], first['node_id'])
        another = {'client_run_id': raw_id}
        instances.scope_registration(second, another)
        self.assertNotEqual(record['client_run_id'], another['client_run_id'])
        with self.assertRaises(ApiError): instances.scope_registration({'node_id':'npu6'}, record)
        with self.assertRaises(ApiError):
            instances.scope_registration({'node_id':'npu6'}, {'client_run_id':'', 'run_name':record['client_run_id']})
        keys.save_run_owner(self.cursor, run_id='run', node=first)
        for denied in (second, {'auth_kind':'user_api_key', 'username':'alice'}, {'node_id':'npu6'}):
            with self.assertRaises(ApiError): keys.require_run_owner(self.cursor, run_id='run', node=denied)
        keys.require_run_owner(self.cursor, run_id='run', node=first)
        self.cursor.run_ids[('provisional', 'existing')] = {'run_id': 'run'}
        with self.assertRaises(ApiError):
            keys.guard_registration(self.cursor, {'project':'elsewhere', 'client_run_id':'existing'}, second)
        keys.guard_registration(self.cursor, {'project':'elsewhere', 'client_run_id':'existing'}, first)
        envelope = {'client': {'node_id': first['node_id']}, 'batch_id': str(uuid4()), 'session_id': str(uuid4())}
        with self.assertRaises(ApiError): instances.scope_batch(first, 'run', envelope, [{'type':'hw.sample'}])
        copy = dict(envelope)
        instances.scope_batch(first, 'run', envelope, [{'type':'metrics'}])
        instances.scope_batch(first, 'run', copy, [{'type':'metrics'}])
        self.assertEqual(envelope, copy)
        for path in ('/api/v1/archive/lease', '/api/v1/runs/by-client-id/abc/batches', '/api/v1/nodes/npu6/progress'):
            with self.assertRaises(ApiError): instances.guard_route(Request({'type':'http', 'path':path, 'method':'POST', 'headers':[]}), first['instance_id'])


if __name__ == '__main__':
    unittest.main()
