#!/usr/bin/env bash
# Issue (or renew) all nginx TLS certificates with acme.sh using Cloudflare
# DNS-01. DNS-01 needs no inbound ports, so this can be run BEFORE the swap
# while Traefik still owns :443. Reads CF_DNS_API_TOKEN and EMAIL from the
# repo .env without ever printing their values.
#
# Usage:  bash nginx/acme/issue-certs.sh
#
# Renewal: the acme.sh installer adds a crontab entry for the invoking user
# (`acme.sh --cron`); --install-cert records the deploy + nginx reload command,
# so renewed certs are copied into nginx/certs/ and nginx reloads automatically.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ENV_FILE="${ENV_FILE:-$ROOT/.env}"
ACME_SH="${ACME_SH:-$HOME/.acme.sh/acme.sh}"
CERTS="$ROOT/nginx/certs"

if [[ ! -f "$ENV_FILE" ]]; then
    echo "ERROR: $ENV_FILE not found" >&2
    exit 1
fi

get_env() {
    python3 - "$ENV_FILE" "$1" <<'PY'
import sys
from pathlib import Path
path, key = sys.argv[1], sys.argv[2]
for raw in Path(path).read_text().splitlines():
    line = raw.strip()
    if not line or line.startswith('#') or '=' not in line:
        continue
    k, v = line.split('=', 1)
    if k.strip() == key:
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
            v = v[1:-1]
        print(v)
        break
PY
}

CF_DNS_API_TOKEN="$(get_env CF_DNS_API_TOKEN)"
EMAIL="$(get_env EMAIL)"
if [[ -z "$CF_DNS_API_TOKEN" ]]; then
    echo "ERROR: CF_DNS_API_TOKEN missing from $ENV_FILE" >&2
    exit 1
fi
if [[ -z "$EMAIL" ]]; then
    echo "ERROR: EMAIL missing from $ENV_FILE" >&2
    exit 1
fi

# acme.sh's dns_cf hook reads CF_Token (the Cloudflare DNS API token).
export CF_Token="$CF_DNS_API_TOKEN"

if [[ ! -x "$ACME_SH" ]]; then
    echo "Installing acme.sh into $HOME/.acme.sh ..."
    curl -fsSL https://get.acme.sh | sh -s email="$EMAIL"
fi

"$ACME_SH" --set-default-ca --server letsencrypt

mkdir -p "$CERTS"

issue_and_install() {
    local primary="$1"
    local target="$2"
    shift 2

    local args=(--issue --dns dns_cf --keylength ec-256 -d "$primary")
    local d
    for d in "$@"; do
        args+=(-d "$d")
    done

    echo "== Issuing cert for: $primary $*"
    local rc=0
    "$ACME_SH" "${args[@]}" || rc=$?
    if [[ $rc -ne 0 && $rc -ne 2 ]]; then
        echo "ERROR: acme.sh --issue failed for $primary (rc=$rc)" >&2
        exit "$rc"
    fi

    mkdir -p "$CERTS/$target"
    "$ACME_SH" --install-cert -d "$primary" --ecc \
        --fullchain-file "$CERTS/$target/fullchain.pem" \
        --key-file "$CERTS/$target/privkey.pem" \
        --reloadcmd "docker exec nginx nginx -s reload 2>/dev/null || true"
    chmod 600 "$CERTS/$target/privkey.pem"
    chmod 644 "$CERTS/$target/fullchain.pem"
    echo "== Installed $CERTS/$target/{fullchain.pem,privkey.pem}"
}

# One cert per Traefik TLS domain, matching the nginx server blocks.
# (primary domain is always the first -d; extra SANs follow.)
issue_and_install pds.halvacoffee.fyi pds '*.pds.halvacoffee.fyi'
issue_and_install remote.halvacoffee.fyi remote
issue_and_install netbird.halvacoffee.fyi netbird
issue_and_install vault.halvacoffee.fyi vault
issue_and_install proxy.girldick.pictures s-ui

echo "All certificates issued/installed under $CERTS."
echo "Check auto-renewal cron entry with: crontab -l | grep acme.sh"
