#!/usr/bin/env python3
"""Issue enrollment requests for local UNIX-socket peers on the bound machine."""

import argparse
import base64
import fcntl
import json
import os
from pathlib import Path
import pwd
import secrets
import socket
import socketserver
import ssl
import struct
import subprocess
from tempfile import TemporaryDirectory
import time
from urllib.error import HTTPError
from urllib.request import HTTPSHandler, ProxyHandler, Request, build_opener


def enroll(config, uid):
    if uid < 1000 or uid == 65534:
        raise ValueError('当前系统账户不允许自助安装。')
    username = pwd.getpwuid(uid).pw_name
    claims = dict(version=1, node_id=config['node_id'], audience=config['endpoint'], uid=uid,
                  username=username, issued_at=int(time.time()), nonce=secrets.token_hex(16))
    with TemporaryDirectory() as directory:
        message = Path(directory) / 'claims.json'
        message.write_text(json.dumps(claims, sort_keys=True, separators=(',', ':')), encoding='ascii')
        signature = subprocess.run(['openssl', 'pkeyutl', '-sign', '-rawin', '-inkey', config['private_key'],
                                    '-in', str(message)], check=True, capture_output=True, timeout=5).stdout
    context = ssl.create_default_context(cafile=config.get('ca_file'))
    client = build_opener(ProxyHandler({}), HTTPSHandler(context=context))
    payload = json.dumps({'claims': claims, 'signature': base64.b64encode(signature).decode()}).encode()
    request = Request(config['endpoint'] + '/api/v1/agent/enroll', data=payload,
                      headers={'Content-Type': 'application/json'})
    try:
        with client.open(request, timeout=8) as response:
            return json.load(response)
    except HTTPError as error:
        raise ValueError(f'CPU 拒绝节点绑定或用户领用请求（HTTP {error.code}）。') from None


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(2)
        try:
            # The requester cannot specify node, login name or UID in the request body.
            length = struct.calcsize('3i')
            _, uid, _ = struct.unpack('3i', self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, length))
            result = enroll(self.server.config, uid)
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            result = {'error': str(error)}
        try:
            self.wfile.write(json.dumps(result).encode() + b'\n')
        except OSError:
            pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=Path('/etc/trainlive-machine/config.json'))
    parser.add_argument('--socket', type=Path, default=Path('/run/trainlive-machine/agent.sock'))
    args = parser.parse_args()
    os.umask(0o077)
    config = json.loads(args.config.read_text(encoding='utf-8'))
    key = Path(config['private_key'])
    if key.stat().st_mode & 0o077:
        raise SystemExit('Machine key must have mode 0600 or stricter.')
    with args.socket.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        args.socket.unlink(missing_ok=True)
        with socketserver.UnixStreamServer(str(args.socket), Handler) as server:
            server.config = config
            args.socket.chmod(0o666)
            server.serve_forever()


if __name__ == '__main__':
    main()
