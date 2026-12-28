#!/usr/bin/env bash
# Issue (or renew) all nginx TLS certificates with acme.sh using Cloudflare
# DNS-01. DNS-01 needs no inbound ports, so this can be run BEFORE the swap
# while Traefik still owns :443. Reads CF_DNS_API_TOKEN and EMAIL from the
# repo .env without ever printing their values.
#
# IMPORTANT: certificates are gitignored. Run this from the LIVE checkout
# (/home/charlotte/server) or point --certs-dir / CERTS_DIR at the live
# checkout's nginx/certs directory; issuing into a worktree leaves the live
# nginx without certs at cutover. The script prints the cert directory used.
#
# Renewal uses a systemd timer (this host has no cron). Install it first with:
#   sudo bash nginx/acme/install-renewal-timer.sh
# The script verifies the timer is enabled+active at the end.
#
# Usage:
#   bash nginx/acme/issue-certs.sh [--certs-dir /home/charlotte/server/nginx/certs]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
ENV_FILE="${ENV_FILE:-$ROOT/.env}"
ACME_SH_VERSION="${ACME_SH_VERSION:-3.1.8}"
CERTS_DIR="${CERTS_DIR:-$ROOT/nginx/certs}"
LIVE_ROOT="${LIVE_ROOT:-/home/charlotte/server}"

# Resolve the acme.sh owner's home from passwd, not $HOME (which is /root under
# sudo and would install acme.sh somewhere the systemd timer never looks).
CURRENT_USER="$(id -un)"
DEFAULT_ACME_USER="$(stat -c %U "$ROOT" 2>/dev/null || echo "$CURRENT_USER")"
ACME_USER="${ACME_USER:-$DEFAULT_ACME_USER}"
ACME_USER_HOME="$(getent passwd "$ACME_USER" 2>/dev/null | cut -d: -f6 || true)"
if [[ -z "$ACME_USER_HOME" ]]; then
    if [[ "$ACME_USER" == "$CURRENT_USER" ]]; then
        ACME_USER_HOME="$HOME"
    else
        ACME_USER_HOME="/home/$ACME_USER"
    fi
fi
if [[ "${EUID}" -eq 0 && "$ACME_USER" != "root" && "$CURRENT_USER" != "$ACME_USER" ]]; then
    echo "ERROR: run issue-certs.sh as $ACME_USER (not via sudo/root); acme.sh and certs must belong to the systemd timer user. Only install-renewal-timer.sh needs sudo." >&2
    exit 1
fi
ACME_HOME_DIR="$ACME_USER_HOME/.acme.sh"
ACME_SH="${ACME_SH:-$ACME_HOME_DIR/acme.sh}"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --certs-dir)
            [[ $# -ge 2 ]] || { echo "ERROR: --certs-dir needs a path" >&2; exit 1; }
            CERTS_DIR="$2"
            shift 2
            ;;
        --help|-h)
            sed -n '2,20p' "$0"
            exit 0
            ;;
        *)
            echo "ERROR: unknown argument: $1" >&2
            exit 1
            ;;
    esac
done

CERTS="$CERTS_DIR"
mkdir -p "$CERTS"
CERTS_NORM="$(cd "$CERTS" && pwd -P)"
LIVE_CERTS_NORM="$(realpath -m "$LIVE_ROOT/nginx/certs")"

# Store a reload path that survives worktree deletion: when issuing into the
# live checkout's cert dir use the live checkout's reload script.
if [[ -z "${RELOAD_SCRIPT:-}" ]]; then
    if [[ "$CERTS_NORM" == "$LIVE_CERTS_NORM" ]]; then
        RELOAD_SCRIPT="$LIVE_ROOT/nginx/acme/reload-nginx.sh"
    else
        RELOAD_SCRIPT="$SCRIPT_DIR/reload-nginx.sh"
        echo "WARNING: cert dir $CERTS_NORM is not the live checkout ($LIVE_CERTS_NORM);" >&2
        echo "WARNING: stored acme reloadcmd will be $RELOAD_SCRIPT (valid only while this checkout exists)." >&2
        echo "WARNING: for real issuance use the live checkout / live certs dir." >&2
    fi
fi
if [[ ! -x "$RELOAD_SCRIPT" ]]; then
    echo "ERROR: reload script not executable: $RELOAD_SCRIPT (sync the live checkout to the migration branch or set RELOAD_SCRIPT=...)" >&2
    exit 1
fi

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

export CF_Token="$CF_DNS_API_TOKEN"

if [[ ! -x "$ACME_SH" ]]; then
    if ! command -v git >/dev/null 2>&1; then
        echo "ERROR: git is required to install pinned acme.sh $ACME_SH_VERSION" >&2
        exit 1
    fi
    echo "Installing pinned acme.sh $ACME_SH_VERSION into $ACME_HOME_DIR ..."
    tmp_src="$(mktemp -d)"
    trap 'rm -rf "$tmp_src"' EXIT
    git clone --quiet --depth 1 --branch "$ACME_SH_VERSION" \
        https://github.com/acmesh-official/acme.sh.git "$tmp_src/acme.sh"
    (
        cd "$tmp_src/acme.sh"
        ./acme.sh --install --nocron --noprofile --home "$ACME_HOME_DIR" -m "$EMAIL"
    )
    rm -rf "$tmp_src"
    trap - EXIT
fi
if [[ ! -x "$ACME_SH" ]]; then
    echo "ERROR: acme.sh install failed; $ACME_SH not executable" >&2
    exit 1
fi

"$ACME_SH" --set-default-ca --server letsencrypt

echo "Certificate directory: $CERTS"

issue_and_install() {
    local primary="$1"
    local target="$2"
    shift 2

    local args=(--issue --dns dns_cf --keylength ec-384 -d "$primary")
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
        --reloadcmd "$RELOAD_SCRIPT"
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

# Verify all 5 pairs were actually written to the requested directory.
for d in pds remote netbird vault s-ui; do
    if [[ ! -s "$CERTS/$d/fullchain.pem" || ! -s "$CERTS/$d/privkey.pem" ]]; then
        echo "ERROR: missing certificate pair in $CERTS/$d" >&2
        exit 1
    fi
done

# Verify a renewal schedule actually exists (this host has no cron).
if [[ "${SKIP_RENEWAL_CHECK:-0}" != "1" ]]; then
    if command -v systemctl >/dev/null 2>&1 \
        && systemctl is-enabled --quiet nginx-acme-renew.timer 2>/dev/null \
        && systemctl is-active --quiet nginx-acme-renew.timer 2>/dev/null; then
        echo "Renewal job present: nginx-acme-renew.timer (systemd)"
    elif command -v crontab >/dev/null 2>&1 && crontab -l 2>/dev/null | grep -q 'acme\.sh'; then
        echo "Renewal job present: crontab entry"
    else
        echo "ERROR: no certificate renewal schedule found." >&2
        echo "Install the systemd timer first: sudo bash $SCRIPT_DIR/install-renewal-timer.sh" >&2
        exit 1
    fi
fi

echo "All certificates issued/installed under $CERTS."
