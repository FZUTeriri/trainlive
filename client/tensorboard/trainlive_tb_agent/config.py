import json
import os
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Source:
    name: str
    root: Path
    project: str
    run_depth: int
    history: str


@dataclass(frozen=True)
class Config:
    endpoint: str
    node_id: str
    token_file: Optional[Path]
    ca_file: Optional[Path]
    state: Path
    sources: list[Source]
    interval: float
    max_queue_bytes: int
    api_key: Optional[str] = None
    instance_id: Optional[str] = None


def field(mapping, key, kind, default=None):
    value = mapping.get(key, default)
    if type(value) is not kind or (kind is str and not value.strip()):
        raise ValueError(f"{key} must be a non-empty {kind.__name__}")
    return value


def load_config(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("configuration must be a JSON object")
    endpoint = field(data, "endpoint", str).rstrip("/")
    url = urlsplit(endpoint)
    if url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment:
        raise ValueError("endpoint must be an HTTPS URL without credentials, query or fragment")
    instance_id = data.get("instance_id")
    api_key = None if instance_id else data.get("api_key") or os.environ.get("TRAINLIVE_API_KEY")
    credential_path = data.get("token_file") if instance_id else data.get("api_key_file") or data.get("token_file")
    if credential_path is None and not api_key:
        raise ValueError("configure token_file, api_key_file, api_key, or TRAINLIVE_API_KEY")
    node_id = data.get("node_id", "container")
    if instance_id is not None and (not isinstance(instance_id, str) or not re.fullmatch(r"i-[0-9a-f]{30}", instance_id) or node_id != instance_id):
        raise ValueError("instance_id must match the registered node_id")
    if type(node_id) is not str or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", node_id):
        raise ValueError("node_id must match the TrainLive node ID")

    def resolve(value):
        return (path.parent / Path(value).expanduser()).resolve()

    sources = []
    for entry in field(data, "sources", list):
        if not isinstance(entry, dict):
            raise ValueError("each source must be a JSON object")
        source = Source(field(entry, "name", str), resolve(field(entry, "root", str)),
                        field(entry, "project", str), field(entry, "run_depth", int, 1),
                        field(entry, "history", str, "all"))
        if source.run_depth < 0 or source.history not in ("all", "new"):
            raise ValueError("run_depth must be nonnegative and history must be all or new")
        if any(source.name == other.name or source.root == other.root
               or source.root in other.root.parents or other.root in source.root.parents for other in sources):
            raise ValueError("source names and directory trees must be distinct")
        sources.append(source)
    if not sources:
        raise ValueError("configure at least one source")
    interval = data.get("interval_seconds", 1)
    limit = field(data, "max_queue_bytes", int, 64 * 1024 * 1024)
    if type(interval) not in (int, float) or not math.isfinite(interval) or interval <= 0 or limit < 1024 * 1024:
        raise ValueError("interval_seconds must be positive and max_queue_bytes at least 1 MiB")
    ca_file = resolve(field(data, "ca_file", str)) if data.get("ca_file") is not None else None
    token_file = resolve(credential_path) if credential_path is not None else None
    return Config(endpoint, node_id, token_file, ca_file,
                  resolve(field(data, "state", str)), sources, interval, limit, str(api_key).strip() if api_key else None, instance_id)
