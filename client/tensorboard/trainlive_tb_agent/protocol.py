import json
import os
import socket
import ssl
import time
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener
from uuid import uuid4

from . import __version__

API = "/api/v1"


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def iso_time(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat(timespec="milliseconds")


def record(kind, seq, ms, **fields):
    return {"type": kind, "seq": seq, "record_id": str(uuid4()), "ts": iso_time(ms),
            "ts_unix_ms": ms, "mono_ns": time.monotonic_ns(), **fields}


def envelope(node_id, session_id, stream, records):
    now = time.time_ns() // 1_000_000
    return {"schema_version": "1.0", "batch_id": str(uuid4()), "session_id": session_id,
            "client": {"name": "trainlive-tb-agent", "version": __version__, "node_id": node_id,
                       "role": "sidecar", "pid": os.getpid(), "hostname": socket.gethostname()},
            "sent_at": iso_time(now), "sent_at_unix_ms": now, "mono_ns": time.monotonic_ns(),
            "stream": stream, "seq_lo": records[0]["seq"], "seq_hi": records[-1]["seq"],
            "records": records}


class TrainLiveError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class TrainLive:
    def __init__(self, config):
        self.config = config
        context = ssl.create_default_context(cafile=str(config.ca_file) if config.ca_file else None)
        self.opener = build_opener(NoRedirect(), HTTPSHandler(context=context))

    def credential(self):
        token = self.config.api_key
        if not token:
            if self.config.token_file is None:
                raise ValueError("configure a TrainLive API key or token file")
            token = self.config.token_file.read_text(encoding="utf-8").strip()
        if not token or not token.isascii() or any(ch.isspace() for ch in token):
            raise ValueError("credential must contain one TrainLive token")
        return token

    def request(self, path, body=None):
        token = self.credential()
        request = Request(self.config.endpoint + API + path, data=body, headers={
            "Authorization": f"Bearer {token}", "X-TL-Node": self.config.node_id,
            "X-TL-Schema": "1.0", "Content-Type": "application/json", "Accept": "application/json",
        })
        try:
            with self.opener.open(request, timeout=5) as response:
                value = json.load(response)
        except HTTPError as error:
            error.close()
            raise TrainLiveError(f"TrainLive returned HTTP {error.code} for {path}", error.code) from None
        except (URLError, OSError, ValueError) as error:
            raise TrainLiveError(f"TrainLive request failed for {path}: {error}") from None
        if not isinstance(value, dict):
            raise TrainLiveError(f"TrainLive returned an invalid response for {path}")
        return value

    def capabilities(self):
        response = self.request("/capabilities")
        if not self.credential().startswith("tlk_") and response.get("node_id") != self.config.node_id:
            raise TrainLiveError("node token does not belong to the configured node_id")
        if str(response.get("schema_version")).split(".")[0] != "1" or "metrics" not in response.get("features", []):
            raise TrainLiveError("TrainLive does not advertise schema 1.x metrics support")
        return response

    def heartbeat(self):
        if self.config.instance_id:
            response = self.request(f"/instances/{self.config.instance_id}/heartbeat", json_bytes({}))
            if response.get("ok") is not True or response.get("instance_id") != self.config.instance_id:
                raise TrainLiveError("invalid instance heartbeat response")

    def register(self, run):
        response = self.request("/runs", json_bytes(record(
            "run.register", 1, run["started"], client_run_id=run["id"], project=run["project"],
            run_name=run["name"], started_at_unix_ms=run["started"], status="running",
            nodes=[{"node_id": self.config.node_id, "role": "trainer"}],
            framework={"name": "tensorboard"},
        )))
        run_id = response.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            raise TrainLiveError("registration response is missing run_id")
        return run_id

    def send(self, run_id, payload, seq_hi):
        response = self.request(f"/runs/{quote(run_id, safe='')}/batches", payload)
        if response.get("ok") is not True or response.get("acked_seq_hi") != seq_hi:
            raise TrainLiveError("batch acknowledgement does not match the uploaded batch")
        rejected = response.get("rejected", [])
        if not isinstance(rejected, list):
            raise TrainLiveError("batch acknowledgement has an invalid rejection list")
        return rejected
