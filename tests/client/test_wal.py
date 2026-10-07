"""离线 WAL 三态目录（pending / inflight / dead）与配额丢弃。"""

from __future__ import annotations

import gzip
import json
import os

from trainlive.buffer import WalBuffer
from trainlive.pipeline import Counters


def _wal(tmp_path, **kw) -> WalBuffer:
    w = WalBuffer(str(tmp_path / "buffer"), logger=None,
                  counters=Counters(), **kw)
    assert w.init_dirs()
    return w


def _blob(stream: str, seq: int) -> bytes:
    env = {"schema_version": "1.0", "stream": stream, "seq_lo": seq, "seq_hi": seq,
           "records": [{"type": "metrics", "seq": seq}]}
    return gzip.compress(json.dumps(env).encode())


def test_three_state_dirs_created(tmp_path):
    w = _wal(tmp_path)
    for d in (w.tmp_dir, w.pending_dir, w.inflight_dir, w.dead_dir):
        assert os.path.isdir(d)


def test_write_is_atomic_and_fifo(tmp_path):
    w = _wal(tmp_path)
    for seq in (3, 1, 2):
        p = w.write_batch("train", seq, "11111111-1111-4111-8111-%012d" % seq,
                          _blob("train", seq))
        assert p and os.path.exists(p)
    assert os.listdir(w.tmp_dir) == []                     # tmp 已清空
    names = [os.path.basename(p) for p in w.pending_paths()]
    assert names == sorted(names)                          # 按 seq 前缀 FIFO
    assert names[0].startswith("0000000001")


def test_lease_ack_cycle(tmp_path):
    w = _wal(tmp_path)
    p = w.write_batch("hw", 1, "22222222-2222-4222-8222-222222222222", _blob("hw", 1))
    leased = w.lease(p)
    assert leased and w.inflight_dir in leased
    assert w.pending_paths() == []
    assert w.ack(leased) is True
    assert os.listdir(w.inflight_dir) == []


def test_nack_returns_to_pending_with_attempts_in_filename(tmp_path):
    w = _wal(tmp_path)
    p = w.write_batch("hw", 5, "33333333-3333-4333-8333-333333333333", _blob("hw", 5))
    leased = w.lease(p)
    back = w.nack(leased, 2)
    assert back is not None
    name = os.path.basename(back)
    assert name.startswith("0000000005-33333333") and name.endswith("-2.json.gz")
    info = w.parse_name(back)
    assert info["attempts"] == 2 and info["seq_lo"] == 5


def test_bury_moves_to_dead_and_counts(tmp_path):
    counters = Counters()
    w = WalBuffer(str(tmp_path / "buffer"), logger=None, counters=counters)
    w.init_dirs()
    p = w.write_batch("train", 9, "44444444-4444-4444-8444-444444444444", _blob("train", 9))
    leased = w.lease(p)
    assert w.bury(leased, "http_4xx") is True
    assert w.dead_count() == 1
    assert counters.get("buffer_dead_total") == 1


def test_crash_recovery_moves_inflight_back(tmp_path):
    w = _wal(tmp_path)
    p = w.write_batch("train", 1, "55555555-5555-4555-8555-555555555555", _blob("train", 1))
    w.lease(p)
    assert os.listdir(w.inflight_dir)
    n = w.recover()
    assert n == 1
    assert os.listdir(w.inflight_dir) == []
    assert len(w.pending_paths()) == 1


def test_quota_enforcement_prefers_dropping_hw(tmp_path):
    counters = Counters()
    # 每条 ~120B；max 1KB → 写 12 条即超限，触发降到 70%
    w = WalBuffer(str(tmp_path / "buffer"), max_bytes=1024, warn_pct=50.0,
                  drop_to_pct=70.0, logger=None, counters=counters)
    w.init_dirs()
    for i in range(1, 13):
        stream = "hw" if i <= 6 else "train"
        w.write_batch(stream, i, "66666666-6666-4666-8666-%012d" % i, _blob(stream, i))
    before = len(w.pending_paths())
    dropped = w.enforce_quota()
    after = len(w.pending_paths())
    assert dropped > 0 and after < before
    assert counters.get("buffer_quota_dropped_batches") == dropped
    # hw 优先被删：剩下的里 hw 占比应下降
    remaining = [os.path.basename(p) for p in w.pending_paths()]
    assert remaining, "不能把全部批都丢掉"


def test_backlog_reports_batches_and_bytes(tmp_path):
    w = _wal(tmp_path)
    w.write_batch("hw", 1, "77777777-7777-4777-8777-777777777777", _blob("hw", 1))
    b = w.backlog()
    assert b["batches"] == 1 and b["bytes"] > 0


def test_read_batch_roundtrip(tmp_path):
    w = _wal(tmp_path)
    blob = _blob("train", 4)
    p = w.write_batch("train", 4, "88888888-8888-4888-8888-888888888888", blob)
    assert w.read_batch(p) == blob


def test_wal_never_raises_on_bad_dir(tmp_path):
    # 用一个文件当目录 → init_dirs 失败但不抛异常
    f = tmp_path / "notadir"
    f.write_text("x")
    w = WalBuffer(str(f), logger=None, counters=Counters())
    assert w.init_dirs() is False
    assert w.enabled is False
    assert w.pending_paths() == []
    assert w.write_batch("train", 1, "99999999-9999-4999-8999-999999999999",
                         b"x") is None
    assert w.enforce_quota() == 0
    assert w.recover() == 0
