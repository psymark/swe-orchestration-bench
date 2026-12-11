"""Egress allowlist proxy (DESIGN §5.0, §5.1). Runs inside its own hardened container.

Agent containers sit on an --internal Docker network whose only other member is this proxy, and
get HTTPS_PROXY pointing here. The proxy accepts only `CONNECT <host>:443` for hostnames on the
allowlist (exact match), resolves the name itself, refuses unless every address is publicly
routable (no loopback, LAN, link-local, metadata or Docker host addresses), and connects to the
address it checked. After `200`, the client's first bytes must be a TLS ClientHello whose single
server name (SNI) is the CONNECT host, without Encrypted Client Hello. Otherwise the tunnel closes
before anything reaches the upstream server. Without this check, a client could CONNECT to an
allowed host and then name another site on the same shared front end. Every decision is logged
as one JSON line on stdout; nothing the client sent is ever echoed into the log.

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
MAX_HELLO = 1 << 16  # a ClientHello with post-quantum key shares is a few KiB
MAX_HELLO_READ = MAX_HELLO + 16 * 5 + 16384  # the message, its record headers, one spare record
EXT_SNI = 0x0000
EXT_ECH = 0xFE0D
EXT_ECH_OUTER = 0xFD00
# Every code point that has carried an encrypted server name: ECH and its drafts (0xfe08-0xfe0d,
# ech_outer_extensions 0xfd00) and the older ESNI drafts (0xffce, 0xff02). A front end that still
# honours a draft could route by the hidden name, so all of them are refused.
EXT_ENCRYPTED = frozenset({*range(0xFE08, 0xFE0E), EXT_ECH_OUTER, 0xFFCE, 0xFF02})
HELLO_DEADLINE_S = 30  # the whole ClientHello must arrive within this, however it trickles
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
    if not sep or not re.fullmatch("[0-9]{1,5}", port_s):
        return "", 0, "bad-target"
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


class NeedMore(Exception):
    """The ClientHello hasn't fully arrived yet."""


class EncryptedHello(ValueError):
    """Encrypted Client Hello hides the real server name, so it is refused."""


def client_hello(buf: bytes) -> bytes:
    """The ClientHello handshake message, reassembled from TLS records at the start of buf."""
    body = b""
    i = 0
    while True:
        if len(buf) < i + 5:
            raise NeedMore
        ctype, major, length = buf[i], buf[i + 1], int.from_bytes(buf[i + 3 : i + 5], "big")
        if ctype != 0x16 or major != 3 or not 0 < length <= 16384:
            raise ValueError("not a TLS handshake record")
        if len(buf) < i + 5 + length:
            raise NeedMore
        body += buf[i + 5 : i + 5 + length]
        i += 5 + length
        if len(body) >= 4:
            if body[0] != 1:
                raise ValueError("first handshake message is not a ClientHello")
            need = 4 + int.from_bytes(body[1:4], "big")
            if need > MAX_HELLO:
                raise ValueError("ClientHello too large")
            if len(body) >= need:
                return body[4:need]


def _vec(data: bytes, pos: int, width: int) -> tuple[bytes, int]:
    n = int.from_bytes(data[pos : pos + width], "big")
    end = pos + width + n
    if len(data) < pos + width or end > len(data):
        raise ValueError("truncated ClientHello")
    return data[pos + width : end], end


def server_name(hello: bytes) -> str:
    """The single host_name in the SNI extension. Refuses ECH, duplicates and anything odd."""
    pos = 2 + 32  # legacy_version, random
    _, pos = _vec(hello, pos, 1)  # session id
    _, pos = _vec(hello, pos, 2)  # cipher suites
    _, pos = _vec(hello, pos, 1)  # compression methods
    exts, pos = _vec(hello, pos, 2)
    if pos != len(hello):
        raise ValueError("trailing bytes after extensions")
    names = []
    seen = set()
    p = 0
    while p < len(exts):
        if len(exts) < p + 4:
            raise ValueError("truncated extension")
        etype = int.from_bytes(exts[p : p + 2], "big")
        data, p = _vec(exts, p + 2, 2)
        if etype in seen:
            raise ValueError("duplicate extension")
        seen.add(etype)
        if etype in EXT_ENCRYPTED:
            raise EncryptedHello("encrypted ClientHello")
        if etype == EXT_SNI:
            lst, end = _vec(data, 0, 2)
            if end != len(data):
                raise ValueError("bad server_name extension")
            q = 0
            while q < len(lst):
                kind = lst[q]
                name, q = _vec(lst, q + 1, 2)
                if kind != 0:
                    raise ValueError("unknown server name type")
                names.append(name)
    if len(names) != 1:
        raise ValueError("no SNI" if not names else "several SNI names")
    try:
        return names[0].decode("ascii").lower()
    except UnicodeDecodeError:
        raise ValueError("SNI is not ASCII") from None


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
            # Docker retains stdout before the host can redact it. Never echo request text.
            log({"event": "deny", "client": client, "reason": "method-not-connect"})
            self._reply(405, "Method Not Allowed")
            return
        host, port, why = decide(parts[1], self.allow)
        if why is None:
            addrs, why = public_addresses(host)
        if why is not None:
            log({"event": "deny", "client": client, "reason": why})
            self._reply(403, "Forbidden")
            return
        try:
            c.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
        except OSError:
            return
        hello, why = self._client_hello(head.split(b"\r\n\r\n", 1)[1], host)
        if why is not None:
            # After 200 the only refusal left is closing the tunnel. Nothing reached upstream.
            log({"event": "deny", "client": client, "host": host, "port": port, "reason": why})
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
            upstream.sendall(hello)
            up, down = self._relay(c, upstream)
        except OSError:
            up = down = 0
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

    def _client_hello(self, buf: bytes, host: str) -> tuple[bytes, str | None]:
        """Read until a whole ClientHello has arrived; (bytes read, deny reason or None)."""
        c = self.request
        deadline = time.monotonic() + HELLO_DEADLINE_S
        while True:
            try:
                hello = client_hello(buf)
                break
            except NeedMore:
                pass
            except ValueError:
                return buf, "not-tls-client-hello"
            if len(buf) > MAX_HELLO_READ:
                return buf, "not-tls-client-hello"
            left = deadline - time.monotonic()
            if left <= 0:
                return buf, "no-client-hello"
            try:
                c.settimeout(min(15, left))
                chunk = c.recv(16384)
            except OSError:
                return buf, "no-client-hello"
            if not chunk:
                return buf, "no-client-hello"
            buf += chunk
        try:
            name = server_name(hello)
        except EncryptedHello:
            return buf, "ech"
        except ValueError:
            return buf, "bad-sni"
        if name.rstrip(".") != host:
            return buf, "sni-mismatch"
        return buf, None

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
