#!/usr/bin/env bash
set -euo pipefail
node=${1:?Usage: sudo bash prepare-machine.sh NODE_ID HTTPS_URL CA_FILE}
endpoint=${2:?Set the TrainLive HTTPS origin}
ca=${3:?Set the path to the trusted TrainLive CA certificate}
if [ "$(id -u)" -ne 0 ]; then echo 'Run this once as administrator on the training machine.' >&2; exit 1; fi
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
umask 077
install -d -m 0755 /etc/trainlive-machine /usr/local/lib/trainlive
if [ ! -e /etc/trainlive-machine/machine.key ]; then
    openssl genpkey -algorithm ED25519 -out /etc/trainlive-machine/machine.key
fi
chmod 0600 /etc/trainlive-machine/machine.key
openssl pkey -in /etc/trainlive-machine/machine.key -pubout -out /etc/trainlive-machine/machine.pub
chmod 0644 /etc/trainlive-machine/machine.pub
if [ "$(realpath "$ca")" != /etc/trainlive-machine/ca.crt ]; then
    install -m 0644 "$ca" /etc/trainlive-machine/ca.crt
fi
install -m 0644 machine_broker.py /usr/local/lib/trainlive/machine_broker.py
install -m 0644 trainlive-machine.service /etc/systemd/system/trainlive-machine.service
python3 - "$node" "$endpoint" <<'PY'
import json
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

node, endpoint = sys.argv[1], sys.argv[2].rstrip('/')
url = urlsplit(endpoint)
assert re.fullmatch(r'[a-z0-9][a-z0-9-]{0,31}', node), 'invalid node ID'
assert url.scheme == 'https' and url.hostname and not any((url.username,url.password,url.path,url.query,url.fragment)), 'HTTPS origin required'
target = Path('/etc/trainlive-machine/config.json')
if target.exists():
    original = json.loads(target.read_text())
    assert (original['node_id'],original['endpoint']) == (node,endpoint), 'the machine is already configured for a different node or server'
target.write_text(json.dumps(dict(node_id=node, endpoint=endpoint, private_key='/etc/trainlive-machine/machine.key',
                                  ca_file='/etc/trainlive-machine/ca.crt'), indent=2)+'\n')
PY
printf 'Send only /etc/trainlive-machine/machine.pub to the CPU administrator.\n'
printf 'After binding, start with: sudo systemctl enable --now trainlive-machine.service\n'
