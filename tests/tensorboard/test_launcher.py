import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from test_agent import FakeTrainLive
from trainlive_tb_agent.agent import Agent
from trainlive_tb_agent.config import load_config
from trainlive_tb_agent.state import open_state


WRITER = """
import os, time
from tensorboard.compat.proto.event_pb2 import Event
from tensorboard.compat.proto.summary_pb2 import Summary
from tensorboard.summary.writer.event_file_writer import EventFileWriter
writer = EventFileWriter(os.environ['TRAINLIVE_TB_LOGDIR'])
for step in range(140):
    writer.add_event(Event(wall_time=time.time(), step=step,
        summary=Summary(value=[Summary.Value(tag='train/loss', simple_value=step)])))
writer.close()
"""


class LauncherTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config_path = Path(tmp.name) / 'config.json'
        self.config_path.write_text(json.dumps({
            'endpoint': 'https://localhost', 'token_file': 'unused', 'node_id': 'test', 'state': 'state.db',
            'sources': [{'name': 'train', 'root': 'logs', 'project': 'test', 'history': 'new'}],
        }), encoding='utf-8')
        self.config = load_config(self.config_path)

    def command(self, name, code):
        return [sys.executable, '-m', 'trainlive_tb_agent.cli', '--config', str(self.config_path),
                'launch', '--source', 'train', '--run', name, '--heartbeat-seconds', '1', '--',
                sys.executable, '-c', code]

    def test_launch_and_finish_through_shared_state(self):
        with open_state(self.config):
            self.assertEqual(subprocess.run(self.command('success', WRITER), timeout=30).returncode, 0)
            self.assertEqual(subprocess.run(self.command('failure', 'import sys; sys.exit(7)'), timeout=30).returncode, 7)

        api = FakeTrainLive()
        api.lose_ack = True
        with open_state(self.config) as db:
            agent = Agent(self.config, db, api)
            agent.scan()
            self.assertEqual(db.execute('SELECT queued FROM launches WHERE status=?', ('finished',)).fetchone()[0], 0)
            agent.drain()
        with open_state(self.config) as db:
            agent = Agent(self.config, db, api)
            agent.scan()
            agent.drain()
            self.assertEqual(agent.queued_bytes(), 0)
        records = {}
        for key, batch in api.batches.values():
            records.setdefault(key, []).extend(batch['records'])
        success = next(items for items in records.values() if items[-1]['status'] == 'finished')
        failure = next(items for items in records.values() if items[-1]['status'] == 'failed')
        self.assertEqual(success[0]['type'], 'run.heartbeat')
        self.assertEqual(success[-1]['type'], 'run.finish')
        self.assertEqual([r['step'] for r in success if r['type'] == 'metrics'], list(range(140)))
        self.assertEqual(failure[-1]['exit_code'], 7)
        self.assertEqual(api.attempts[0], api.attempts[1])

    @unittest.skipUnless(os.name == 'posix', 'process-group signal forwarding requires POSIX')
    def test_sigterm_records_cancellation(self):
        child = subprocess.Popen(self.command('cancelled', 'import time; time.sleep(60)'))
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                with open_state(self.config) as db:
                    if db.execute("SELECT seq FROM streams WHERE stream='run' AND seq >= 2").fetchone():
                        break
                time.sleep(0.1)
            else:
                self.fail('launcher did not heartbeat while command was running')
            child.send_signal(signal.SIGTERM)
            self.assertEqual(child.wait(timeout=10), 143)
            with open_state(self.config) as db:
                self.assertEqual(tuple(db.execute('SELECT status,exit_code FROM launches').fetchone()), ('aborted', 143))
        finally:
            if child.poll() is None:
                child.terminate()
                child.wait(timeout=10)
