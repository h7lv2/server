#!/usr/bin/env bash
# Install and enable the systemd timer that runs `acme.sh --cron` daily.
# This host has no cron; certificates would silently expire without this timer.
# Run as root from the live repo checkout:  sudo bash nginx/acme/install-renewal-timer.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UNIT_DIR="${UNIT_DIR:-/etc/systemd/system}"
SYSTEMCTL="${SYSTEMCTL:-systemctl}"
UNIT_FILES=("nginx-acme-renew.service" "nginx-acme-renew.timer")

if [[ "$UNIT_DIR" == "/etc/systemd/system" && "${EUID}" -ne 0 ]]; then
    echo "ERROR: run as root (sudo) to install system units, or set UNIT_DIR for a test." >&2
    exit 1
fi

mkdir -p "$UNIT_DIR"
for f in "${UNIT_FILES[@]}"; do
    install -m 0644 "$SCRIPT_DIR/systemd/$f" "$UNIT_DIR/$f"
    echo "installed $UNIT_DIR/$f"
done

if [[ ! -x "/home/charlotte/.acme.sh/acme.sh" ]]; then
    echo "NOTE: /home/charlotte/.acme.sh/acme.sh is not installed yet; run nginx/acme/issue-certs.sh next." >&2
fi

"$SYSTEMCTL" daemon-reload
"$SYSTEMCTL" enable --now nginx-acme-renew.timer

# Verify the renewal job really exists and is scheduled.
"$SYSTEMCTL" is-enabled --quiet nginx-acme-renew.timer || {
    echo "ERROR: nginx-acme-renew.timer is not enabled" >&2
    exit 1
}
"$SYSTEMCTL" is-active --quiet nginx-acme-renew.timer || {
    echo "ERROR: nginx-acme-renew.timer is not active" >&2
    exit 1
}
if ! "$SYSTEMCTL" list-timers --all --no-pager | grep -q 'nginx-acme-renew.timer'; then
    echo "ERROR: nginx-acme-renew.timer not found in systemd timers" >&2
    exit 1
fi

echo "Renewal timer installed and active:"
"$SYSTEMCTL" list-timers --all --no-pager | grep 'nginx-acme-renew.timer'
