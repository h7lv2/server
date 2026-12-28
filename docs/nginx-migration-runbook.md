# Traefik v3.7.5 -> nginx migration runbook

Branch: `nginx-migration` (draft only — do not merge/live-apply without parent go).
Worktree: this branch's repo root. Live stack: `/home/charlotte/server`.
Rollback commit (pre-nginx `main`): **`871046b`**.

## What is drafted here

| Path | Purpose |
| --- | --- |
| `nginx/nginx.conf` | main http block: logs, gzip, Docker DNS resolver + 5s timeout, websocket upgrade map, TLS defaults with **session cache disabled** (no ALPN-pinning resumption across hosts), bounded body limit (16m default), includes `conf.d/*.conf` |
| `nginx/conf.d/00-upstreams.conf` | upstreams for `tranquil-pds:3000`, `netbird-server:80` (separate HTTP/1.1 + h2c groups), `netbird-dashboard:80`, `vaultwarden:80`, `s-ui:2095`, `s-ui:2096`; resolved dynamically via Docker DNS (`resolve` + `zone`, requires nginx >= 1.27.3; pinned image `nginx:1.31.11-alpine`) |
| `nginx/conf.d/10-tranquil-pds.conf` | `pds.halvacoffee.fyi` + `*.pds.halvacoffee.fyi`, `/app/` 302 -> `/app`, `remote.halvacoffee.fyi` 301 -> pds; **HTTP/2 off on PDS**, `client_max_body_size 1g` (matches `max_import_size = 1GiB`) |
| `nginx/conf.d/20-netbird.conf` | netbird gRPC (`/signalexchange.SignalExchange/`, `/management.ManagementService/`) via `grpc_pass grpc://` (h2c), WebSocket `/relay` + `/ws-proxy/`, HTTP `/api` + `/oauth2`, dashboard catch-all; **HTTP/2 on** (gRPC front); header timeout stays 60s default, read/send timeouts 1d |
| `nginx/conf.d/30-vaultwarden.conf` | `vault.halvacoffee.fyi` -> vaultwarden:80; `client_max_body_size 256m`; read/send timeouts 1d |
| `nginx/conf.d/40-s-ui.conf` | `proxy.girldick.pictures` 443 -> s-ui:2095; `:2096` 301 -> `https://host:2097`; `:2097` TLS -> s-ui:2096; exact HSTS `max-age=31536000; includeSubDomains; preload` on all s-ui servers; read/send timeouts 1d |
| `nginx/conf.d/99-default.conf` | `:80` 301 -> https for any host; unknown host `:443` / `:2097` -> 404 (uses pds / s-ui cert, so mismatch warning on unknown SNI) |
| `nginx/snippets/proxy-headers.conf` | Host/X-Real-IP/**X-Forwarded-For `$remote_addr` (overwrite, spoof-safe)**/X-Forwarded-*/Upgrade headers |
| `nginx/snippets/grpc-headers.conf` | gRPC headers (same XFF overwrite + X-Forwarded-Port/X-Scheme) |
| `nginx/acme/issue-certs.sh` | pinned acme.sh (`3.1.8`, git clone tag, `--nocron --noprofile`) + Cloudflare DNS-01 for all 5 cert paths; `--certs-dir`/`CERTS_DIR` override; reads `.env` without printing; verifies 5 pairs and renewal timer; reload hook fails loudly |
| `nginx/acme/reload-nginx.sh` | `--reloadcmd` hook: skip only if nginx container doesn't exist yet; fail if container exists but stopped, `nginx -t` fails, or `nginx -s reload` fails |
| `nginx/acme/systemd/nginx-acme-renew.{service,timer}` | systemd timer running `$HOME/.acme.sh/acme.sh --cron --home ...` daily (host has no cron) |
| `nginx/acme/install-renewal-timer.sh` | installs/enables timer in `/etc/systemd/system` (sudo) and verifies `is-enabled`/`is-active`/`list-timers` |
| `nginx/scripts/convert-acme-json.py` | optional fallback: extract existing Traefik `acme.json` certs into the live `nginx/certs/` (run with sudo; acme.json is mode 600 root) |
| `nginx/scripts/verify_sites.py` | strict post-cutover/canary verification (cert-validating SNI curl checks, exact HSTS, 101+Upgrade websocket, grpc-status 0, TLS session-resumption ALPN check) |
| `docker-compose.yml` | new `nginx` service pinned to `nginx:1.31.11-alpine` with healthcheck, owning 80/443/2096/2097; `traefik` retained on loopback backup ports 18080/18443/12096/12097 for rollback |
| `.gitignore` | ignores `nginx/certs/*` (keeps `.gitkeep`) — **certs are host-local, not in git** |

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
   - per-server mixed `http2 on`/`http2 off` on one `:443` listener verified via SNI (`a.test` HTTP/2, `b.test` HTTP/1.1);
   - **TLS resumption check (B3)**: openssl probe to netbird negotiates ALPN `h2`; `nginx -T` confirms `ssl_session_cache none` + `ssl_session_tickets off`; presenting any saved session to PDS yields a `New` (not reused) handshake, `No ALPN negotiated` / HTTP/1.1, never `h2`.
3. Script checks: `issue-certs.sh` with fake acme.sh (pinned path, `--certs-dir` override, 5 pairs, renewal-timer check fails without timer); `install-renewal-timer.sh` with temp `UNIT_DIR` + fake systemctl; `reload-nginx.sh` all failure modes (missing container skip, stopped/bad-config/reload-fail exit 1, success exit 0); `convert-acme-json.py` synthetic acme.json; `verify_sites.py` compile + canary rollback-port collision exits 2.
4. Not verifiable from worktree: real Cloudflare DNS-01 issuance, real netbird gRPC handshake/auth, and the real video-upload leg — explicitly covered in the live-window checklist below. Netbird combined container docs (docs.netbird.io/selfhosted/external-reverse-proxy) confirm port 80 accepts h2c gRPC + HTTP/WebSocket multiplexed, and our dummy test confirms `grpc_pass grpc://` speaks HTTP/2 to the upstream.

## Certificate plan (ACME) — live path, systemd renewal

**IMPORTANT:** `nginx/certs/` is gitignored. Certificates must be issued/converted into the LIVE
checkout **`/home/charlotte/server/nginx/certs`** before Traefik is stopped. Issuing into a
worktree leaves the live checkout without certs and nginx will fail to start at cutover.

This host has **no cron** (`crontab` absent, `cron.service` inactive), so renewal uses the
systemd timer. Install and verify it FIRST (from the live checkout):
```
cd /home/charlotte/server
sudo bash nginx/acme/install-renewal-timer.sh
systemctl is-enabled nginx-acme-renew.timer
systemctl is-active  nginx-acme-renew.timer
systemctl list-timers --all --no-pager | grep nginx-acme-renew.timer
```
The timer runs daily: `/home/charlotte/.acme.sh/acme.sh --cron --home /home/charlotte/.acme.sh`
(as user `charlotte`, with docker group access for the reload hook).

Primary issuance: **acme.sh 3.1.8 (pinned) with Cloudflare DNS-01** (`CF_DNS_API_TOKEN` already
in `.env`, same token Traefik used; DNS-01 needs no inbound ports so zero downtime). Run from
the LIVE checkout (or pass the live cert dir explicitly):
```
cd /home/charlotte/server
bash nginx/acme/issue-certs.sh
# Alternative from the worktree (the worktree has no .env, so point ENV_FILE at the live one;
# the live checkout must already contain nginx/acme/reload-nginx.sh so the stored --reloadcmd
# points at the live path and survives worktree deletion):
# ENV_FILE=/home/charlotte/server/.env bash nginx/acme/issue-certs.sh \
#   --certs-dir /home/charlotte/server/nginx/certs
```
The script:
- reads `CF_DNS_API_TOKEN`/`EMAIL` from `.env` without printing them;
- installs acme.sh from the pinned tag if missing (`--nocron --noprofile`, no `curl | sh`);
- issues 5 certs matching the Traefik domains:
  - `pds`: `pds.halvacoffee.fyi` + `*.pds.halvacoffee.fyi`
  - `remote`: `remote.halvacoffee.fyi`
  - `netbird`: `netbird.halvacoffee.fyi`
  - `vault`: `vault.halvacoffee.fyi`
  - `s-ui`: `proxy.girldick.pictures` (used by :443 and :2097)
- installs each to `<certs-dir>/<name>/{fullchain,privkey}.pem` with reload command
  `nginx/acme/reload-nginx.sh` (fails loudly if nginx exists and cannot reload; skips only
  when the nginx container does not exist yet);
- verifies all 5 pairs are present and that the systemd timer is enabled+active (or a crontab
  acme.sh entry exists), failing if no renewal schedule is found. **Note:** this renewal check
  runs at the END (after certs are issued/installed), so install the timer first; if the timer
  is missing, certs are issued but the script exits 1 until you install it.
- refuses to run as root/sudo unless ACME_USER=root (acme.sh home is resolved from passwd, not
  `$HOME`, so files stay owned by the systemd timer user); if issuing to a non-live cert dir it
  warns that the stored reload path belongs to that checkout.

Verify certs in the LIVE path before cutover:
```
ls -l /home/charlotte/server/nginx/certs/*/{fullchain,privkey}.pem
for d in pds remote netbird vault s-ui; do
  echo "== $d"; openssl x509 -in /home/charlotte/server/nginx/certs/$d/fullchain.pem -noout -subject -ext subjectAltName -dates
done
```

Fallback / zero-issuance bootstrap (optional): reuse Traefik's existing `acme.json` **into the live certs dir**:
```
cd /home/charlotte/server
sudo python3 nginx/scripts/convert-acme-json.py \
  --acme-json /home/charlotte/server/traefik/acme/acme.json \
  --out-dir /home/charlotte/server/nginx/certs
```
Then still set up acme.sh + the systemd timer for renewals before expiry.

## Pre-flight (Traefik stays live on 80/443; no downtime)

1. Certificates issued into `/home/charlotte/server/nginx/certs` and verified (above).
2. Pre-swap dry checks (in the live checkout, does not publish ports):
   ```
   cd /home/charlotte/server
   docker compose config -q
   for d in pds remote netbird vault s-ui; do
     test -s nginx/certs/$d/fullchain.pem && test -s nginx/certs/$d/privkey.pem \
       || { echo "MISSING certs/$d"; exit 1; }
   done
   docker compose run --rm --no-deps nginx nginx -t
   ```
   (`docker compose run` does not publish service ports by default.)
3. Canary test on loopback-only **canary ports distinct from Traefik's rollback ports**
   (canary 19080/19443/19096/19097 vs Traefik rollback 18080/18443/12096/12097):
   ```
   docker run -d --name nginx-canary --network backend \
     -p 127.0.0.1:19080:80 -p 127.0.0.1:19443:443 \
     -p 127.0.0.1:19096:2096 -p 127.0.0.1:19097:2097 \
     -v "$PWD/nginx/nginx.conf:/etc/nginx/nginx.conf:ro" \
     -v "$PWD/nginx/conf.d:/etc/nginx/conf.d:ro" \
     -v "$PWD/nginx/snippets:/etc/nginx/snippets:ro" \
     -v "$PWD/nginx/certs:/etc/nginx/certs:ro" \
     nginx:1.31.11-alpine
   python3 nginx/scripts/verify_sites.py --canary
   docker rm -f nginx-canary
   ```
   `--canary` is **pre-cutover only**; it defaults to 19080/19443/19096/19097 and accepts
   `--canary-ports 80=...,443=...,2096=...,2097=...`. It refuses Traefik rollback ports
   (18080/18443/12096/12097) and refuses to run if a container named traefik publishes a
   canary port (matched by container name or image). `verify_sites.py` checks cert chains with SNI (LE certs must be valid), all
   redirects, exact HSTS directive, PDS `describeServer`, wildcard handle host,
   `subscribeRepos` 101 + `Upgrade: websocket`, PDS HTTP/1.1-only ALPN, `docker exec <nginx> nginx -T`
   confirming `ssl_session_cache none` + `ssl_session_tickets off`, TLS-resumption probe asserting
   the netbird session is not reused and PDS never negotiates h2, `/app/` redirect, remote alias,
   netbird dashboard over h2 + gRPC `management.ManagementService/GetServerKey` returning
   `grpc-status: 0` over h2c upstream, vaultwarden `/alive`, s-ui root `/` exact 404 `text/plain`
   signature (live s-ui has custom panel/sub paths in its DB), `:2097/sub/test` exact 404 with NO
   `text/html` Content-Type (live s-ui-sub 404 has no Content-Type; nginx default 404 is
   `text/html`), unknown-host 404.
   Also record live Traefik baseline for a few probes to compare after cutover.
4. Confirm ports free before cutover:
   `ss -ltnp | grep -E ':(80|443|2096|2097|18080|18443|12096|12097)\b'`

## Cutover (brief 2-5s gap; DNS unchanged)

Choose a quiet window (active firehose/video uploads/WS clients will briefly disconnect).
All dry checks above MUST pass first. Then:
```
cd /home/charlotte/server
# Recreate traefik on loopback backup ports first (releases 80/443/2096/2097 while
# keeping traefik + its acme.json intact for rollback), then start nginx immediately.
docker compose up -d traefik
docker compose up -d nginx
docker compose ps
docker inspect -f '{{.State.Health.Status}}' nginx
```
Expected: nginx owns `0.0.0.0:80,443,2096,2097`; traefik owns `127.0.0.1:18080,18443,12096,12097`.
If nginx fails to start or is unhealthy, inspect `docker logs nginx` and roll back immediately
(below) — do not leave the host without a reverse proxy.

### Netbird client-IP decision (M3)

`proxy-headers.conf` / `grpc-headers.conf` now **overwrite** `X-Forwarded-For` with
`$remote_addr` (grey-cloud DNS, no upstream proxy). To give netbird real client IPs, set
`/home/charlotte/config.yaml` `server.reverseProxy.trustedHTTPProxies` to nginx's **exact**
backend IP `/32` — never `172.18.0.0/16`, which would let any backend container spoof client IPs:
```
NGINX_IP=$(docker inspect -f '{{(index .NetworkSettings.Networks "backend").IPAddress}}' nginx)
echo "nginx backend IP: $NGINX_IP"
# edit /home/charlotte/config.yaml:
#   server:
#     reverseProxy:
#       trustedHTTPProxies:
#         - "<NGINX_IP>/32"
docker compose -f /home/charlotte/docker-compose.yml restart netbird-server
```
Note nginx's IP is dynamic on the backend network; re-check/update `trustedHTTPProxies` if the
nginx container is recreated. Restarting netbird-server briefly drops VPN peers (they reconnect);
do it in the migration window.

## Post-cutover verification checklist

1. Automated (strict):
   ```
   python3 nginx/scripts/verify_sites.py
   docker logs nginx --tail 100
   ```
   All checks must pass; nginx log should show no upstream/DNS errors.
2. Per-site manual/baseline checks:
   - **PDS**: `curl -sS https://pds.halvacoffee.fyi/xrpc/com.atproto.server.describeServer` -> 200 JSON; wildcard `https://alice.pds.halvacoffee.fyi/xrpc/com.atproto.server.describeServer` -> 200 with cert SAN `*.pds.halvacoffee.fyi`; `subscribeRepos` websocket returns 101 with `Upgrade: websocket` (not 404); `curl -sSI https://pds.halvacoffee.fyi/app/` -> 302 `https://pds.halvacoffee.fyi/app`; `remote.*` -> 301 pds; `http://pds.../x` -> 301 https.
   - **PDS ALPN/resumption**: `curl --http2 -sS -o /dev/null -w '%{http_version}\n' https://pds.halvacoffee.fyi/xrpc/com.atproto.server.describeServer` -> `1.1`. `openssl s_client -connect 127.0.0.1:443 -servername pds.halvacoffee.fyi -alpn h2 </dev/null` must not negotiate h2; verify_sites.py also probes netbird->session->pds resumption.
   - **netbird**: dashboard `https://netbird.halvacoffee.fyi/` -> 200; OAuth/API paths (`/api`, `/oauth2`) reach netbird-server; gRPC `/management.ManagementService/GetServerKey` returns HTTP/2 200 + `grpc-status: 0` (verify script); check dashboard shows peers online and run `netbird status` / connect a client (covers `/ws-proxy/`, `/relay`, gRPC end-to-end); `curl --http2 .../` reports HTTP/2. If clients fail, check `docker logs netbird-server` and nginx error log.
   - **vaultwarden**: `curl -sS -o /dev/null -w '%{http_code}\n' https://vault.halvacoffee.fyi/alive` -> 200; login page loads; browser sync/websocket notifications work (connect/reload client).
   - **s-ui**: `https://proxy.girldick.pictures/` -> exact 404 `content-type: text/plain; charset=utf-8` from s-ui web (its panel/sub paths are customised in `db_sui`, so root is 404 — verify the real configured panel login URL returns 200 and an actual subscription URL works); `curl -sSI http://proxy.girldick.pictures:2096/x` -> 301 `https://proxy.girldick.pictures:2097/x`; `https://proxy.girldick.pictures:2097/sub/test` -> exact 404 from s-ui sub service with no `text/html` Content-Type (nginx default 404 is `text/html`; 502 fails); exact HSTS header `max-age=31536000; includeSubDomains; preload` on 443, 2096, 2097; cert valid on 2097.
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

Traefik is kept running on loopback backup ports with its original labels, `traefik.yml`, and
`./traefik/acme/acme.json` untouched, so certs/routers are intact.

Immediate rollback (~5s gap):
```
cd /home/charlotte/server
docker compose stop nginx && docker rm -f nginx
git checkout 871046b -- docker-compose.yml   # pre-nginx commit: traefik ports 80/443/2096/2097
docker compose up -d traefik
```
Traefik recreates with 80/443/2096/2097 and serves as before (labels unchanged). Re-run the
per-site curl checks; confirm `docker ps` shows traefik on 0.0.0.0:80/443 and nginx gone.
If rollback happens after the observation window/traefik removal, restore the backed-up old
`docker-compose.yml`, `traefik.yml`, and `traefik/acme/acme.json` (archive before cleanup), then
`docker compose up -d traefik`.

## Cleanup after observation window (e.g. 7 days stable)

1. Archive offline: old `docker-compose.yml`, `traefik.yml`, `traefik/acme/acme.json` (contains
   private keys), `/home/charlotte/config.yaml` backup if touched.
2. Remove `traefik` service from server `docker-compose.yml`; remove `traefik.*` labels from
   `s-ui`, `vaultwarden`, `tranquil-pds` in server compose and from `/home/charlotte/docker-compose.yml`
   (netbird-server/dashboard), then `docker compose up -d` in both dirs (netbird compose restart
   only if labels removed).
3. Remove `traefik.yml` / `traefik/acme` repo files when ready; keep acme.sh + the
   `nginx-acme-renew.timer` systemd timer and `nginx/certs/`.
4. `/home/charlotte/server/cert/` old certbot dirs are expired/unused (expiry Jul 2026) — can remove separately.

## Open items / decisions for parent

- **Body limits (M4)**: http default `client_max_body_size 16m`; PDS server `1g` (covers
  `max_import_size = 1GiB` repo imports and large blobs); vaultwarden `256m` (attachments).
  Video push-back bodies are ~1.5MiB. Adjust if a larger blob/import limit is needed.
- **TLS session resumption (B3)**: `ssl_session_cache none; ssl_session_tickets off;` globally
  because PDS (http2 off) and netbird (http2 on) share `:443`; prevents resumed h2 sessions from
  leaking onto PDS. Per-server caches would be the alternative if resumption performance matters.
- **PDS h2**: deliberately off (the video fix). If h2 is ever wanted for pds, set `http2 on;` in
  `10-tranquil-pds.conf`; per-server ALPN mixing on :443 is verified to work.
- **Traefik dashboard/API**: not externally exposed (no published 8080, no router); nginx has
  no equivalent. Add internal `stub_status` later if metrics wanted.
- **netbird ProxyService path**: Traefik never routed `/management.ProxyService/`; nginx matches
  exactly and leaves a commented optional location in `20-netbird.conf` if the reverse-proxy
  feature is ever enabled.
- **Live-window-only tests**: real Cloudflare DNS-01 issuance, real netbird gRPC client handshake,
  and real video upload leg must be verified during canary/cutover as above (dummy tests + docs
  only prove nginx side).
- **DNS/Cloudflare**: no DNS changes needed (grey-cloud, same host IP/ports).
