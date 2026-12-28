# Traefik v3.7.5 -> nginx migration runbook

Branch: `nginx-migration` (draft only — do not merge/live-apply without parent go).
Worktree: this branch's repo root. Live stack: `/home/charlotte/server`.

## What is drafted here

| Path | Purpose |
| --- | --- |
| `nginx/nginx.conf` | main http block: logs, gzip, Docker DNS resolver, websocket upgrade map, TLS defaults, includes `conf.d/*.conf` |
| `nginx/conf.d/00-upstreams.conf` | upstreams for `tranquil-pds:3000`, `netbird-server:80` (separate HTTP/1.1 + h2c groups), `netbird-dashboard:80`, `vaultwarden:80`, `s-ui:2095`, `s-ui:2096`; resolved dynamically via Docker DNS (`resolve` + `zone`, requires nginx >= 1.27.3; host image is nginx 1.31.11) |
| `nginx/conf.d/10-tranquil-pds.conf` | `pds.halvacoffee.fyi` + `*.pds.halvacoffee.fyi`, `/app/` 302 -> `/app`, `remote.halvacoffee.fyi` 301 -> pds; **HTTP/2 off on PDS** |
| `nginx/conf.d/20-netbird.conf` | netbird gRPC (`/signalexchange.SignalExchange/`, `/management.ManagementService/`) via `grpc_pass grpc://` (h2c), WebSocket `/relay` + `/ws-proxy/`, HTTP `/api` + `/oauth2`, dashboard catch-all; **HTTP/2 on** (gRPC front) |
| `nginx/conf.d/30-vaultwarden.conf` | `vault.halvacoffee.fyi` -> vaultwarden:80 |
| `nginx/conf.d/40-s-ui.conf` | `proxy.girldick.pictures` 443 -> s-ui:2095; `:2096` 301 -> `https://host:2097`; `:2097` TLS -> s-ui:2096; HSTS on all s-ui servers |
| `nginx/conf.d/99-default.conf` | `:80` 301 -> https for any host; unknown host `:443` / `:2097` -> 404 |
| `nginx/snippets/proxy-headers.conf` | Host/X-Real-IP/X-Forwarded-*/Upgrade headers |
| `nginx/snippets/grpc-headers.conf` | gRPC headers |
| `nginx/acme/issue-certs.sh` | acme.sh + Cloudflare DNS-01 issuance/renewal for all 5 cert paths; reads `CF_DNS_API_TOKEN`/`EMAIL` from `.env` without printing them |
| `nginx/scripts/convert-acme-json.py` | optional fallback: extract existing Traefik `acme.json` certs into `nginx/certs/` (run with sudo; acme.json is mode 600 root) |
| `nginx/scripts/verify_sites.py` | post-cutover/canary verification script (cert-validating curl checks) |
| `docker-compose.yml` | new `nginx` service owning 80/443/2096/2097; `traefik` retained on loopback backup ports 18080/18443/12096/12097 for rollback |
| `.gitignore` | ignores `nginx/certs/*` (keeps `.gitkeep`) |

Traefik `traefik.yml`, labels in `docker-compose.yml`, and `/home/charlotte/docker-compose.yml`
(netbird) are left untouched so rollback is trivial. Traefik dashboard/API was only internal
(`api.dashboard=true` on container :8080, never published or routed) — no nginx equivalent
is needed; no public dashboard existed.

## Verification performed while drafting (safe, no live ports/containers touched)

1. `nginx -t` with the full config passes on `nginx:alpine` (nginx 1.31.11).
2. Full route test against dummy backends on an isolated temporary Docker network:
   - `:80` 301 preserve path/query; PDS `/xrpc` -> port 3000, wildcard host -> port 3000, `/app/` 302 -> `/app`, `/app` -> port 3000;
   - `remote.halvacoffee.fyi` 301 preserving query -> pds;
   - netbird dashboard -> dashboard backend, `/api` + `/ws-proxy` -> netbird-server HTTP/1.1, `/management.ManagementService/...` -> netbird-server **HTTP/2.0 (h2c)**, front ALPN HTTP/2;
   - PDS front ALPN reports HTTP/1.1 (`--http2` falls back to 1.1) — intended video fix;
   - vault -> port 80, s-ui 443 -> 2095, `:2096` 301 -> `https://host:2097/...` + HSTS, `:2097` -> 2096 + HSTS; unknown host 404;
   - per-server mixed `http2 on`/`http2 off` on one `:443` listener verified separately via SNI (`a.test` HTTP/2, `b.test` HTTP/1.1).
3. `issue-certs.sh` tested with a fake acme.sh: correct commands/paths, 0600 keys, reload hook; `convert-acme-json.py` tested on synthetic acme.json (writes all 5 cert dirs, 0600 key); `verify_sites.py --help` and `bash -n` pass.
4. Not verifiable from worktree: real netbird gRPC handshake/auth and the real video-upload leg — explicitly covered in the live-window checklist below. Netbird combined container docs (docs.netbird.io/selfhosted/external-reverse-proxy) confirm port 80 accepts h2c gRPC + HTTP/WebSocket multiplexed, and our dummy test confirms `grpc_pass grpc://` speaks HTTP/2 to the upstream.

## Certificate plan (ACME)

Primary: **acme.sh with Cloudflare DNS-01** (`CF_DNS_API_TOKEN` already in `.env`, same token Traefik used; DNS-01 needs no inbound ports so issue before cutover with zero downtime). Certificates (one per nginx server block, mirroring Traefik's cert domains):

- `nginx/certs/pds/{fullchain,privkey}.pem` — `pds.halvacoffee.fyi` + `*.pds.halvacoffee.fyi`
- `nginx/certs/remote/{...}` — `remote.halvacoffee.fyi`
- `nginx/certs/netbird/{...}` — `netbird.halvacoffee.fyi`
- `nginx/certs/vault/{...}` — `vault.halvacoffee.fyi`
- `nginx/certs/s-ui/{...}` — `proxy.girldick.pictures` (used by :443 and :2097)

Command (run on VPS as charlotte, from repo root):
```
bash nginx/acme/issue-certs.sh
crontab -l | grep acme.sh   # acme.sh installer adds renewal; install-cert reloads nginx
```
The script never echoes token/email. Renewal copies certs and runs `docker exec nginx nginx -s reload` (tolerates nginx not running yet on first run).

Fallback / zero-issuance bootstrap (optional): reuse Traefik's existing `acme.json`:
```
sudo python3 nginx/scripts/convert-acme-json.py \
  --acme-json /home/charlotte/server/traefik/acme/acme.json \
  --out-dir nginx/certs
```
Then still set up acme.sh for renewals before expiry. Verify certs:
```
for d in pds remote netbird vault s-ui; do
  echo "== $d"; openssl x509 -in nginx/certs/$d/fullchain.pem -noout -subject -ext subjectAltName -dates
done
```

## Pre-flight (Traefik stays live on 80/443; no downtime)

1. Certs issued and verified (above).
2. Config test (does not publish ports):
   ```
   docker compose run --rm --no-deps nginx nginx -t
   ```
   Or pure docker:
   ```
   docker run --rm --network backend \
     -v "$PWD/nginx/nginx.conf:/etc/nginx/nginx.conf:ro" \
     -v "$PWD/nginx/conf.d:/etc/nginx/conf.d:ro" \
     -v "$PWD/nginx/snippets:/etc/nginx/snippets:ro" \
     -v "$PWD/nginx/certs:/etc/nginx/certs:ro" \
     nginx:alpine nginx -t
   ```
3. Canary test on loopback-only high ports while Traefik still serves live:
   ```
   docker run -d --name nginx-canary --network backend \
     -p 127.0.0.1:18080:80 -p 127.0.0.1:18443:443 \
     -p 127.0.0.1:12096:2096 -p 127.0.0.1:12097:2097 \
     -v "$PWD/nginx/nginx.conf:/etc/nginx/nginx.conf:ro" \
     -v "$PWD/nginx/conf.d:/etc/nginx/conf.d:ro" \
     -v "$PWD/nginx/snippets:/etc/nginx/snippets:ro" \
     -v "$PWD/nginx/certs:/etc/nginx/certs:ro" \
     nginx:alpine
   python3 nginx/scripts/verify_sites.py --canary
   docker rm -f nginx-canary
   ```
   `verify_sites.py` checks cert chains with SNI (LE certs must be valid), all redirects, PDS `describeServer`, wildcard handle host, `subscribeRepos` websocket handshake (not 404), PDS HTTP/1.1-only ALPN, `/app/` redirect, remote alias, netbird dashboard over h2 + gRPC management path reaching netbird over h2c, vaultwarden `/alive`, s-ui redirect chain + HSTS, unknown-host 404. Also capture live Traefik baseline for a few probes (e.g. `curl -sS -o /dev/null -w '%{http_code}\n' https://netbird.halvacoffee.fyi/relay`) to compare after cutover.
4. Confirm nothing else binds 80/443/2096/2097: `ss -ltnp 'sport = :443'` etc.

## Cutover (brief 2-5s gap; DNS unchanged)

Choose a quiet window (active firehose/video uploads/WS clients will briefly disconnect).
```
cd /home/charlotte/server
# merge/checkout nginx-migration (after parent review) so compose has nginx service
docker compose stop traefik
docker compose up -d nginx
docker compose up -d traefik    # recreates traefik bound to loopback 18080/18443/12096/12097
docker ps --format '{{.Names}}\t{{.Ports}}' | grep -E 'nginx|traefik'
```
Expected: nginx owns `0.0.0.0:80, 443, 2096, 2097`; traefik owns `127.0.0.1:18080,18443,12096,12097`.
If nginx fails to start, inspect `docker logs nginx`; rollback immediately (below).

## Post-cutover verification checklist

1. Automated:
   ```
   python3 nginx/scripts/verify_sites.py
   docker logs nginx --tail 100
   ```
   All checks must pass; nginx log should show no upstream/DNS errors.
2. Per-site manual/baseline checks:
   - **PDS**: `curl -sS https://pds.halvacoffee.fyi/xrpc/com.atproto.server.describeServer` -> 200 JSON; wildcard `https://alice.pds.halvacoffee.fyi/xrpc/com.atproto.server.describeServer` -> 200 with cert SAN `*.pds.halvacoffee.fyi`; `subscribeRepos` websocket upgrade returns 101 (not 404); `curl -sSI https://pds.halvacoffee.fyi/app/` -> 302 `https://pds.halvacoffee.fyi/app`; `curl -sSI https://remote.halvacoffee.fyi/xrpc/...` -> 301 pds; `http://pds.../x` -> 301 https.
   - **PDS ALPN**: `curl --http2 -sS -o /dev/null -w '%{http_version}\n' https://pds.halvacoffee.fyi/xrpc/com.atproto.server.describeServer` -> `1.1` (h2 disabled on PDS intentionally). `openssl s_client -connect 127.0.0.1:443 -servername pds.halvacoffee.fyi -alpn h2 </dev/null` must not negotiate h2.
   - **netbird**: dashboard `https://netbird.halvacoffee.fyi/` -> 200; OAuth/API paths (`/api`, `/oauth2`) reach netbird-server; gRPC `/management.ManagementService/...` reaches netbird over h2c (verify script; optionally `grpcurl` if installed); check netbird dashboard shows peers online and run `netbird status` / connect a client (covers `/ws-proxy/`, `/relay`, gRPC end-to-end). `curl --http2 .../` reports HTTP/2. If clients fail, check `docker logs netbird-server` and nginx error log; netbird's `reverseProxy.trustedHTTPProxies` in `/home/charlotte/config.yaml` is currently `172.30.0.10/32` (pre-existing mismatch vs backend 172.18.0.0/16) — update to nginx's backend IP/subnet only if real client IPs matter.
   - **vaultwarden**: `curl -sS -o /dev/null -w '%{http_code}\n' https://vault.halvacoffee.fyi/alive` -> 200; login page loads; browser sync/websocket notifications work (connect/reload client).
   - **s-ui**: `https://proxy.girldick.pictures/` panel loads; `curl -sSI http://proxy.girldick.pictures:2096/x` -> 301 `https://proxy.girldick.pictures:2097/x`; `:2097` TLS sub service answers (test an actual subscription client URL/panel); HSTS header `max-age=31536000; includeSubDomains; preload` on 443, 2096, 2097; cert valid on 2097.
   - **Certs**: `openssl s_client -connect 127.0.0.1:443 -servername <host> </dev/null 2>/dev/null | openssl x509 -noout -subject -ext subjectAltName -dates` for pds, remote, netbird, vault, proxy.girldick.pictures (and :2097).
3. **Video leg re-verification (required after swap goes live)**:
   - Real upload: trigger a real video upload from a remote client/Bluesky flow whose video service pushes back to `pds.halvacoffee.fyi`; confirm upload succeeds (no `pds_upload_failure`, blob/record present in PDS; check `docker logs tranquil-pds` for upload lines/timing).
   - Remote synthetic 1.5MB body test from a remote machine (not the VPS):
     ```
     head -c 1572864 /dev/urandom > /tmp/1.5m.bin
     curl --http1.1 -sS -o /dev/null -w 'http=%{http_version} code=%{http_code} total=%{time_total}s\n' \
       -X POST -H 'content-type: application/octet-stream' --data-binary @/tmp/1.5m.bin \
       https://pds.halvacoffee.fyi/xrpc/com.atproto.repo.uploadBlob
     ```
     Expect `http=1.1`, response in ~1s (was 29-49s or >5min hang over Traefik h2); repeat a few times. (401/400 without auth is fine — body transfer is the measurement.)
   - Confirm `curl --http2` against pds still negotiates `1.1` (fallback), so remote clients use HTTP/1.1.

## Rollback plan (fast, while Traefik is retained)

Traefik is kept running on loopback backup ports with its original labels, `traefik.yml`, and `./traefik/acme/acme.json` untouched, so certs/routers are intact.

Immediate rollback (~5s gap):
```
cd /home/charlotte/server
docker compose stop nginx
# restore original compose (traefik ports 80:80, 443:443, 2096:2096, 2097:2097):
git checkout <pre-nginx-commit> -- docker-compose.yml
docker compose up -d traefik
# optional cleanup of stopped container: docker rm nginx
```
Traefik recreates with 80/443/2096/2097 and serves as before (labels unchanged). Re-run the same per-site curl checks; confirm `docker ps` shows traefik on 0.0.0.0:80/443 and nginx absent/stopped. If rollback happens after the observation window/traefik removal, restore the backed-up old `docker-compose.yml`, `traefik.yml`, and `traefik/acme/acme.json` (archive before cleanup), then `docker compose up -d traefik`.

## Cleanup after observation window (e.g. 7 days stable)

1. Archive offline: old `docker-compose.yml`, `traefik.yml`, `traefik/acme/acme.json` (contains private keys), `/home/charlotte/config.yaml` backup if touched.
2. Remove `traefik` service from server `docker-compose.yml`; remove `traefik.*` labels from `s-ui`, `vaultwarden`, `tranquil-pds` in server compose and from `/home/charlotte/docker-compose.yml` (netbird-server/dashboard), then `docker compose up -d` in both dirs (netbird compose restart only if labels removed; dashboard/server labels can stay harmless but clean up).
3. Remove `traefik.yml` / `traefik/acme` repo files when ready; keep acme.sh cron renewals and `nginx/certs/`.
4. `/home/charlotte/server/cert/` old certbot dirs are expired/unused (expiry Jul 2026) — can remove separately.

## Open items / decisions for parent

- **Traefik dashboard/API**: not externally exposed (no published 8080, no router); nginx has no equivalent. Add internal `stub_status` later if metrics wanted.
- **PDS h2**: deliberately off (the video fix). If h2 is ever wanted for pds, set `http2 on;` in `10-tranquil-pds.conf`; per-server ALPN mixing on :443 is verified to work.
- **netbird trustedHTTPProxies**: stale `172.30.0.10/32` in `/home/charlotte/config.yaml` (not tracked in this repo); unchanged from Traefik days. If netbird needs real client IPs, set it to nginx's backend network/IP.
- **Live-window-only tests**: real netbird gRPC client handshake and real video upload leg must be verified during canary/cutover as above (dummy test + docs only prove nginx side).
- **DNS/Cloudflare**: no DNS changes needed (same host IP/ports); if Cloudflare proxying is enabled in front for any host, real client IP/forwarded headers should be revisited.
