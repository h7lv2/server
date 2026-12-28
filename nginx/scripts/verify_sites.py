#!/usr/bin/env python3
"""Automated post-cutover (or canary) verification for the nginx reverse proxy.

Connects through TLS with real SNI/cert verification (no -k except the unknown
host check), checks redirects, HSTS, PDS HTTP/1.1-only behaviour, websocket
subscribeRepos upgrade, gRPC path over HTTP/2, and TLS session-resumption ALPN.

Usage:
    python3 nginx/scripts/verify_sites.py                 # on the VPS, via 127.0.0.1
    python3 nginx/scripts/verify_sites.py --target-ip <public-ip>
    # Pre-cutover canary only: nginx canary bound to 127.0.0.1:19080/19443/19096/19097
    python3 nginx/scripts/verify_sites.py --canary
    python3 nginx/scripts/verify_sites.py --canary \
        --canary-ports 80=19080,443=19443,2096=19096,2097=19097

Canary ports are deliberately distinct from Traefik's rollback ports
(18080/18443/12096/12097); --canary refuses to use those and refuses to probe
a container named traefik.
"""
import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

HTTP_PORTS = (80, 443, 2096, 2097)
DEFAULT_CANARY_MAP = {80: 19080, 443: 19443, 2096: 19096, 2097: 19097}
TRAEFIK_ROLLBACK_PORTS = {18080, 18443, 12096, 12097}
CANARY_MAP = dict(DEFAULT_CANARY_MAP)
EXPECTED_HSTS = "max-age=31536000; includeSubDomains; preload"


class Results:
    def __init__(self):
        self.passed = 0
        self.failed = 0

    def ok(self, label, detail=""):
        self.passed += 1
        print(f"PASS  {label}" + (f" ({detail})" if detail else ""))

    def bad(self, label, detail=""):
        self.failed += 1
        print(f"FAIL  {label}" + (f" — {detail}" if detail else ""))

    def check(self, label, cond, detail=""):
        if cond:
            self.ok(label, detail)
        else:
            self.bad(label, detail)


RES = Results()


def parse_canary_ports(spec):
    mapping = {}
    for item in spec.split(","):
        item = item.strip()
        if not item:
            continue
        if "=" not in item:
            raise ValueError(f"bad port mapping: {item!r} (expected PUBLISHED=HOSTPORT)")
        left, right = item.split("=", 1)
        mapping[int(left.strip())] = int(right.strip())
    missing = [p for p in HTTP_PORTS if p not in mapping]
    if missing:
        raise ValueError(f"--canary-ports missing mappings for: {missing}")
    return mapping


def guard_canary_ports(mapping):
    bad = sorted(set(mapping.values()) & TRAEFIK_ROLLBACK_PORTS)
    if bad:
        raise ValueError(
            f"canary ports {bad} collide with Traefik rollback ports "
            f"{sorted(TRAEFIK_ROLLBACK_PORTS)}; pick distinct canary ports"
        )
    if not shutil.which("docker"):
        return
    try:
        proc = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}}\t{{.Image}}\t{{.Ports}}"],
            capture_output=True, text=True, timeout=10,
        )
    except Exception:
        return
    if proc.returncode != 0:
        return
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        name = parts[0] if len(parts) > 0 else ""
        image = parts[1] if len(parts) > 1 else ""
        ports = parts[2] if len(parts) > 2 else ""
        if "traefik" not in name.lower() and "traefik" not in image.lower():
            continue
        for port in mapping.values():
            if f":{port}->" in ports:
                raise ValueError(
                    f"Traefik container {name!r} ({image}) is publishing canary port {port}; "
                    "--canary would validate Traefik, not nginx"
                )


def curl(url, host, port, target_ip, canary, extra=(), insecure=False, max_time=15):
    args = ["curl", "-sS", "--max-time", str(max_time)]
    if insecure:
        args.append("-k")
    if canary:
        args += ["--connect-to", f"{host}:{port}:{target_ip}:{CANARY_MAP[port]}"]
    else:
        args += ["--resolve", f"{host}:{port}:{target_ip}"]
    args += list(extra)
    args += ["-o", "-", "-w", "\n__META__%{http_code}|%{redirect_url}|%{http_version}"]
    proc = subprocess.run(args + [url], capture_output=True, text=True)
    out = proc.stdout
    meta = {"code": "000", "redirect": "", "version": ""}
    body = out
    if "\n__META__" in out:
        body, raw_meta = out.rsplit("\n__META__", 1)
        fields = (raw_meta.split("|") + ["", "", ""])[:3]
        meta = {"code": fields[0], "redirect": fields[1], "version": fields[2]}
    return {
        "rc": proc.returncode,
        "stderr": proc.stderr.strip(),
        "body": body,
        "status": meta["code"],
        "redirect": meta["redirect"],
        "version": meta["version"],
    }


def curl_headers(url, host, port, target_ip, canary, extra=(), max_time=15):
    args = ["curl", "-sS", "--max-time", str(max_time), "-D", "-", "-o", "/dev/null"]
    if canary:
        args += ["--connect-to", f"{host}:{port}:{target_ip}:{CANARY_MAP[port]}"]
    else:
        args += ["--resolve", f"{host}:{port}:{target_ip}"]
    proc = subprocess.run(args + list(extra) + [url], capture_output=True, text=True)
    return proc.returncode, proc.stdout.replace("\r", ""), proc.stderr


def header_values(headers, name):
    vals = []
    for line in headers.replace("\r", "").splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            if k.strip().lower() == name.lower():
                vals.append(v.strip())
    return vals


def hsts_exact(headers):
    vals = header_values(headers, "strict-transport-security")
    return len(vals) > 0 and all(v == EXPECTED_HSTS for v in vals), vals


def openssl_probe(target_ip, port, servername, alpn="h2", sess_in=None, sess_out=None, timeout=12):
    cmd = [
        "openssl", "s_client",
        "-connect", f"{target_ip}:{port}",
        "-servername", servername,
        "-alpn", alpn,
    ]
    if sess_in:
        cmd += ["-sess_in", sess_in]
    if sess_out:
        cmd += ["-sess_out", sess_out]
    out = ""
    # s_client output can contain non-UTF-8 bytes (raw session data); capture
    # bytes and decode leniently instead of text=True, which raises mid-stream.
    for attempt in range(3):
        try:
            proc = subprocess.run(cmd, input=b"", capture_output=True, timeout=timeout)
            out = (proc.stdout + proc.stderr).decode("utf-8", errors="replace")
            if "ALPN protocol:" in out or "No ALPN negotiated" in out:
                return out
        except Exception as exc:
            out = f"ERROR {exc}"
    return out


def alpn_of(output):
    m = re.search(r"ALPN protocol:\s*(\S+)", output)
    if m:
        return m.group(1)
    if "No ALPN negotiated" in output:
        return "none"
    return "unknown"


def nginx_config_check(container):
    try:
        proc = subprocess.run(
            ["docker", "exec", container, "nginx", "-T"],
            capture_output=True, text=True, timeout=10,
        )
    except Exception as exc:
        return False, f"docker exec {container} nginx -T failed: {exc}"
    out = proc.stdout + proc.stderr
    cache_none = bool(re.search(r"^\s*ssl_session_cache\s+none\s*;", out, re.M))
    tickets_off = bool(re.search(r"^\s*ssl_session_tickets\s+off\s*;", out, re.M))
    return (
        proc.returncode == 0 and cache_none and tickets_off,
        f"rc={proc.returncode} ssl_session_cache_none={cache_none} ssl_session_tickets_off={tickets_off}",
    )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--target-ip", default="127.0.0.1")
    ap.add_argument("--canary", action="store_true")
    ap.add_argument(
        "--canary-ports",
        default=",".join(f"{p}={DEFAULT_CANARY_MAP[p]}" for p in HTTP_PORTS),
        help="comma-separated PUBLISHED=HOSTPORT mappings (80=19080,443=19443,2096=19096,2097=19097)",
    )
    ap.add_argument(
        "--nginx-container",
        default=None,
        help="docker container to inspect with nginx -T (default: nginx, or nginx-canary with --canary)",
    )
    args = ap.parse_args()
    ip = args.target_ip
    canary = args.canary

    global CANARY_MAP
    if canary:
        try:
            CANARY_MAP = parse_canary_ports(args.canary_ports)
            guard_canary_ports(CANARY_MAP)
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2

    def c(url, host, port, **kw):
        return curl(url, host, port, ip, canary, **kw)

    # Prove the running config actually disables session cache/tickets instead
    # of relying on a vacuous resumption check.
    nginx_container = args.nginx_container or ("nginx-canary" if canary else "nginx")
    cfg_ok, cfg_detail = nginx_config_check(nginx_container)
    RES.check(
        f"nginx -T in {nginx_container} has ssl_session_cache none + ssl_session_tickets off",
        cfg_ok,
        cfg_detail,
    )

    # --- :80 redirects for every host ---
    for host in [
        "pds.halvacoffee.fyi",
        "alice.pds.halvacoffee.fyi",
        "remote.halvacoffee.fyi",
        "netbird.halvacoffee.fyi",
        "vault.halvacoffee.fyi",
        "proxy.girldick.pictures",
    ]:
        r = c(f"http://{host}/path?x=1", host, 80)
        RES.check(
            f":80 redirect {host}",
            r["status"] == "301" and r["redirect"] == f"https://{host}/path?x=1",
            f"status={r['status']} location={r['redirect']}",
        )

    # --- PDS ---
    host = "pds.halvacoffee.fyi"
    r = c(f"https://{host}/xrpc/com.atproto.server.describeServer", host, 443)
    ok_json = False
    try:
        ok_json = isinstance(json.loads(r["body"]).get("did"), str)
    except Exception:
        pass
    RES.check("pds describeServer 200 JSON", r["status"] == "200" and ok_json, f"status={r['status']}")

    alias_host = "alice.pds.halvacoffee.fyi"
    r = c(f"https://{alias_host}/xrpc/com.atproto.server.describeServer", alias_host, 443)
    RES.check(
        "wildcard *.pds handle host 200 (SAN ok)",
        r["status"] == "200" and '"did"' in r["body"],
        f"status={r['status']}",
    )

    # WebSocket subscribeRepos must upgrade with 101 + Upgrade: websocket.
    ws_key = base64.b64encode(os.urandom(16)).decode()
    ws_extra = [
        "--http1.1",
        "-H", "Upgrade: websocket",
        "-H", "Connection: Upgrade",
        "-H", "Sec-WebSocket-Version: 13",
        "-H", f"Sec-WebSocket-Key: {ws_key}",
    ]
    rc, ws_headers, ws_err = curl_headers(
        f"https://{host}/xrpc/com.atproto.sync.subscribeRepos",
        host, 443, ip, canary, extra=ws_extra, max_time=5,
    )
    first_line = ws_headers.splitlines()[0] if ws_headers else ""
    upgrade_vals = header_values(ws_headers, "upgrade")
    RES.check(
        "pds subscribeRepos websocket 101 + Upgrade: websocket",
        " 101 " in f" {first_line} " and any(v.lower() == "websocket" for v in upgrade_vals),
        f"first_line={first_line!r} upgrade={upgrade_vals} rc={rc} err={ws_err.strip()}",
    )

    r = c(f"https://{host}/xrpc/com.atproto.server.describeServer", host, 443, extra=["--http2"])
    RES.check(
        "pds negotiates HTTP/1.1 only (http2 off)",
        r["status"] == "200" and r["version"] == "1.1",
        f"status={r['status']} http_version={r['version']}",
    )

    # B3 regression check: obtain a TLS session via netbird (ALPN h2) and try to
    # reuse it against PDS; resumed sessions pin ALPN, so it must never yield h2.
    tls_port = CANARY_MAP[443] if canary else 443
    sess_path = None
    try:
        fd, sess_path = tempfile.mkstemp(prefix="netbird-sess-")
        os.close(fd)
        os.unlink(sess_path)  # let openssl create it if it saves a session
        nb_out = openssl_probe(ip, tls_port, "netbird.halvacoffee.fyi", "h2", sess_out=sess_path)
        nb_alpn = alpn_of(nb_out)
        RES.check(
            "netbird offers ALPN h2 (openssl probe)",
            nb_alpn == "h2",
            f"alpn={nb_alpn}",
        )
        sess_saved = os.path.exists(sess_path) and os.path.getsize(sess_path) > 0
        pds_out = openssl_probe(
            ip, tls_port, "pds.halvacoffee.fyi", "h2",
            sess_in=sess_path if sess_saved else None,
        )
        pds_alpn = alpn_of(pds_out)
        reused = "Reused" in pds_out
        RES.check(
            "pds cannot resume netbird h2 TLS session as h2",
            pds_alpn in ("http/1.1", "none") and not reused,
            f"pds_alpn={pds_alpn} reused={reused} session_saved={sess_saved}",
        )
    finally:
        if sess_path and os.path.exists(sess_path):
            os.unlink(sess_path)

    r = c(f"https://{host}/app/", host, 443)
    RES.check(
        "pds /app/ -> 302 /app",
        r["status"] == "302" and r["redirect"] == "https://pds.halvacoffee.fyi/app",
        f"status={r['status']} location={r['redirect']}",
    )
    r = c(f"https://{host}/app", host, 443)
    RES.check("pds /app 200", r["status"] == "200", f"status={r['status']}")

    # --- remote alias ---
    host = "remote.halvacoffee.fyi"
    r = c(f"https://{host}/xrpc/com.atproto.server.describeServer?x=1", host, 443)
    RES.check(
        "remote alias 301 -> pds",
        r["status"] == "301"
        and r["redirect"] == "https://pds.halvacoffee.fyi/xrpc/com.atproto.server.describeServer?x=1",
        f"status={r['status']} location={r['redirect']}",
    )

    # --- netbird ---
    host = "netbird.halvacoffee.fyi"
    r = c(f"https://{host}/", host, 443, extra=["--http2"])
    RES.check(
        "netbird dashboard 200 over h2",
        r["status"] == "200" and r["version"] == "2",
        f"status={r['status']} http_version={r['version']}",
    )
    # A non-client-streaming gRPC call must carry a framed request message:
    # 1-byte compressed flag + 4-byte big-endian length, then the message.
    # An empty body is "no message" and correctly returns grpc-status 13.
    fd, grpc_body = tempfile.mkstemp(prefix="grpc-frame-")
    os.write(fd, b"\x00\x00\x00\x00\x00")
    os.close(fd)
    rc, grpc_headers, grpc_err = curl_headers(
        f"https://{host}/management.ManagementService/GetServerKey",
        host,
        443,
        ip,
        canary,
        extra=[
            "--http2", "-X", "POST",
            "-H", "content-type: application/grpc",
            "-H", "te: trailers",
            "--data-binary", f"@{grpc_body}",
        ],
    )
    os.unlink(grpc_body)
    status_line = grpc_headers.splitlines()[0] if grpc_headers else ""
    grpc_status_vals = header_values(grpc_headers, "grpc-status")
    RES.check(
        "netbird gRPC management.ManagementService grpc-status 0 over h2c upstream",
        "200" in status_line and grpc_status_vals == ["0"],
        f"first_line={status_line!r} grpc-status={grpc_status_vals} err={grpc_err.strip()}",
    )

    # --- vaultwarden ---
    host = "vault.halvacoffee.fyi"
    r = c(f"https://{host}/alive", host, 443)
    RES.check("vaultwarden /alive 200", r["status"] == "200", f"status={r['status']}")
    r = c(f"https://{host}/", host, 443)
    RES.check("vaultwarden / reachable", r["status"] in ("200", "302"), f"status={r['status']}")

    # --- s-ui ---
    # NOTE: live s-ui has customised webPath/subPath in its DB (not in this
    # repo), so / and /sub/test return s-ui's exact 404 text/plain signature
    # (an nginx default 404 is text/html). Check the real configured panel and
    # subscription URLs manually after cutover as well.
    host = "proxy.girldick.pictures"
    r = c(f"https://{host}/", host, 443)
    rc, headers, _ = curl_headers(f"https://{host}/", host, 443, ip, canary)
    hsts_ok, hsts_vals = hsts_exact(headers)
    ct_vals = header_values(headers, "content-type")
    RES.check(
        "s-ui 443 / exact 404 (s-ui text/plain signature, not nginx default)",
        r["status"] == "404" and any("text/plain" in v.lower() for v in ct_vals),
        f"status={r['status']} content-type={ct_vals}",
    )
    RES.check("s-ui 443 exact HSTS", hsts_ok, f"values={hsts_vals}")

    r = c(f"http://{host}:2096/foo?x=1", host, 2096)
    rc, headers, _ = curl_headers(f"http://{host}:2096/foo?x=1", host, 2096, ip, canary)
    hsts_plain_ok, hsts_plain_vals = hsts_exact(headers)
    RES.check(
        "s-ui :2096 -> 301 :2097",
        r["status"] == "301" and r["redirect"] == "https://proxy.girldick.pictures:2097/foo?x=1",
        f"status={r['status']} location={r['redirect']}",
    )
    RES.check("s-ui :2096 exact HSTS", hsts_plain_ok, f"values={hsts_plain_vals}")

    r = c(f"https://{host}:2097/sub/test", host, 2097)
    rc, headers, _ = curl_headers(f"https://{host}:2097/sub/test", host, 2097, ip, canary)
    hsts_2097_ok, hsts_2097_vals = hsts_exact(headers)
    ct_vals_2097 = header_values(headers, "content-type")
    RES.check(
        "s-ui :2097 /sub/test exact 404 (not nginx text/html 404)",
        r["status"] == "404" and not any("text/html" in v.lower() for v in ct_vals_2097),
        f"status={r['status']} content-type={ct_vals_2097}",
    )
    RES.check("s-ui :2097 exact HSTS", hsts_2097_ok, f"values={hsts_2097_vals}")

    # --- unknown host behaviour ---
    host = "unknown.invalid"
    r = c(f"https://{host}/", host, 443, insecure=True)
    RES.check("unknown host :443 -> 404", r["status"] == "404", f"status={r['status']}")

    print(f"\n{RES.passed} passed, {RES.failed} failed")
    return 1 if RES.failed else 0


if __name__ == "__main__":
    sys.exit(main())
