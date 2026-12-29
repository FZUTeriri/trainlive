from unittest.mock import patch

from fastapi.testclient import TestClient

from app.api import deps
from app.main import app


def test_native_session_account_and_logout(fake_store):
    client = TestClient(app)
    assert client.get('/account').status_code == 401
    response = client.get('/account', headers={'X-TL-User': 'alice'})
    assert response.status_code == 200
    assert '<strong>alice</strong>' in response.text
    assert client.get('/api/v1/session', headers={'X-TL-User': 'alice'}).json()['username'] == 'alice'
    assert client.post('/api/v1/user/api-keys', headers={'X-TL-User': 'alice'}, json={}).status_code == 403
    response = client.get('/logout')
    assert response.status_code == 200
    assert 'www-authenticate' not in response.headers
    assert response.headers['clear-site-data'] == '"cookies"'


def test_user_key_authentication_uses_training_scope():
    client = TestClient(app)
    with patch.object(deps, 'find_user_key', return_value={'key_id': 'my-key', 'username': 'alice'}), \
         patch.object(deps.Q, 'find_node_by_token', return_value=None):
        headers = {'Authorization': 'Bearer tlk_test'}
        response = client.get('/api/v1/capabilities', headers=headers)
        assert response.status_code == 200
        assert response.json()['node_id'] == 'user-api:my-key'
        assert client.post('/api/v1/nodes/npu1/progress', headers=headers, json={}).status_code == 401
        assert client.post('/api/v1/archive/lease', headers=headers, json={}).status_code == 401
        assert client.post('/api/v1/runs/by-client-id/test/batches', headers=headers, json={}).status_code == 401
