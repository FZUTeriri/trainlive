#!/usr/bin/env python3
"""Run enrollment administration on the existing TrainLive Docker host."""
import argparse
import json
from pathlib import Path
import subprocess


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    bind = commands.add_parser('bind')
    bind.add_argument('node_id')
    bind.add_argument('endpoint')
    bind.add_argument('public_key', type=Path)
    bind.add_argument('--replace', action='store_true')
    for name in ('revoke', 'enable'):
        command = commands.add_parser(name)
        command.add_argument('node_id')
        command.add_argument('uid', type=int)
    args = parser.parse_args()
    if args.action == 'bind':
        path = '/machines'
        data = dict(node_id=args.node_id, audience=args.endpoint.rstrip('/'),
                    public_key=args.public_key.read_text(encoding='ascii'), replace=args.replace)
    else:
        if not args.node_id.replace('-', '').isalnum():
            parser.error('invalid node ID')
        path = f'/users/{args.node_id}/{args.uid}'
        data = {'enabled': args.action == 'enable'}
    program = '''
from pathlib import Path
import sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen
token = Path('/run/secrets/admin_token').read_text().strip()
request = Request('http://127.0.0.1:8000/api/v1/agent/admin'+sys.argv[1],
    data=sys.stdin.buffer.read(), headers={'Content-Type':'application/json','X-TL-Admin-Token':token})
try:
    with urlopen(request, timeout=5) as response:
        print(response.read().decode())
except HTTPError as err:
    raise SystemExit(err.read().decode())
'''
    subprocess.run(['docker', 'exec', '-i', 'trainlive-api', 'python', '-c', program, path],
                   input=json.dumps(data), text=True, check=True)


if __name__ == '__main__':
    main()
