"""Enroll the current Linux user/container and keep its narrow token locally."""
import getpass
import json
import os
import platform
import re
import socket
import tempfile
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from .config import Config, load_config
from .protocol import TrainLive, TrainLiveError, json_bytes
from .state import lock_state


def private_write(path, content):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        stage = Path(handle.name)
        handle.write(content)
    try:
        os.replace(stage, path)
    finally:
        stage.unlink(missing_ok=True)


def metadata(endpoint, name):
    host = socket.gethostname()
    result = {"hostname": host, "os_user": getpass.getuser(), "architecture": platform.machine() or "unknown",
              "display_name": name or host}
    try:
        url = urlsplit(endpoint)
        address = socket.getaddrinfo(url.hostname, url.port or 443, type=socket.SOCK_DGRAM)[0]
        with socket.socket(address[0], socket.SOCK_DGRAM) as connection:
            connection.connect(address[4])
            result["ip"] = connection.getsockname()[0]
    except OSError:
        pass
    container_id = os.environ.get("TRAINLIVE_CONTAINER_ID")
    if not container_id:
        try:
            container_id = re.search(r"[a-f0-9]{64}", Path("/proc/self/cgroup").read_text()).group()
        except (OSError, AttributeError):
            pass
    if container_id:
        result["container_id"] = container_id
    return result


def api_key():
    value = os.environ.get("TRAINLIVE_API_KEY")
    if not value:
        try:
            tty = os.open("/dev/tty", os.O_RDWR | getattr(os, "O_NOCTTY", 0))
        except OSError:
            if not os.isatty(0):
                raise ValueError("set TRAINLIVE_API_KEY for non-interactive enrollment") from None
        else:
            os.close(tty)
        try:
            value = getpass.getpass("TrainLive API key (tlk_…): ")
        except EOFError:
            raise ValueError("set TRAINLIVE_API_KEY for non-interactive enrollment") from None
    if not value.startswith("tlk_") or not value.isascii() or any(ch.isspace() for ch in value):
        raise ValueError("a valid user API key (tlk_…) is required")
    return value


def enroll_config(path, endpoint, ca_file, logdir, project, history, name=None, registration_path=None):
    path = path.resolve()
    endpoint = endpoint.rstrip("/")
    url = urlsplit(endpoint)
    if url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment or url.path:
        raise ValueError("use the TrainLive HTTPS origin without an API path")
    logdir = logdir.expanduser().resolve()
    if not project.strip() or history not in ("new", "all"):
        raise ValueError("configure a project and valid history policy")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with lock_state(path.with_name(path.name + ".enrollment")):
        if path.exists():
            config = load_config(path)
            if not config.instance_id or config.endpoint != endpoint:
                raise ValueError("existing configuration uses another identity or endpoint; choose a new config path")
            TrainLive(config).capabilities()
            return config
        registration_path = registration_path or path.with_name(path.name + ".registration.json")
        if registration_path.exists():
            registration = json.loads(registration_path.read_text(encoding="utf-8"))
            if registration["endpoint"] != endpoint:
                raise ValueError("pending registration uses another endpoint; choose a new config path")
        else:
            registration = {"endpoint": endpoint, "registration_id": str(uuid4())}
            private_write(registration_path, json_bytes(registration))
        ca_file = ca_file.expanduser().resolve() if ca_file else None
        credential = api_key()
        temporary = Config(endpoint, "container", None, ca_file, path, [], 1, 64 * 1024 * 1024, credential)
        api = TrainLive(temporary)
        response = api.request("/instances/register", json_bytes({"registration_id": registration["registration_id"], **metadata(endpoint, name)}))
        instance = response.get("instance_id")
        token = response.get("token")
        if not isinstance(instance, str) or not re.fullmatch(r"i-[0-9a-f]{30}", instance) or not isinstance(token, str) or not re.fullmatch(r"tli_[0-9a-f]{64}", token):
            raise TrainLiveError("invalid instance registration response")
        # A per-config token and state avoid accidental sharing across named configurations.
        stem = path.stem
        token_path = path.with_name(stem + ".instance.token")
        ca_path = path.with_name(stem + ".ca.crt")
        if ca_file and ca_file != ca_path:
            private_write(ca_path, ca_file.read_bytes())
        private_write(token_path, (token + "\n").encode())
        logdir.mkdir(parents=True, exist_ok=True)
        data = {"endpoint": endpoint, "node_id": instance, "instance_id": instance,
                "token_file": token_path.name, "ca_file": ca_path.name if ca_file else None,
                "state": "state.sqlite3" if stem == "config" else stem + ".state.sqlite3",
                "sources": [{"name": "training", "root": str(logdir), "project": project.strip(), "run_depth": 1, "history": history}]}
        config = Config(endpoint, instance, token_path, ca_path if ca_file else None, path, [], 1, 64 * 1024 * 1024, instance_id=instance)
        TrainLive(config).capabilities()
        private_write(path, json_bytes(data) + b"\n")
        return load_config(path)
