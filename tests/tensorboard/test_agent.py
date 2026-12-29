import json
import os
import tempfile
import time
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from tensorboard.compat.proto.event_pb2 import Event
from tensorboard.compat.proto.summary_pb2 import Summary
from tensorboard.summary.writer.event_file_writer import EventFileWriter

from trainlive_tb_agent.agent import Agent, discover, run_id
from trainlive_tb_agent.config import Config, Source
from trainlive_tb_agent.protocol import TrainLiveError
from trainlive_tb_agent.state import open_state


class FakeTrainLive:
    def __init__(self):
        self.batches = {}
        self.registrations = []
        self.lose_ack = False
        self.attempts = []

    def capabilities(self):
        return {}

    def register(self, run):
        self.registrations.append(run["id"])
        return run["id"]

    def send(self, run_id, payload, seq_hi):
        batch = json.loads(payload)
        assert batch["seq_hi"] == seq_hi
        self.attempts.append(payload)
        self.batches.setdefault(batch["batch_id"], (run_id, batch))
        if self.lose_ack:
            self.lose_ack = False
            raise TrainLiveError("connection dropped after commit")
        return []


def write_event(writer, step, *tags):
    writer.add_event(Event(wall_time=time.time(), step=step,
                           summary=Summary(value=[Summary.Value(tag=tag, simple_value=step) for tag in tags])))
    writer.flush()


class AgentTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        home = Path(directory.name)
        self.source = Source("training", home / "logs", "test", 1, "all")
        self.source.root.mkdir()
        self.config = Config("https://trainlive.example", "node-a", home / "token", None,
                             home / "state.db", [self.source], 1, 4 * 1024 * 1024)
        self.api = FakeTrainLive()

    def test_multiple_runs_and_replay_after_lost_ack(self):
        for name in ("first", "second"):
            with closing(EventFileWriter(str(self.source.root / name / "rank0"))) as writer:
                write_event(writer, 1, "train/loss", "rollout/reward", "val/loss")
        self.api.lose_ack = True
        with open_state(self.config) as db:
            agent = Agent(self.config, db, self.api)
            agent.scan()
            agent.drain()
            self.assertEqual(db.execute("SELECT COUNT(*) FROM pending").fetchone()[0], 4)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM files").fetchone()[0], 2)

        with open_state(self.config) as db:
            agent = Agent(self.config, db, self.api)
            agent.scan()
            agent.drain()
            self.assertEqual(agent.queued_bytes(), 0)
            self.assertEqual(self.api.attempts[0], self.api.attempts[1])
            self.assertEqual(len(self.api.batches), 4)
            self.assertEqual(len(self.api.registrations), 2)
            records = [record for _, batch in self.api.batches.values() for record in batch["records"]]
            self.assertEqual({(item["stream"], item["seq"]) for item in records}, {("train", 1), ("val", 1)})
            self.assertEqual(sum("rollout/reward" in item["values"] for item in records), 2)
        second_node = replace(self.config, node_id="node-b", state=self.config.state.with_name("node-b.db"))
        with open_state(second_node) as db:
            agent = Agent(second_node, db, self.api)
            self.assertNotEqual(agent.backfill(self.source, Path("first")),
                                run_id(self.config, self.source, Path("first")))
        self.assertEqual(len(set(self.api.registrations)), 3)
        self.assertEqual(len(self.api.batches), 6)

    def test_partial_record_resumes_without_duplicate(self):
        with closing(EventFileWriter(str(self.source.root / "first"))) as writer:
            write_event(writer, 1, "train/loss")
            write_event(writer, 2, "train/loss")
        path = discover(self.source)[Path("first")][0]
        data = path.read_bytes()
        path.write_bytes(data[:-2])
        with open_state(self.config) as db:
            agent = Agent(self.config, db, self.api)
            agent.scan()
            agent.drain()
            self.assertEqual(len(self.api.batches), 1)
            with path.open("ab") as stream:
                stream.write(data[-2:])
            agent.scan()
            agent.drain()
            agent.scan()
            agent.drain()
            self.assertEqual([r["step"] for _, b in self.api.batches.values() for r in b["records"]], [1, 2])

    @unittest.skipUnless(os.environ.get("TRAINLIVE_REAL_EVENTS"), "point at a local mirror of the npu8 run")
    def test_real_npu8_run(self):
        root = Path(os.environ["TRAINLIVE_REAL_EVENTS"]).resolve()
        source = replace(self.source, root=root, run_depth=0)
        with open_state(replace(self.config, sources=[source])) as db:
            agent = Agent(self.config, db, self.api)
            self.assertIsNotNone(agent.backfill(source, Path(".")))
            points = {(r["step"], tag) for _, batch in self.api.batches.values()
                      for r in batch["records"] for tag in r["values"]}
            self.assertEqual(len(points), 13933)
            self.assertEqual(len({tag for _, tag in points}), 78)
            self.assertEqual({step for step, tag in points if tag == "train/loss"}, set(range(200)))
            count = len(self.api.batches)
            agent.backfill(source, Path("."))
            self.assertEqual(len(self.api.batches), count)


if __name__ == "__main__":
    unittest.main()
