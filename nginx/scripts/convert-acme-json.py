#!/usr/bin/env python3
"""Convert certificates from Traefik's acme.json into the nginx/certs layout.

Optional bootstrap/fallback: the primary plan is nginx/acme/issue-certs.sh
(fresh DNS-01 certs, zero downtime). If you'd rather reuse the certs Traefik
already holds (Traefik's acme.json is mode 600 root, so run this with sudo),
this extracts the matching certificate+key for each nginx server block.

Usage:
    sudo python3 nginx/scripts/convert-acme-json.py \
        [--acme-json /home/charlotte/server/traefik/acme/acme.json] \
        [--out-dir nginx/certs] [--strict]
"""
import argparse
import base64
import json
import os
import sys
from pathlib import Path

# nginx cert directory -> names the certificate must cover.
TARGETS = {
    "pds": {"pds.halvacoffee.fyi", "*.pds.halvacoffee.fyi"},
    "remote": {"remote.halvacoffee.fyi"},
    "netbird": {"netbird.halvacoffee.fyi"},
    "vault": {"vault.halvacoffee.fyi"},
    "s-ui": {"proxy.girldick.pictures"},
}


def entry_names(entry):
    domain = entry.get("domain") or {}
    names = set()
    if domain.get("main"):
        names.add(domain["main"])
    for san in domain.get("sans") or []:
        names.add(san)
    return names


def covers(names, required):
    for req in required:
        if req in names:
            continue
        if req.startswith("*."):
            return False  # an explicit wildcard requirement must match literally
        matched = False
        for name in names:
            if name.startswith("*."):
                suffix = name[1:]  # ".halvacoffee.fyi"
                if req.endswith(suffix) and "." not in req[: -len(suffix)]:
                    matched = True
                    break
        if not matched:
            return False
    return True


def load_certificates(paths):
    entries = []
    for path in paths:
        data = json.loads(Path(path).read_text())
        for resolver, body in data.items():
            for cert in (body or {}).get("Certificates") or []:
                if cert.get("certificate") and cert.get("key"):
                    entries.append((resolver, cert))
    return entries


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--acme-json",
        default="/home/charlotte/server/traefik/acme/acme.json",
        help="Traefik acme.json (readable by root only)",
    )
    parser.add_argument(
        "--out-dir",
        default=str(Path(__file__).resolve().parents[1] / "certs"),
        help="nginx certs directory",
    )
    parser.add_argument("--strict", action="store_true", help="exit 1 if any target has no matching cert")
    args = parser.parse_args()

    try:
        entries = load_certificates([args.acme_json])
    except (OSError, PermissionError, json.JSONDecodeError) as exc:
        print(f"ERROR: cannot read {args.acme_json}: {exc}", file=sys.stderr)
        return 1

    if not entries:
        print("ERROR: no certificates found in acme.json", file=sys.stderr)
        return 1

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    missing = []

    for target, required in TARGETS.items():
        found = None
        for resolver, cert in entries:
            names = entry_names(cert)
            if covers(names, required):
                found = (resolver, cert, names)
                break
        if not found:
            missing.append(target)
            print(f"MISSING {target}: no cert covers {sorted(required)}")
            continue
        resolver, cert, names = found
        cert_pem = base64.b64decode(cert["certificate"])
        key_pem = base64.b64decode(cert["key"])
        target_dir = out_dir / target
        target_dir.mkdir(mode=0o755, exist_ok=True)
        (target_dir / "fullchain.pem").write_bytes(cert_pem)
        os.chmod(target_dir / "fullchain.pem", 0o644)
        (target_dir / "privkey.pem").write_bytes(key_pem)
        os.chmod(target_dir / "privkey.pem", 0o600)
        print(f"OK      {target} <- resolver={resolver} names={sorted(names)}")

    if missing:
        print(f"Missing targets: {', '.join(missing)}", file=sys.stderr)
        return 1 if args.strict else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
