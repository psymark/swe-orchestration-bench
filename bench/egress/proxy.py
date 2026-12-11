"""Egress allowlist proxy (DESIGN §5.0, §5.1). Runs inside its own hardened container.

Agent containers sit on an --internal Docker network whose only other member is this proxy, and
get HTTPS_PROXY pointing here. The proxy accepts only `CONNECT <host>:443` for hostnames on the
allowlist (exact match), resolves the name itself, refuses unless every address is publicly
routable (no loopback, LAN, link-local, metadata or Docker host addresses), and connects to the
address it checked. Every decision is logged as one JSON line on stdout.

Standard library only; run with `python3 -I`.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import re
import select
import socket
import socketserver
import sys
import threading
import time

HOST_RE = re.compile(
    r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$"
)
MAX_HEAD = 8192
IDLE_TIMEOUT = 1800
MAX_CONNS = 64
_lock = threading.Lock()
_active = 0


def log(rec: dict) -> None:
    rec["ts"] = round(time.time(), 3)
    with _lock:
        sys.stdout.write(json.dumps(rec, sort_keys=True) + "\n")
        sys.stdout.flush()


def public_addresses(host: str) -> tuple[list[str], str | None]:
    """Resolve host; return its addresses, or an error if any address is not public."""
    try:
        infos = socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)
    except OSError as e:
        return [], f"dns-failed: {e.__class__.__name__}"
    addrs = sorted({i[4][0] for i in infos})
    if not addrs:
        return [], "dns-empty"
    for a in addrs:
        ip = ipaddress.ip_address(a)
        if not ip.is_global or ip.is_multicast:
            return [], f"non-public-address {a}"
    return addrs, None


def decide(target: str, allow: frozenset[str]) -> tuple[str, int, str | None]:
    """Parse a CONNECT target and apply the allowlist. Returns (host, port, deny_reason)."""
    host, sep, port_s = target.rpartition(":")
    if not sep or not port_s.isdigit():
        return target, 0, "bad-target"
    host = host.strip("[]").lower().rstrip(".")
    port = int(port_s)
    try:
        ipaddress.ip_address(host)
        return host, port, "ip-literal"
    except ValueError:
        pass
    if not HOST_RE.match(host):
        return host, port, "bad-hostname"
    if port != 443:
        return host, port, "port-not-443"
    if host not in allow:
        return host, port, "not-allowlisted"
    return host, port, None


class Handler(socketserver.BaseRequestHandler):
    allow: frozenset[str] = frozenset()

    def handle(self) -> None:
        global _active
        with _lock:
            if _active >= MAX_CONNS:
                self.request.close()
                return
            _active += 1
        try:
            self._handle()
        finally:
            with _lock:
                _active -= 1

    def _reply(self, code: int, text: str) -> None:
        try:
            self.request.sendall(f"HTTP/1.1 {code} {text}\r\nContent-Length: 0\r\n\r\n".encode())
        except OSError:
            pass

    def _handle(self) -> None:
        c = self.request
        c.settimeout(15)
        head = b""
        try:
            while b"\r\n\r\n" not in head:
                chunk = c.recv(4096)
                if not chunk:
                    return
                head += chunk
                if len(head) > MAX_HEAD:
                    log({"event": "deny", "reason": "header-too-large"})
                    self._reply(431, "Request Header Fields Too Large")
                    return
        except OSError:
            return
        line = head.split(b"\r\n", 1)[0].decode("latin-1")
        parts = line.split()
        client = self.client_address[0]
        if len(parts) != 3 or parts[0] != "CONNECT":
            log(
                {
                    "event": "deny",
                    "client": client,
                    "reason": "method-not-connect",
                    "method": parts[0][:16] if parts else "",
                }
            )
            self._reply(405, "Method Not Allowed")
            return
        host, port, why = decide(parts[1], self.allow)
        if why is None:
            addrs, why = public_addresses(host)
        if why is not None:
            log(
                {"event": "deny", "client": client, "host": host[:253], "port": port, "reason": why}
            )
            self._reply(403, "Forbidden")
            return
        upstream = None
        for a in addrs:
            try:
                upstream = socket.create_connection((a, port), timeout=15)
                break
            except OSError:
                continue
        if upstream is None:
            log(
                {
                    "event": "deny",
                    "client": client,
                    "host": host,
                    "port": port,
                    "reason": "connect-failed",
                }
            )
            self._reply(502, "Bad Gateway")
            return
        t0 = time.time()
        log(
            {
                "event": "allow",
                "client": client,
                "host": host,
                "port": port,
                "ip": upstream.getpeername()[0],
            }
        )
        try:
            c.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            rest = head.split(b"\r\n\r\n", 1)[1]
            if rest:
                upstream.sendall(rest)
            up, down = self._relay(c, upstream)
        finally:
            upstream.close()
        log(
            {
                "event": "close",
                "host": host,
                "bytes_up": up,
                "bytes_down": down,
                "seconds": round(time.time() - t0, 1),
            }
        )

    @staticmethod
    def _relay(a: socket.socket, b: socket.socket) -> tuple[int, int]:
        a.settimeout(None)
        b.settimeout(None)
        up = down = 0
        socks = [a, b]
        while True:
            r, _, x = select.select(socks, [], socks, IDLE_TIMEOUT)
            if x or not r:
                return up, down
            for s in r:
                try:
                    data = s.recv(65536)
                except OSError:
                    return up, down
                if not data:
                    return up, down
                other = b if s is a else a
                try:
                    other.sendall(data)
                except OSError:
                    return up, down
                if s is a:
                    up += len(data)
                else:
                    down += len(data)


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--allow", required=True, help="comma-separated hostnames; empty denies all")
    ap.add_argument("--port", type=int, default=3128)
    args = ap.parse_args()
    allow = frozenset(h.strip().lower() for h in args.allow.split(",") if h.strip())
    bad = [h for h in allow if not HOST_RE.match(h)]
    if bad:
        sys.exit(f"bad allowlist entries: {bad}")
    Handler.allow = allow
    log({"event": "start", "allow": sorted(allow)})
    with Server(("0.0.0.0", args.port), Handler) as srv:  # noqa: S104 - the container's own interfaces
        srv.serve_forever()


if __name__ == "__main__":
    main()
