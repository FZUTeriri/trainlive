#!/usr/bin/env python3
"""Build the installer and page files to publish on a TrainLive server."""

import argparse
import hashlib
import io
from pathlib import Path
import shutil
import tarfile
import tomllib

ROOT = Path(__file__).resolve().parent.parent
ARCHITECTURES = ('aarch64', 'x86_64')
SITE = ROOT.parents[1] / 'web/static/agent-install'
VERSION = tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))['project']['version']
RELEASE_WHEEL = f'trainlive_tb_agent-{VERSION}-py3-none-any.whl'


def build(arch, dist, output):
    wheelhouse = dist / f'wheelhouse-linux-{arch}-cp312'
    wheels = sorted(path for path in wheelhouse.glob('*.whl') if not path.name.startswith('trainlive_tb_agent-'))
    if not wheels or not any(arch in wheel.name and 'cp312' in wheel.name for wheel in wheels):
        raise ValueError(f'missing Linux {arch} dependency wheels in {wheelhouse}')
    path = output / f'trainlive-tb-install-linux-{arch}-cp312.tar.gz'
    prefix = 'trainlive-tb-install/'
    with tarfile.open(path, 'w:gz') as bundle:
        for name in ('install.py', 'install.sh', 'manage.sh', 'setup.example.json'):
            bundle.add(ROOT / 'install' / name, arcname=prefix + name)
        bundle.add(ROOT / 'trainlive-tb.service', arcname=prefix + 'trainlive-tb.service')
        for wheel in [*wheels, dist / RELEASE_WHEEL]:
            bundle.add(wheel, arcname=prefix + 'wheelhouse/' + wheel.name)
        bundle.addfile(tarfile.TarInfo(prefix + f'linux-{arch}-cp312'), io.BytesIO())
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dist', type=Path, default=ROOT / 'dist')
    parser.add_argument('--output', type=Path, default=SITE)
    parser.add_argument('--ca-file', type=Path, help='public CA certificate for this deployment')
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    paths = [build(arch, args.dist, args.output) for arch in ARCHITECTURES]
    if args.output.resolve() != SITE.resolve():
        for name in ('bootstrap.sh', 'index.html', 'install.css', 'install.js'):
            shutil.copyfile(SITE / name, args.output / name)
    if args.ca_file:
        destination = args.output / 'trainlive-ca.crt'
        if args.ca_file.resolve() != destination.resolve():
            shutil.copyfile(args.ca_file, destination)
    (args.output / 'SHA256SUMS').write_text(''.join(
        f'{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n' for path in paths),
        encoding='ascii', newline='\n')
    for path in paths:
        print(path)


if __name__ == '__main__':
    main()
