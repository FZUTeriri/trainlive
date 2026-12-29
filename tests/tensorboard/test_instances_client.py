import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from trainlive_tb_agent.config import load_config
from trainlive_tb_agent.protocol import TrainLive, TrainLiveError
from trainlive_tb_agent.registration import enroll_config
from trainlive_tb_agent.state import open_state

INSTANCE = 'i-' + 'a' * 30
TOKEN = 'tli_' + 'b' * 64
KEY = 'tlk_test'
ENDPOINT = 'https://trainlive.example.com'


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / 'config.json'
        self.logdir = self.root / 'logs'

    def enroll(self, path=None):
        return enroll_config(path or self.path, ENDPOINT, None, self.logdir, 'project', 'all')

    @patch.dict(os.environ, {'TRAINLIVE_API_KEY': KEY})
    @patch('trainlive_tb_agent.registration.TrainLive')
    def test_registration_and_reuse_without_parent_key(self, api):
        api.return_value.request.return_value = {'instance_id': INSTANCE, 'token': TOKEN}
        first = self.enroll()
        self.assertEqual(first.instance_id, INSTANCE)
        self.assertEqual(first.token_file.read_text().strip(), TOKEN)
        self.assertNotIn(KEY, self.path.read_text())
        self.assertEqual(TrainLive(first).credential(), TOKEN)
        with patch.dict(os.environ, {'TRAINLIVE_API_KEY': 'tlk_other'}):
            self.assertEqual(self.enroll().instance_id, first.instance_id)
        self.assertEqual(api.return_value.request.call_count, 1)
        with open_state(first):
            pass

    @patch.dict(os.environ, {'TRAINLIVE_API_KEY': KEY})
    @patch('trainlive_tb_agent.registration.TrainLive')
    def test_retry_retains_registration_id_and_new_profile_creates_new_identity(self, api):
        api.return_value.request.side_effect = [TrainLiveError('lost response'), {'instance_id': INSTANCE, 'token': TOKEN},
                                               {'instance_id': 'i-' + 'c' * 30, 'token': TOKEN}]
        with self.assertRaises(TrainLiveError):
            self.enroll()
        self.assertFalse(self.path.exists())
        self.enroll()
        profile = self.enroll(self.root / 'other.json')
        ids = [json.loads(call.args[1])['registration_id'] for call in api.return_value.request.call_args_list]
        self.assertEqual(ids[0], ids[1])
        self.assertNotEqual(ids[1], ids[2])
        self.assertNotEqual(profile.state, load_config(self.path).state)
        self.assertNotEqual(profile.token_file, load_config(self.path).token_file)

    @patch.dict(os.environ, {}, clear=True)
    def test_legacy_token_and_api_key_file_capabilities(self):
        token_path = self.root / 'token'
        token_path.write_text('fixed-token')
        data = {'endpoint': ENDPOINT, 'node_id': 'npu6', 'token_file': 'token', 'state': 'state.sqlite3',
                'sources': [{'name': 'training', 'root': 'logs', 'project': 'p'}]}
        self.path.write_text(json.dumps(data))
        config = load_config(self.path)
        api = TrainLive(config)
        with patch.object(api, 'request', return_value={'node_id': 'npu6', 'schema_version': '1.0', 'features': ['metrics']}):
            api.capabilities()
        data.pop('token_file')
        data['api_key_file'] = 'token'
        token_path.write_text(KEY)
        self.path.write_text(json.dumps(data))
        api = TrainLive(load_config(self.path))
        with patch.object(api, 'request', return_value={'node_id': 'user-api:123', 'schema_version': '1.0', 'features': ['metrics']}):
            api.capabilities()

    @patch.dict(os.environ, {'TRAINLIVE_API_KEY': KEY})
    @patch('trainlive_tb_agent.registration.TrainLive')
    def test_heartbeat_has_own_endpoint(self, registration_api):
        registration_api.return_value.request.return_value = {'instance_id': INSTANCE, 'token': TOKEN}
        api = TrainLive(self.enroll())
        with patch.object(api, 'request', return_value={'ok': True, 'instance_id': INSTANCE}) as request:
            api.heartbeat()
            self.assertEqual(request.call_args.args[0], '/instances/' + INSTANCE + '/heartbeat')
        with patch.object(api, 'request', return_value={'ok': True, 'instance_id': 'other'}):
            with self.assertRaises(TrainLiveError):
                api.heartbeat()

    @patch.dict(os.environ, {'TRAINLIVE_API_KEY': KEY})
    @patch('trainlive_tb_agent.registration.TrainLive')
    def test_malformed_server_response_not_published(self, api):
        api.return_value.request.return_value = {'instance_id': '../invalid', 'token': TOKEN}
        with self.assertRaises(TrainLiveError):
            self.enroll()
        self.assertFalse(self.path.exists())


class InstallerTests(unittest.TestCase):
    def test_dynamic_installer_does_not_call_machine_broker_and_preserves_token(self):
        spec = importlib.util.spec_from_file_location('trainlive_installer', Path(__file__).resolve().parents[2] / 'client/tensorboard/install/install.py')
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            home, conf, bundle = (root / name for name in ('home', 'conf', 'bundle'))
            for path in (home, conf, bundle):
                path.mkdir()
            for name in ('linux-x86_64-cp312', 'manage.sh'):
                (bundle / name).write_text('')
            args = SimpleNamespace(config=bundle / 'setup.json', auto=None, dynamic=ENDPOINT, logdir=str(root / 'logs'),
                                   project='project', history='new', name='container', ca_file=None, systemd=False, no_start=True, profile=None)
            enroll_calls = []

            def run(command, **kwargs):
                if 'enroll' in command:
                    enroll_calls.append(command)
                    target = Path(command[command.index('--config') + 1])
                    (target.parent / 'config.instance.token').write_text(TOKEN)
                    target.write_text(json.dumps({'instance_id': INSTANCE, 'token_file': 'config.instance.token'}))
                return SimpleNamespace(returncode=0)

            with patch.object(installer, 'BUNDLE', bundle), patch.object(installer.platform, 'system', return_value='Linux'), \
                 patch.object(installer.platform, 'machine', return_value='x86_64'), patch.object(installer.sys, 'version_info', (3, 12, 0)), \
                 patch.object(installer, 'has_systemd', return_value=False), patch.object(installer, 'collector_pid', return_value=None), \
                 patch.object(installer, 'request_enrollment') as broker, patch.object(installer.subprocess, 'run', side_effect=run):
                try:
                    installer.install(args, home, conf)
                    installer.install(args, home, conf)
                except OSError as error:
                    if os.name == 'nt' and getattr(error, 'winerror', None) == 1314:
                        self.skipTest('Windows requires permission to create test symlinks')
                    raise
                broker.assert_not_called()
            self.assertEqual(len(enroll_calls), 1)
            self.assertEqual(load_config(conf / 'config.json').instance_id, INSTANCE)
            self.assertEqual((conf / 'node.token').read_text(), TOKEN)


if __name__ == '__main__':
    unittest.main()
