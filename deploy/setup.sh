#!/usr/bin/env bash
# One-time setup for the backend host: secrets + .env. Idempotent: never
# overwrites existing secrets.
set -euo pipefail
cd "$(dirname "$0")"

umask 077
mkdir -p secrets
for name in pg_password agent_token client_token; do
    if [ ! -s "secrets/${name}" ]; then
        openssl rand -hex 32 > "secrets/${name}"
        echo "created secrets/${name}"
    fi
done
# Compose bind-mounts these; the backend runs as this host user (HOST_UID)
# so the files can stay owner-only.
chmod 600 secrets/*

if [ ! -f .env ]; then
    BIND_IP="$(tailscale ip -4 2>/dev/null | head -1 || true)"
    if [ -z "${BIND_IP}" ]; then
        echo "Tailscale IP not found; set BIND_IP in deploy/.env (not 0.0.0.0)." >&2
        BIND_IP="127.0.0.1"
    fi
    HOST_SHORT="$(hostname -s)"
    TS_NAME="$(tailscale status --self --json 2>/dev/null \
        | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))' \
        2>/dev/null || true)"
    PORT=8765
    HOSTS="${BIND_IP}:${PORT},${HOST_SHORT}:${PORT}"
    [ -n "${TS_NAME}" ] && HOSTS="${HOSTS},${TS_NAME}:${PORT}"
    cat > .env <<ENV
BIND_IP=${BIND_IP}
PORT=${PORT}
HOST_UID=$(id -u)
HOST_GID=$(id -g)
ALLOWED_HOSTS=${HOSTS}
TZ=${TZ:-UTC}
MY_ADDRESSES=
VIP_SENDERS=
ENV
    echo "wrote .env (BIND_IP=${BIND_IP})"
fi
echo "Next: docker compose up -d --build"
