#!/usr/bin/env bash
# Download the verified offline package and register the current user/container.
set -euo pipefail
endpoint=${1:?请指定 TrainLive 的 HTTPS 地址}
shift
endpoint=${endpoint%/}
case "$endpoint" in https://*) ;; *) echo '请使用 HTTPS 地址。' >&2; exit 2;; esac
arch=$(uname -m)
case "$arch" in aarch64|x86_64) ;; *) echo "不支持的 Linux 架构：$arch" >&2; exit 2;; esac
"${PYTHON:-python3}" -c 'import sys; sys.exit(sys.version_info[:2] != (3, 12))' || { echo '需要 Python 3.12，可用 PYTHON=python3.12。' >&2; exit 2; }
ca=${TRAINLIVE_CA_FILE:-}
# Keep accepting the legacy positional CA path.
if [[ $# -gt 0 && $1 != --* ]]; then ca=$1; shift; fi
mode=--dynamic
if [[ ${1:-} == --machine ]]; then mode=--auto; shift; fi
if [[ -z $ca && -r /etc/trainlive-machine/ca.crt ]]; then ca=/etc/trainlive-machine/ca.crt; fi
curl_flags=(--proto '=https' -fsS --connect-timeout 8 --max-time 150)
installer_flags=("$mode" "$endpoint")
if [[ -n $ca ]]; then
    ca=$(realpath "$ca")
    curl_flags+=(--cacert "$ca")
    installer_flags+=(--ca-file "$ca")
fi
umask 077
work=$(mktemp -d)
trap 'rm -r -- "$work"' EXIT
cd "$work"
archive="trainlive-tb-install-linux-$arch-cp312.tar.gz"
source="$endpoint/static/agent-install"
curl "${curl_flags[@]}" -o SHA256SUMS "$source/SHA256SUMS"
curl "${curl_flags[@]}" -o "$archive" "$source/$archive"
awk -v expected="$archive" '$2==expected { print; count++ } END { if (count!=1) exit 1 }' SHA256SUMS > selected.sha256
sha256sum -c selected.sha256
tar -xzf "$archive"
bash trainlive-tb-install/install.sh "${installer_flags[@]}" "$@"
