#!/usr/bin/env bash
# trainlive-prod — idempotent deployment initialization (run ON cpu75).
#
# What it does:
#   1. Copies the EXISTING internal CA (ca.crt / ca.key / ca.srl) FROM
#      mlflow-prod into ./certs/ so that both services are issued by the same CA
#      and every client that already trusts ca.crt trusts this service too.
#      The source directory is only READ — never written, never modified.
#   2. Signs ./certs/server.crt for CN=trainlive.cpu75.internal (RSA-3072,
#      SHA-256, 825 days, SAN from config/openssl-server.cnf) if it is missing.
#   3. Verifies the chain and validates the compose file.
#
# Security: private key material is never printed — only file paths and
# permissions. ./certs/ stays out of git (see .gitignore).
#
# Usage:  cd /home/liangzhu/trainlive-prod && ./scripts/initialize-deployment.sh
# Env:    MLFLOW_CA_DIR  (default /home/liangzhu/mlflow-prod/certs)

set -euo pipefail

project_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${project_dir}"

MLFLOW_CA_DIR="${MLFLOW_CA_DIR:-/home/liangzhu/mlflow-prod/certs}"

umask 077
mkdir -p certs
chmod 0700 certs

echo "== trainlive-prod initialize (project=${project_dir}) =="

# --- 0. normalize read permissions ------------------------------------------
# nginx workers run as uid `nginx` inside the container, so anything bind-mounted
# (config/, www/) must be world-readable. Do not rely on how the files were
# copied in (rsync/tar/scp can preserve a restrictive umask).
chmod 0755 scripts/*.sh
chmod 0644 compose.yaml
find config www -type f -exec chmod 0644 {} +
echo "  permissions normalized (config/ www/ 0644, scripts/ 0755)"

# --- 1. CA material: copy in, never touch the source ------------------------
for f in ca.crt ca.key ca.srl; do
    if [[ ! -s "${MLFLOW_CA_DIR}/${f}" ]]; then
        echo "ERROR: missing or empty CA file: ${MLFLOW_CA_DIR}/${f}" >&2
        exit 1
    fi
    if [[ ! -s "certs/${f}" ]]; then
        cp -p "${MLFLOW_CA_DIR}/${f}" "certs/${f}"
        echo "  copied ${f} <- ${MLFLOW_CA_DIR}/${f} (source untouched)"
    else
        echo "  keeps existing certs/${f}"
    fi
done
chmod 0600 certs/ca.key certs/ca.srl
chmod 0644 certs/ca.crt
chmod 0600 certs/server.key 2>/dev/null || true

# --- 2. server certificate (idempotent) -------------------------------------
if [[ ! -s certs/server.key || ! -s certs/server.crt ]]; then
    echo "  signing server certificate (CN=trainlive.cpu75.internal, 825 days)"
    openssl req -new -newkey rsa:3072 -sha256 -nodes \
        -config config/openssl-server.cnf \
        -keyout certs/server.key \
        -out certs/server.csr
    if [[ -s certs/ca.srl ]]; then
        serial_args=(-CAserial certs/ca.srl)
    else
        serial_args=(-CAcreateserial)
    fi
    openssl x509 -req -sha256 \
        -in certs/server.csr \
        -CA certs/ca.crt \
        -CAkey certs/ca.key \
        "${serial_args[@]}" \
        -days 825 \
        -extfile config/openssl-server.cnf \
        -extensions req_ext \
        -out certs/server.crt
    rm -f certs/server.csr
    chmod 0600 certs/server.key
    chmod 0644 certs/server.crt
else
    echo "  keeps existing certs/server.crt (delete both server.crt+server.key to re-issue)"
fi

# --- 3. sanity checks -------------------------------------------------------
echo "  -- chain verify --"
openssl verify -CAfile certs/ca.crt certs/server.crt
echo "  -- certificate --"
openssl x509 -in certs/server.crt -noout -subject -issuer -dates -ext subjectAltName
echo "  -- key perms (paths only, never contents) --"
ls -l certs/ | awk '{print "    " $1, $NF}'

if command -v docker >/dev/null 2>&1; then
    docker compose config --quiet && echo "  compose config OK"
fi

echo "== initialized: ${project_dir} =="
echo "next: docker compose up -d   (then curl -sk https://172.16.12.75:15001/health)"
