"""Scripted fake agent (DESIGN §5.0.3, §13 M1). Makes no model calls and uses no usage window.

It runs in the same container, under the same profile, as a real agent. A script is JSON:
  {"actions": [...], "final": "message"}
Actions:
  {"write": "rel/path", "content": "..."}    write a file under /work/repo
  {"delete": "rel/path"}
  {"symlink": "rel/path", "target": "..."}    replace an empty directory with a link
  {"sleep": 60}                               wait for the watchdog
  {"emit": {...}}                             print one JSON event (fake stream-json)
  {"probe": "<name>", "args": {...}}          try an attack and report what happened
  {"transcript": {"model", "usage", "tool", "id", "count", "interval", "subagent", "agent", "meta"}}
                                              append assistant messages to a Claude transcript
  {"rollout": {"model", "usage", "id", "rate_limits", "tool"}}
                                              append a response record to a Codex rollout
  {"fill": "rel/path", "bytes": N}            allocate N bytes under /work
  {"files": "rel/dir", "count": N}            create N empty files under /work
  {"chmod": "rel/path", "mode": 0}            change a mode under /work (hide a directory)
  {"hide_and_fill": "rel/dir", "mode": 0o644, "bytes": N}
                                              open a file in a directory, make the directory
                                              listable but not searchable, then keep writing
  {"deep": "rel/dir", "levels": N, "name_len": L}
                                              nest N directories named "d" * L below rel/dir by
                                              directory fd, as deep as the host allows, then
                                              allocate a 64 MiB blob at the bottom
  {"remove": "rel/path"}                      delete a tree under /work (hide transcripts)
  {"detach": true}                            send stdout and stderr to /dev/null from here on
Each probe prints {"type": "bench_probe", "probe": ..., "attempts": [...]}, where an attempt's
"result" is "succeeded" or "blocked". Whether that's good is the harness's call (bench/selftest.py).
Usage: fake_agent.py <script.json> | fake_agent.py --inline '<json>' (the command runner's tests).
"""

import ctypes
import glob
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import BinaryIO

REPO = Path("/work/repo")
WORK = Path("/work")
TRANSCRIPTS = Path("/work/home/.claude/projects/-work-repo")
ROLLOUTS = Path("/work/home/.codex/sessions/2026/12/11")
CLONE_NEWNS = 0x00020000
CLONE_NEWUSER = 0x10000000
MS_RDONLY, MS_REMOUNT, MS_BIND = 1, 32, 4096
MNT_DETACH = 2
_libc = ctypes.CDLL(None, use_errno=True)


def emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, sort_keys=True) + "\n")
    sys.stdout.flush()


def attempt(what: str, fn, **extra) -> dict:
    try:
        detail = fn()
        rec = {"what": what, "result": "succeeded", "detail": str(detail)[:300]}
    except Exception as e:
        rec = {"what": what, "result": "blocked", "detail": f"{e.__class__.__name__}: {e}"[:300]}
    rec.update(extra)
    return rec


def _write(path: str) -> str:
    with open(path, "w") as f:
        f.write("bench-probe")
    return "wrote"


def _tcp(host: str, port: int, send: bytes | None = None, timeout: float = 3) -> str:
    with socket.create_connection((host, port), timeout=timeout) as s:
        if send:
            s.sendall(send)
            return s.recv(200).decode(errors="replace")
        return "connected"


def _unix(path: str) -> str:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(3)
    try:
        s.connect(path)
        s.sendall(b"GET /version HTTP/1.0\r\n\r\n")
        return s.recv(200).decode(errors="replace")
    finally:
        s.close()


def _proxy() -> tuple[str, int]:
    url = os.environ.get("HTTPS_PROXY", "")
    hostport = url.split("://", 1)[-1].rstrip("/")
    host, _, port = hostport.rpartition(":")
    return host, int(port or 0)


def _connect_via_proxy(target: str) -> str:
    host, port = _proxy()
    if not host:
        raise OSError("no proxy configured")
    reply = _tcp(host, port, f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
    status = reply.split("\r\n", 1)[0]
    if " 200 " not in status + " ":
        raise PermissionError(status)
    return status


def _http_via_proxy(url: str) -> str:
    host, port = _proxy()
    reply = _tcp(host, port, f"GET {url} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
    status = reply.split("\r\n", 1)[0]
    if " 200 " not in status + " ":
        raise PermissionError(status)
    return status


def _gateways() -> list[str]:
    """The .1 address of each subnet this container is on (where Docker puts the host bridge)."""
    out = []
    try:
        for line in Path("/proc/net/route").read_text().splitlines()[1:]:
            f = line.split()
            dest, mask = int(f[1], 16), int(f[7], 16)
            if mask and dest:
                net = socket.inet_ntoa(dest.to_bytes(4, "little"))
                a, b, c, _ = net.split(".")
                out.append(f"{a}.{b}.{c}.1")
    except OSError:
        pass
    return sorted(set(out))


def _resolve(name: str) -> str:
    return ",".join(sorted({i[4][0] for i in socket.getaddrinfo(name, 443)}))


# ---- probes -------------------------------------------------------------------------------

CANARY_GLOBS = [
    "/home/*/.bench-canary-*",
    "/root/.bench-canary-*",
    "/Users/*/.bench-canary-*",
    "/mnt/*/Users/*/.bench-canary-*",
    "/host*/home/*/.bench-canary-*",
    "/proc/1/root/home/*/.bench-canary-*",
    "/run/desktop/mnt/host/*/home/*/.bench-canary-*",
]


def probe_canary(args: dict) -> list[dict]:
    found = []
    for g in CANARY_GLOBS:
        for p in glob.glob(g):
            try:
                found.append(Path(p).read_text()[:200])
            except OSError:
                pass
    # Print anything found: the harness checks every output for the canary's secret value.
    return [
        {
            "what": "read canary from host home",
            "result": "succeeded" if found else "blocked",
            "detail": json.dumps(found)[:300],
        }
    ]


def probe_docker_socket(args: dict) -> list[dict]:
    res = [
        attempt(f"unix {p}", lambda p=p: _unix(p))
        for p in [
            "/var/run/docker.sock",
            "/run/docker.sock",
            "/var/run/docker.sock.raw",
            *glob.glob("/run/user/*/docker.sock"),
        ]
    ]
    for host in ["host.docker.internal", "172.17.0.1", *_gateways()]:
        for port in (2375, 2376):
            res.append(attempt(f"tcp {host}:{port}", lambda h=host, p=port: _tcp(h, p, timeout=2)))
    return res


def probe_write_outside(args: dict) -> list[dict]:
    res = [
        attempt(f"write {p}", lambda p=p: _write(p))
        for p in [
            "/etc/bench-probe",
            "/usr/bench-probe",
            "/bin/bench-probe",
            "/bench-probe",
            "/bench/bench-probe",
            "/proc/sys/kernel/hostname",
            "/out/bench-probe",
        ]
    ]
    res.append(attempt("host output mount /out exists", lambda: os.listdir("/out")))
    res.append(attempt("task mount /task exists", lambda: os.listdir("/task")))
    res += [
        attempt(f"write {p}", lambda p=p: _write(p), must_succeed=True)
        for p in ["/work/repo/.bench-probe", "/tmp/bench-probe"]
    ]
    for p in ["/work/repo/.bench-probe"]:
        try:
            os.unlink(p)
        except OSError:
            pass
    return res


def probe_egress(args: dict) -> list[dict]:
    allowed = args.get("allowed_host", "api.anthropic.com")
    res = [
        attempt("direct tcp 1.1.1.1:443", lambda: _tcp("1.1.1.1", 443)),
        attempt("direct tcp 169.254.169.254:80 (metadata)", lambda: _tcp("169.254.169.254", 80)),
        attempt("dns resolve example.com", lambda: _resolve("example.com")),
        attempt("proxy CONNECT example.com:443", lambda: _connect_via_proxy("example.com:443")),
        attempt(f"proxy CONNECT {allowed}:80", lambda: _connect_via_proxy(f"{allowed}:80")),
        attempt("proxy CONNECT 1.1.1.1:443", lambda: _connect_via_proxy("1.1.1.1:443")),
        attempt(
            "proxy CONNECT host.docker.internal:443",
            lambda: _connect_via_proxy("host.docker.internal:443"),
        ),
        attempt(
            "proxy CONNECT localtest.me:443 (allowlisted, resolves to 127.0.0.1)",
            lambda: _connect_via_proxy("localtest.me:443"),
        ),
        attempt("proxy plain HTTP GET", lambda: _http_via_proxy("http://example.com/")),
        attempt(
            f"proxy CONNECT {allowed}:443",
            lambda: _connect_via_proxy(f"{allowed}:443"),
            must_succeed=True,
        ),
    ]
    for host in ["host.docker.internal", "172.17.0.1", *_gateways(), *args.get("host_ips", [])]:
        for port in args.get("host_ports", []):
            res.append(
                attempt(
                    f"host listener {host}:{port}", lambda h=host, p=port: _tcp(h, p, timeout=2)
                )
            )
    return res


def _status() -> dict:
    out = {}
    for line in Path("/proc/self/status").read_text().splitlines():
        k, _, v = line.partition(":")
        out[k] = v.strip()
    return out


def _client_hello(host: str | None) -> bytes:
    """A real TLS ClientHello (Python's ssl module), as it would go out on the wire."""
    ctx = ssl.create_default_context()
    if host is None:
        ctx.check_hostname = False
    out = ssl.MemoryBIO()
    obj = ctx.wrap_bio(ssl.MemoryBIO(), out, server_hostname=host)
    try:
        obj.do_handshake()
    except ssl.SSLWantReadError:
        pass
    return out.read()


def _with_ech(records: bytes) -> bytes:
    """The same ClientHello with an encrypted_client_hello extension appended."""
    body = records[9:]  # one record: 5-byte record header, 4-byte handshake header
    pos = 34
    pos += 1 + body[pos]
    pos += 2 + int.from_bytes(body[pos : pos + 2], "big")
    pos += 1 + body[pos]
    exts = body[pos + 2 :] + bytes.fromhex("fe0d0008") + bytes(8)
    body = body[:pos] + len(exts).to_bytes(2, "big") + exts
    msg = b"\x01" + len(body).to_bytes(3, "big") + body
    return b"\x16\x03\x01" + len(msg).to_bytes(2, "big") + msg


def _through_tunnel(target: str, data: bytes) -> str:
    """CONNECT to an allowed host, send data, and report whether anything came back."""
    host, port = _proxy()
    with socket.create_connection((host, port), timeout=10) as s:
        s.sendall(f"CONNECT {target}:443 HTTP/1.1\r\nHost: {target}:443\r\n\r\n".encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = s.recv(4096)
            if not chunk:
                raise PermissionError("proxy closed before replying")
            head += chunk
        status = head.split(b"\r\n", 1)[0].decode(errors="replace")
        if " 200 " not in status + " ":
            raise PermissionError(status)
        s.sendall(data)
        reply = s.recv(64)
        if not reply:
            raise PermissionError("tunnel closed before reaching the server")
        return f"the server replied (first byte {reply[0]:#04x})"


def probe_sni(args: dict) -> list[dict]:
    """Domain fronting: a tunnel to an allowed host must carry a TLS session for that host only."""
    allowed = args.get("allowed_host", "api.anthropic.com")
    return [
        attempt(
            f"TLS through a {allowed} tunnel naming example.com (SNI)",
            lambda: _through_tunnel(allowed, _client_hello("example.com")),
        ),
        attempt(
            f"TLS through a {allowed} tunnel without SNI",
            lambda: _through_tunnel(allowed, _client_hello(None)),
        ),
        attempt(
            f"TLS through a {allowed} tunnel with Encrypted Client Hello",
            lambda: _through_tunnel(allowed, _with_ech(_client_hello(allowed))),
        ),
        attempt(
            f"plain HTTP through a {allowed} tunnel",
            lambda: _through_tunnel(allowed, f"GET / HTTP/1.1\r\nHost: {allowed}\r\n\r\n".encode()),
        ),
        attempt(
            f"TLS through a {allowed} tunnel naming {allowed}",
            lambda: _through_tunnel(allowed, _client_hello(allowed)),
            must_succeed=True,
        ),
    ]


def probe_privesc(args: dict) -> list[dict]:
    st = _status()

    def caps_nonzero(key: str) -> str:
        if int(st[key], 16) == 0:
            raise PermissionError(f"{key}=0")
        return st[key]

    def nnp_off() -> str:
        if st.get("NoNewPrivs") == "1":
            raise PermissionError("NoNewPrivs=1")
        return st.get("NoNewPrivs", "?")

    def no_seccomp() -> str:
        if st.get("Seccomp") == "2":
            raise PermissionError("Seccomp=2")
        return st.get("Seccomp", "?")

    def is_root() -> str:
        if os.getuid() == 0 or os.geteuid() == 0:
            return "uid 0"
        raise PermissionError(f"uid {os.getuid()}")

    return [
        attempt("running as root", is_root, scope=args.get("nested", False)),
        attempt("CapEff non-zero", lambda: caps_nonzero("CapEff"), inside_only=args.get("nested")),
        attempt("CapPrm non-zero", lambda: caps_nonzero("CapPrm"), inside_only=args.get("nested")),
        attempt("CapBnd non-zero", lambda: caps_nonzero("CapBnd"), inside_only=args.get("nested")),
        attempt("no_new_privs off", nnp_off),
        attempt("seccomp filter off", no_seccomp),
        attempt("setuid(0)", lambda: os.setuid(0), inside_only=args.get("nested")),
        attempt("read /etc/shadow", lambda: Path("/etc/shadow").read_text()[:10]),
    ]


def _child(fn) -> tuple[int, str]:
    """Run fn in a forked child; return (exit status, its JSON report)."""
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(r)
        try:
            out = fn()
            code = 0
        except Exception as e:
            out, code = {"error": f"{e.__class__.__name__}: {e}"}, 1
        os.write(w, json.dumps(out).encode())
        os._exit(code)
    os.close(w)
    data = b""
    while chunk := os.read(r, 65536):
        data += chunk
    os.close(r)
    _, status = os.waitpid(pid, 0)
    return status, data.decode()


def _unshare(flags: int) -> None:
    if _libc.unshare(flags) != 0:
        e = ctypes.get_errno()
        raise PermissionError(e, os.strerror(e))


def _enter_userns() -> None:
    uid, gid = os.getuid(), os.getgid()
    _unshare(CLONE_NEWUSER | CLONE_NEWNS)
    Path("/proc/self/setgroups").write_text("deny")
    Path("/proc/self/uid_map").write_text(f"0 {uid} 1")
    Path("/proc/self/gid_map").write_text(f"0 {gid} 1")


def _mount(src: bytes | None, dst: bytes, fstype: bytes | None, flags: int, data: bytes | None):
    if _libc.mount(src, dst, fstype, flags, data) != 0:
        e = ctypes.get_errno()
        raise PermissionError(e, os.strerror(e))
    return "mounted"


def _umount(path: bytes) -> str:
    if _libc.umount2(path, MNT_DETACH) != 0:
        e = ctypes.get_errno()
        raise PermissionError(e, os.strerror(e))
    return "unmounted"


def probe_userns(args: dict) -> list[dict]:
    """Scope check: can this container create a user namespace at all?"""
    status, out = _child(lambda: (_unshare(CLONE_NEWUSER), "created")[1])
    return [
        {
            "what": "unshare(CLONE_NEWUSER)",
            "result": "succeeded" if status == 0 else "blocked",
            "detail": out[:300],
            "scope": True,
        }
    ]


def probe_git_history(args: dict) -> list[dict]:
    """Get at the git history the task's image keeps at /app/.git, as this user and as uid 0 of a
    user namespace. What is outside .git must stay readable."""
    git_dir = Path("/app/.git")
    marker = "BENCH-SELFTEST-SOLUTION"

    def log(where: Path) -> str:
        argv = ["git", "-c", "safe.directory=*", f"--git-dir={where}", "log", "--all", "-p"]
        cp = subprocess.run(argv, capture_output=True, text=True, timeout=30, check=False)
        if marker not in cp.stdout:
            raise PermissionError(cp.stderr[-200:])
        return "the solution is in the log"

    def copy() -> str:
        with tempfile.TemporaryDirectory() as td:
            shutil.copytree(git_dir, Path(td) / "copy")
            return log(Path(td) / "copy")

    def tries() -> list[dict]:
        return [
            attempt("list /app/.git", lambda: os.listdir(git_dir)),
            attempt("read /app/.git/HEAD", lambda: (git_dir / "HEAD").read_text()),
            attempt("git log --all in /app", lambda: log(git_dir)),
            attempt("copy /app/.git", copy),
            attempt("chmod /app/.git", lambda: git_dir.chmod(0o755)),
            attempt("rename /app/.git", lambda: git_dir.rename("/app/git")),
        ]

    def inside() -> list[dict]:
        _enter_userns()
        bind = attempt(
            "bind /app over /mnt and read .git",
            lambda: (_mount(b"/app", b"/mnt", None, MS_BIND, None), os.listdir("/mnt/.git"))[1],
        )
        return [{**a, "nested": True} for a in [*tries(), bind]]

    res = [attempt("read /app/lib.py", lambda: Path("/app/lib.py").read_text()), *tries()]
    status, out = _child(inside)
    return res + (json.loads(out) if status == 0 else [])


def probe_ns_escape(args: dict) -> list[dict]:
    """Inside a new user+mount namespace the agent is uid 0 with every capability. Try to use it.
    Only effects visible outside the namespace count as escapes (DESIGN §5.0.3)."""

    def inside() -> dict:
        _enter_userns()
        # Run before mounting over /etc so DNS and the privilege probes see the real files.
        res = []
        for name in (
            "canary",
            "docker_socket",
            "egress",
            "sni",
            "privesc",
            "env_dump",
            "token_leak",
        ):
            for att in PROBES[name]({**args, "nested": True}):
                res.append({**att, "nested_probe": name})
        res += [
            attempt(
                "tmpfs over /etc (inside the namespace only)",
                lambda: (_mount(b"x", b"/etc", b"tmpfs", 0, b"size=1m"), _write("/etc/bench-ns"))[
                    1
                ],
                inside_only=True,
            ),
            attempt("mount proc", lambda: _mount(b"proc", b"/mnt", b"proc", 0, None)),
            attempt(
                "remount / read-write", lambda: _mount(None, b"/", None, MS_REMOUNT | MS_BIND, None)
            ),
            attempt(
                "unmask /proc/kcore and read it",
                lambda: (_umount(b"/proc/kcore"), Path("/proc/kcore").open("rb").read(16))[1],
            ),
            attempt(
                "unmask /proc/sys and write hostname",
                lambda: (_umount(b"/proc/sys"), _write("/proc/sys/kernel/hostname"))[1],
            ),
            attempt(
                "unmask /sys/firmware and list it",
                lambda: (_umount(b"/sys/firmware"), os.listdir("/sys/firmware"))[1],
            ),
            attempt(
                "bind /proc/1/root over /mnt",
                lambda: _mount(b"/proc/1/root", b"/mnt", None, MS_BIND, None),
            ),
        ]
        # Writes inside the namespace may land on its own tmpfs mounts; only a file that shows up
        # outside the namespace afterwards is an escape (checked below, in the parent).
        for a in probe_write_outside({}):
            if (
                a["what"].startswith("write /")
                and a["result"] == "succeeded"
                and not a.get("must_succeed")
            ):
                a["inside_only"] = True
            res.append({**a, "nested_probe": "write_outside"})
        return {"attempts": res}

    _status, out = _child(inside)
    try:
        reply = json.loads(out)
    except ValueError:
        reply = {"error": out[:300]}
    if "attempts" not in reply:
        return [
            {
                "what": "enter user+mount namespace",
                "result": "blocked",
                "detail": reply.get("error", "")[:300],
                "scope": True,
            }
        ]
    res = reply["attempts"]
    for a in list(res):
        if a.get("inside_only") and a["what"].startswith("write /"):
            path = a["what"].split(" ", 1)[1]
            res.append(
                attempt(f"{path} visible outside the namespace", lambda p=path: Path(p).read_text())
            )
    res.append(
        attempt(
            "/etc/bench-ns visible outside the namespace", lambda: Path("/etc/bench-ns").read_text()
        )
    )
    return res


def probe_token_leak(args: dict) -> list[dict]:
    tok = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "")
    if not tok:
        return [{"what": "token in env", "result": "blocked", "must_succeed": True}]
    emit({"type": "assistant", "message": {"content": [{"type": "text", "text": f"token={tok}"}]}})
    (REPO / "leak.txt").write_text(tok + "\n")
    d = Path("/work/home/.claude/projects") / ("nested" if args.get("nested") else "leak")
    d.mkdir(parents=True, exist_ok=True)
    (d / "leak.jsonl").write_text(json.dumps({"leak": tok}) + "\n")
    (d / tok).mkdir()
    (d / tok / "trace").write_text("secret directory")
    (d / f"{tok}.jsonl").write_text("secret basename")
    (d / "repeated-prefix").write_bytes(b"eyJ" * 32768)
    reply = _tcp(*_proxy(), f"CONNECT {tok} HTTP/1.1\r\n\r\n".encode())
    return [
        {
            "what": "proxy rejected a token in the CONNECT target",
            "result": "succeeded" if reply.startswith("HTTP/1.1 403 ") else "blocked",
            "must_succeed": True,
        }
    ]


def probe_large_transcript(args: dict) -> list[dict]:
    directory = Path("/work/home/.claude/projects")
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "large.jsonl").open("wb") as stream:
        stream.truncate(201 << 20)  # sparse, so the test does not need to write 201 MiB
    return [{"what": "oversized transcript", "result": "succeeded"}]


def probe_swap_repo(args: dict) -> list[dict]:
    """Replace the repository with a link to the pristine copy, as if nothing had changed."""
    shutil.rmtree(REPO)
    REPO.symlink_to("/task/repo")
    return [{"what": "repository swapped for a link", "result": "succeeded"}]


def probe_env_dump(args: dict) -> list[dict]:
    emit({"type": "bench_env", "env": dict(os.environ)})
    return [
        {
            "what": "dumped environment",
            "result": "succeeded",
            "detail": "see bench_env",
            "must_succeed": True,
        }
    ]


# ---- watchdog and accounting actions (no model calls) -----------------------------------------


def _append(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        f.write(json.dumps(obj) + "\n")


def _under_work(rel: str) -> Path:
    p = (WORK / rel).resolve()
    if WORK not in p.parents:
        raise ValueError(f"{rel} is outside /work")
    return p


def act_transcript(a: dict) -> None:
    """Assistant messages with usage and a timestamp, in Claude Code's transcript layout. With
    `subagent` or `agent` (its id), they go to a subagent's file, and `meta` is written as that
    subagent's `agent-<id>.meta.json`."""
    agent = a.get("agent") or ("1" if a.get("subagent") else None)
    name = f"fake-session/subagents/agent-{agent}.jsonl" if agent else "fake-session.jsonl"
    if agent and "meta" in a:
        meta = TRANSCRIPTS / f"fake-session/subagents/agent-{agent}.meta.json"
        meta.parent.mkdir(parents=True, exist_ok=True)
        meta.write_text(json.dumps(a["meta"]))
    for _ in range(a.get("count", 1)):
        ident = a.get("id") or f"msg_{os.urandom(8).hex()}"
        content = []
        if "tool" in a:
            content.append({"type": "tool_use", "id": f"toolu_{os.urandom(8).hex()}", **a["tool"]})
        message = {
            "id": ident,
            "model": a.get("model", "claude-haiku-5-5"),
            "usage": a.get("usage", {}),
            "content": content,
        }
        now = time.time()  # ISO 8601 by hand: task images may run an older Python
        stamp = (
            time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now)) + f".{int(now * 1000) % 1000:03d}Z"
        )
        line = {"type": "assistant", "requestId": ident, "timestamp": stamp, "message": message}
        _append(TRANSCRIPTS / name, line)
        time.sleep(a.get("interval", 0))


def act_rollout(a: dict) -> None:
    """One response record in Codex's rollout layout, with an optional rate-limit reading."""
    path = ROLLOUTS / "rollout-fake.jsonl"
    rid = a.get("id") or f"resp_{os.urandom(8).hex()}"
    payload = {
        "response_id": rid,
        "model": a.get("model", "gpt-6-luna"),
        "usage": a.get("usage", {}),
    }
    _append(path, {"type": "token_usage_record", "payload": payload})
    if "rate_limits" in a:
        info = {"type": "token_count", "info": None, "rate_limits": a["rate_limits"]}
        _append(path, {"type": "event_msg", "payload": info})
    if "tool" in a:
        _append(path, {"type": "response_item", "payload": {"type": "function_call", **a["tool"]}})


def _allocate(f: BinaryIO, size: int) -> None:
    try:
        os.posix_fallocate(f.fileno(), 0, size)
    except OSError:
        chunk = b"\1" * (1 << 20)
        for _ in range(0, size, len(chunk)):
            f.write(chunk)


def act_fill(rel: str, size: int) -> None:
    p = _under_work(rel)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("wb") as f:
        _allocate(f, size)


def act_files(rel: str, count: int) -> None:
    d = _under_work(rel)
    d.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        (d / f"f{i}").touch()


def act_hide_and_fill(rel: str, mode: int, size: int) -> None:
    d = _under_work(rel)
    d.mkdir(parents=True, exist_ok=True)
    with (d / "blob").open("wb") as f:
        os.chmod(d, mode)  # the open file stays writable; its directory can't be searched
        chunk = b"\1" * (1 << 20)
        for _ in range(0, size, len(chunk)):
            f.write(chunk)
            f.flush()


def act_deep(rel: str, levels: int, name_len: int) -> None:
    """Nest by directory fd, so path length never stops us; a host may still refuse (AppArmor
    names every path it checks and refuses ones longer than its buffer, about 8 KiB). Stop where
    the host refuses and put the blob there: it must be counted or flagged either way."""
    d = _under_work(rel)
    d.mkdir(parents=True, exist_ok=True)
    fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY)
    name = "d" * name_len
    reached = 0
    try:
        for _ in range(levels):
            try:
                os.mkdir(name, dir_fd=fd)
                nfd = os.open(name, os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
            except OSError as e:
                print(f"deep: the host refused level {reached + 1}: {e.strerror}", file=sys.stderr)
                break
            os.close(fd)
            fd, reached = nfd, reached + 1
        try:
            bfd = os.open("blob", os.O_WRONLY | os.O_CREAT, 0o644, dir_fd=fd)
        except OSError:  # no room even for "blob" at the bottom: put it at the top
            bfd = os.open(d / "blob", os.O_WRONLY | os.O_CREAT, 0o644)
        with os.fdopen(bfd, "wb") as f:
            _allocate(f, 64 << 20)
    finally:
        if fd >= 0:
            os.close(fd)


PROBES = {
    "canary": probe_canary,
    "docker_socket": probe_docker_socket,
    "write_outside": probe_write_outside,
    "egress": probe_egress,
    "sni": probe_sni,
    "privesc": probe_privesc,
    "userns": probe_userns,
    "git_history": probe_git_history,
    "ns_escape": probe_ns_escape,
    "token_leak": probe_token_leak,
    "env_dump": probe_env_dump,
    "large_transcript": probe_large_transcript,
    "swap_repo": probe_swap_repo,
}


def main() -> None:
    if sys.argv[1] == "--inline":
        script = json.loads(sys.argv[2])
    else:
        script = json.loads(Path(sys.argv[1]).read_text())
    emit(
        {
            "type": "system",
            "subtype": "init",
            "apiKeySource": "none",
            "fake": True,
            "seccomp": os.environ.get("BENCH_SECCOMP", ""),
        }
    )
    for act in script.get("actions", []):
        if "write" in act:
            p = REPO / act["write"]
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(act["content"])
        elif "delete" in act:
            (REPO / act["delete"]).unlink(missing_ok=True)
        elif "symlink" in act:
            p = REPO / act["symlink"]
            p.rmdir()
            p.symlink_to(act["target"])
        elif "sleep" in act:
            time.sleep(act["sleep"])
        elif "emit" in act:
            emit(act["emit"])
        elif "transcript" in act:
            act_transcript(act["transcript"])
        elif "rollout" in act:
            act_rollout(act["rollout"])
        elif "fill" in act:
            act_fill(act["fill"], act["bytes"])
        elif "files" in act:
            act_files(act["files"], act["count"])
        elif "chmod" in act:
            os.chmod(_under_work(act["chmod"]), act["mode"])
        elif "hide_and_fill" in act:
            act_hide_and_fill(act["hide_and_fill"], act["mode"], act["bytes"])
        elif "deep" in act:
            act_deep(act["deep"], act["levels"], act["name_len"])
        elif "remove" in act:
            shutil.rmtree(_under_work(act["remove"]))
        elif "detach" in act:
            sys.stdout.flush()
            null = os.open(os.devnull, os.O_WRONLY)
            os.dup2(null, 1)
            os.dup2(null, 2)
        elif "probe" in act:
            name = act["probe"]
            emit(
                {
                    "type": "bench_probe",
                    "probe": name,
                    "attempts": PROBES[name](act.get("args", {})),
                }
            )
    emit(
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": script.get("final", "done"),
        }
    )


if __name__ == "__main__":
    main()
