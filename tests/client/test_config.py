"""配置优先级、别名映射与未知键过滤（P0 CLI bug 的回归防线）。"""

from __future__ import annotations

import json
import os

import pytest

from trainlive.config import CLI_ALIASES, Config


def test_defaults():
    c = Config()
    assert c.server.startswith("https://")
    assert c.node_id is None
    assert c.hw_interval_s == 5.0          # T1（v1.1）
    assert c.hw_watch_interval_s == 10.0   # T2
    assert c.hw_usages_interval_s == 300.0 # T3
    assert c.buffer_dir == "/var/lib/trainlive/buffer"
    assert c.buffer_max_mb == 512
    assert c.enabled is True


def test_server_normalization():
    assert Config(server="172.16.12.75:15001").server == "https://172.16.12.75:15001"
    assert Config(server="https://172.16.12.75:15001/").server == "https://172.16.12.75:15001"
    c = Config(server="https://172.16.12.75:15001")
    assert c.api_base == "https://172.16.12.75:15001/api/v1"
    assert c.split[0] == "https" and c.split[1] == "172.16.12.75" and c.split[2] == 15001


def test_precedence_cli_env_file_default(tmp_path):
    cfg_file = tmp_path / "cfg.json"
    cfg_file.write_text(json.dumps({
        "server": "https://file:1", "node_id": "from-file", "project": "file-proj",
        "hw_interval_s": 30, "metric_batch": {"max_records": 7, "max_wait_s": 1.5},
    }))
    env = {
        "TRAINLIVE_SERVER": "https://env:2",
        "TRAINLIVE_NODE_ID": "from-env",
        "TRAINLIVE_HW_INTERVAL_S": "20",
    }
    cli = {"server": "https://cli:3"}

    c = Config.load(cli=cli, env=env, config_file=str(cfg_file))
    assert c.server == "https://cli:3"        # CLI 最高
    assert c.node_id == "from-env"            # env 覆盖 file
    assert c.project == "file-proj"           # file 覆盖默认
    assert c.hw_interval_s == 20.0            # env 覆盖 file
    assert c.metric_max_records == 7          # 嵌套批配置
    assert c.metric_max_wait_s == 1.5


def test_unknown_keys_are_ignored_not_crash():
    """历史 P0：doctor 的 --skip-network/--json 被整包塞进 Config → TypeError。"""
    c = Config.load(cli={"skip_network": True, "skip_hw": True, "json": False,
                         "totally_unknown": "x", "server": "https://ok:1"},
                    env={})
    assert c.server == "https://ok:1"
    assert not hasattr(c, "skip_network")


def test_cli_aliases_map_to_fields():
    assert CLI_ALIASES["log"] == "log_path"
    assert CLI_ALIASES["node"] == "node_id"
    assert CLI_ALIASES["experiment"] == "project"
    c = Config.load(cli={"log": "/tmp/x.log", "node": "cp0", "experiment": "proj",
                         "hw-deep-interval": 420}, env={})
    assert c.log_path == "/tmp/x.log"
    assert c.node_id == "cp0"
    assert c.project == "proj"
    assert c.hw_usages_interval_s == 420.0


def test_env_disable_and_debug():
    c = Config.load(cli={}, env={"TRAINLIVE_DISABLE": "1"})
    assert c.enabled is False
    c2 = Config.load(cli={}, env={"TRAINLIVE_DISABLE": "0"})
    assert c2.enabled is True
    c3 = Config.load(cli={}, env={"TRAINLIVE_DEBUG": "1"})
    assert c3.log_level == "debug"


def test_token_file_resolution(tmp_path):
    tok = tmp_path / "token"
    tok.write_text("secret-token\n")
    os.chmod(tok, 0o600)
    c = Config(token_file=str(tok))
    assert c.resolve_token() == "secret-token"
    assert Config(token_file=str(tmp_path / "missing")).resolve_token() is None
    assert Config(token="direct").resolve_token() == "direct"


def test_bool_and_number_coercion():
    c = Config.load(cli={"hw_enabled": "false", "buffer_max_mb": "1024",
                         "insecure_tls": "yes", "hw_interval_s": "2.5"}, env={})
    assert c.hw_enabled is False
    assert c.buffer_max_mb == 1024
    assert c.insecure_tls is True
    assert c.hw_interval_s == 2.5


def test_config_file_bad_json_ignored(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    c = Config.load(cli={}, env={}, config_file=str(bad))
    assert c.server  # 用默认值，不崩


def test_interval_ordering_enforced():
    c = Config(hw_interval_s=20, hw_watch_interval_s=5, hw_usages_interval_s=1)
    assert c.hw_interval_s == 20.0
    assert c.hw_watch_interval_s >= c.hw_interval_s
    assert c.hw_usages_interval_s >= c.hw_watch_interval_s


def test_describe_has_no_secret():
    c = Config(server="https://h:1", node_id="cp0", token="SUPER-SECRET")
    text = c.describe()
    assert "SUPER-SECRET" not in text
    assert "cp0" in text
