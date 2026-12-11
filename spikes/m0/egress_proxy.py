"""M0 spike: a minimal HTTPS CONNECT proxy that logs every destination.

Run it in a container attached to both the internal `bench-egress` network and
a network with internet access. Agent containers on the internal network get
`HTTPS_PROXY=http://<proxy>:3128` and have no other way out, so every host a
CLI contacts shows up in the log, and anything that ignores the proxy fails.

Modes:
  --log-only         allow every CONNECT and log it (used to discover hosts)
  --allow h1,h2,...  allow only these hostnames (exact match), deny the rest;
                     --allow '' denies everything (used for the API-key probe)

This is a spike, not the M1 proxy: no plain-HTTP forwarding, no IP checks
after DNS resolution, and no limits. Standard library only.
"""

from __future__ import annotations

import argparse
import datetime
import json
import select
import socket
import socketserver
import sys

LOG = sys.stdout


def log(event: dict) -> None:
    event["ts"] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    LOG.write(json.dumps(event) + "\n")
    LOG.flush()


class Handler(socketserver.StreamRequestHandler):
    allow: frozenset[str] | None = None  # None means log-only (allow all)

    def handle(self) -> None:
        line = self.rfile.readline(4096).decode("latin-1").strip()
        while True:  # drain request headers
            h = self.rfile.readline(4096)
            if h in (b"\r\n", b"\n", b""):
                break
        parts = line.split()
        if len(parts) != 3 or parts[0] != "CONNECT":
            log({"event": "reject", "reason": "not CONNECT", "line": line[:200]})
            self.wfile.write(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
            return
        host, _, port_s = parts[1].rpartition(":")
        try:
            port = int(port_s)
        except ValueError:
            port = -1
        if port != 443 or (self.allow is not None and host not in self.allow):
            log({"event": "deny", "host": host, "port": port})
            self.wfile.write(b"HTTP/1.1 403 Forbidden\r\n\r\n")
            return
        try:
            upstream = socket.create_connection((host, port), timeout=15)
        except OSError as e:
            log({"event": "error", "host": host, "port": port, "error": str(e)})
            self.wfile.write(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
            return
        log({"event": "allow", "host": host, "port": port})
        self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        self.wfile.flush()
        pipe(self.connection, upstream)


def pipe(a: socket.socket, b: socket.socket) -> None:
    socks = [a, b]
    try:
        while True:
            r, _, x = select.select(socks, [], socks, 300)
            if x or not r:
                return
            for s in r:
                data = s.recv(65536)
                if not data:
                    return
                (b if s is a else a).sendall(data)
    finally:
        b.close()


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


def main() -> None:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--log-only", action="store_true")
    g.add_argument("--allow", help="comma-separated hostnames")
    ap.add_argument("--port", type=int, default=3128)
    args = ap.parse_args()
    Handler.allow = None if args.log_only else frozenset(h for h in args.allow.split(",") if h)
    log({"event": "start", "mode": "log-only" if args.log_only else "allowlist",
         "allow": None if Handler.allow is None else sorted(Handler.allow)})
    with Server(("0.0.0.0", args.port), Handler) as srv:
        srv.serve_forever()


if __name__ == "__main__":
    main()
