#!/usr/bin/env python3
"""Automated post-cutover (or canary) verification for the nginx reverse proxy.

Connects through TLS with real SNI/cert verification (no -k except the unknown
host check), checks redirects, HSTS, PDS HTTP/1.1-only behaviour, websocket
subscribeRepos upgrade, gRPC path over HTTP/2, etc.

Usage:
    python3 nginx/scripts/verify_sites.py                 # on the VPS, via 127.0.0.1
    python3 nginx/scripts/verify_sites.py --target-ip <public-ip>
    python3 nginx/scripts/verify_sites.py --canary        # nginx on 127.0.0.1:18080/18443/12096/12097
"""
import argparse
import base64
import json
import os
import shutil
import subprocess
import sys

CANARY_MAP = {80: 18080, 443: 18443, 2096: 12096, 2097: 12097}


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
        code, redirect, version = (raw_meta.split("|") + ["", ""])[:3]
        meta = {"code": code, "redirect": redirect, "version": version}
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
    return proc.returncode, proc.stdout, proc.stderr


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--target-ip", default="127.0.0.1")
    ap.add_argument("--canary", action="store_true")
    args = ap.parse_args()
    ip = args.target_ip
    canary = args.canary

    def c(url, host, port, **kw):
        return curl(url, host, port, ip, canary, **kw)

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

    # WebSocket subscribeRepos must upgrade (101), not 404.
    ws_key = base64.b64encode(os.urandom(16)).decode()
    ws_extra = [
        "--http1.1",
        "-H", "Upgrade: websocket",
        "-H", "Connection: Upgrade",
        "-H", "Sec-WebSocket-Version: 13",
        "-H", f"Sec-WebSocket-Key: {ws_key}",
    ]
    r = c(f"https://{host}/xrpc/com.atproto.sync.subscribeRepos", host, 443, extra=ws_extra, max_time=5)
    RES.check(
        "pds subscribeRepos websocket handshake not 404",
        r["status"] in ("101",) or (r["status"] not in ("404", "502", "503", "504") and r["status"] != "000"),
        f"status={r['status']} rc={r['rc']}",
    )

    r = c(f"https://{host}/xrpc/com.atproto.server.describeServer", host, 443, extra=["--http2"])
    RES.check(
        "pds negotiates HTTP/1.1 only (http2 off)",
        r["status"] == "200" and r["version"] == "1.1",
        f"status={r['status']} http_version={r['version']}",
    )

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
    rc, headers, err = curl_headers(
        f"https://{host}/management.ManagementService/GetServerKey",
        host,
        443,
        ip,
        canary,
        extra=[
            "--http2", "-X", "POST",
            "-H", "content-type: application/grpc",
            "-H", "te: trailers",
            "--data-binary", "",
        ],
    )
    status_line = headers.splitlines()[0] if headers else ""
    has_grpc_status = "grpc-status:" in headers.lower()
    RES.check(
        "netbird gRPC management.ManagementService over h2c upstream",
        "200" in status_line and has_grpc_status and "502" not in status_line,
        f"first_line={status_line!r} grpc-status={has_grpc_status} err={err.strip()}",
    )

    # --- vaultwarden ---
    host = "vault.halvacoffee.fyi"
    r = c(f"https://{host}/alive", host, 443)
    RES.check("vaultwarden /alive 200", r["status"] == "200", f"status={r['status']}")
    r = c(f"https://{host}/", host, 443)
    RES.check("vaultwarden / reachable", r["status"] in ("200", "302"), f"status={r['status']}")

    # --- s-ui ---
    host = "proxy.girldick.pictures"
    r = c(f"https://{host}/", host, 443)
    rc, headers, _ = curl_headers(f"https://{host}/", host, 443, ip, canary)
    hsts = "strict-transport-security:" in headers.lower() and "includesubdomains" in headers.lower() and "preload" in headers.lower()
    RES.check("s-ui 443 reachable", r["status"] not in ("000", "502", "503", "504"), f"status={r['status']}")
    RES.check("s-ui 443 HSTS header", hsts, headers.splitlines()[0] if headers else "")

    r = c(f"http://{host}:2096/foo?x=1", host, 2096)
    rc, headers, _ = curl_headers(f"http://{host}:2096/foo?x=1", host, 2096, ip, canary)
    hsts_plain = "strict-transport-security:" in headers.lower()
    RES.check(
        "s-ui :2096 -> 301 :2097",
        r["status"] == "301" and r["redirect"] == "https://proxy.girldick.pictures:2097/foo?x=1",
        f"status={r['status']} location={r['redirect']}",
    )
    RES.check("s-ui :2096 HSTS header", hsts_plain, headers.splitlines()[0] if headers else "")

    r = c(f"https://{host}:2097/", host, 2097)
    rc, headers, _ = curl_headers(f"https://{host}:2097/", host, 2097, ip, canary)
    hsts_2097 = "strict-transport-security:" in headers.lower()
    RES.check("s-ui :2097 reachable", r["status"] not in ("000", "502", "503", "504"), f"status={r['status']}")
    RES.check("s-ui :2097 HSTS header", hsts_2097, headers.splitlines()[0] if headers else "")

    # --- unknown host behaviour ---
    host = "unknown.invalid"
    r = c(f"https://{host}/", host, 443, insecure=True)
    RES.check("unknown host :443 -> 404", r["status"] == "404", f"status={r['status']}")

    print(f"\n{ RES.passed } passed, { RES.failed } failed")
    return 1 if RES.failed else 0


if __name__ == "__main__":
    sys.exit(main())
