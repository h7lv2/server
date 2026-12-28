#!/usr/bin/env bash
# acme.sh --reloadcmd hook: fail loudly if nginx is running and cannot reload.
# If the nginx container does not exist yet (first issuance before cutover), say
# so and succeed; if it exists but is stopped, or reload fails, exit non-zero so
# acme.sh reports a failed install/renewal instead of silently leaving old certs
# loaded in memory.
set -euo pipefail

CONTAINER="${NGINX_CONTAINER:-nginx}"

if ! state="$(docker inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null)"; then
    if docker info >/dev/null 2>&1; then
        echo "reload-nginx: container '$CONTAINER' does not exist yet; skipping reload (certs will load on first start)" >&2
        exit 0
    fi
    echo "reload-nginx: docker daemon unavailable; cannot reload '$CONTAINER'" >&2
    exit 1
fi

if [[ "$state" != "true" ]]; then
    echo "reload-nginx: container '$CONTAINER' exists but is not running; refusing to report success" >&2
    exit 1
fi

if ! docker exec "$CONTAINER" nginx -t >/dev/null 2>&1; then
    echo "reload-nginx: nginx -t failed inside container '$CONTAINER'" >&2
    docker exec "$CONTAINER" nginx -t >&2 || true
    exit 1
fi

docker exec "$CONTAINER" nginx -s reload
echo "reload-nginx: reloaded nginx in container '$CONTAINER'"
