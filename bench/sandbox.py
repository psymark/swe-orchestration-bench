"""Docker CLI driver. The only module that starts processes (DESIGN §5.0.2).

`docker run` argument lists come from bench/security/profile.py; this module only executes them.
The docker CLI itself runs with a scrubbed environment, so no host variable (an API key, say)
can reach a container even through a mistake elsewhere.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import re
import select
import shutil
import subprocess
import tarfile
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from bench.errors import BenchError, UnsafePathError
from bench.security.profile import check_name

DOCKER_ENV_KEYS = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "LANG",
    "LC_ALL",
    "TMPDIR",
    "XDG_RUNTIME_DIR",
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "DOCKER_CONFIG",
    "DOCKER_CERT_PATH",
    "DOCKER_TLS_VERIFY",
)
MAX_TAR_BYTES = 1 << 30
MAX_FILE_BYTES = 256 << 20
MAX_FILES = 20000
MAX_PATH_DEPTH = 128


@functools.cache
def docker_bin() -> str:
    p = shutil.which("docker")
    if not p:
        raise BenchError(
            "docker not found on PATH (on WSL: enable Docker Desktop's WSL integration)"
        )
    return str(Path(p).resolve())


def docker_env() -> dict[str, str]:
    return {k: os.environ[k] for k in DOCKER_ENV_KEYS if k in os.environ}


def _argv(argv: list[str]) -> list[str]:
    if not argv or argv[0] != "docker":
        raise BenchError("sandbox only runs docker")
    return [docker_bin(), *argv[1:]]


def docker(
    *args: str, timeout: float = 120, check: bool = True, stdin: bytes | None = None
) -> subprocess.CompletedProcess[bytes]:
    """A short docker CLI call (not `run`, which goes through run_container)."""
    if args and args[0] == "run":
        raise BenchError("use run_container for docker run")
    try:
        cp = subprocess.run(
            _argv(["docker", *args]),
            env=docker_env(),
            input=stdin,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise BenchError(f"docker {args[0]} timed out") from None
    if check and cp.returncode != 0:
        raise BenchError(
            f"docker {' '.join(args[:2])} failed: {cp.stderr.decode(errors='replace')[-800:]}"
        )
    return cp


@dataclass
class RunResult:
    exit_code: int
    timed_out: bool
    seconds: float
    stdout_bytes: int
    truncated: bool
    killed: str | None = None  # the watchdog's reason, when it stopped the container


def run_container(
    argv: list[str],
    name: str,
    *,
    stdout_path: Path,
    stderr_path: Path,
    timeout_s: float,
    max_stdout: int = 512 << 20,
    tick: Callable[[int], str | None] | None = None,
) -> RunResult:
    """Drain both pipes under one byte limit, including the collector's tar and diagnostics.

    `tick`, if given, runs at least every half second with the bytes captured so far. A
    returned reason stops the container (the watchdog, DESIGN §7)."""
    t0 = time.monotonic()
    deadline = t0 + timeout_s
    timed_out = truncated = False
    killed = None
    remaining = max_stdout
    with contextlib.ExitStack() as stack:

        def output(path: Path):
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            return stack.enter_context(os.fdopen(fd, "wb"))

        out, err = output(stdout_path), output(stderr_path)
        proc = subprocess.Popen(
            _argv(argv),
            env=docker_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            streams = {proc.stdout: out, proc.stderr: err}
            while streams:
                left = deadline - time.monotonic()
                if left <= 0:
                    timed_out = True
                    break
                ready, _, _ = select.select(list(streams), [], [], min(left, 0.5))
                for pipe in ready:
                    chunk = os.read(pipe.fileno(), 1 << 16)
                    if not chunk:
                        del streams[pipe]
                        continue
                    n = streams[pipe].write(chunk[:remaining])
                    remaining -= n
                    if n < len(chunk):
                        truncated = True
                        break
                if truncated:
                    break
                # The watchdog reads the stdout file as it is written (the quota stop, §5.2).
                out.flush()
                err.flush()
                if tick is not None and (killed := tick(out.tell() + err.tell())):
                    break
            # Both pipes closed. The container can still run, so keep the watchdog ticking.
            while not timed_out and not truncated and not killed and proc.poll() is None:
                left = deadline - time.monotonic()
                if left <= 0:
                    timed_out = True
                elif tick is not None and (killed := tick(out.tell() + err.tell())):
                    break
                else:
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        proc.wait(timeout=min(left, 0.5))
        finally:
            proc.stdout.close()
            proc.stderr.close()
            if timed_out or truncated or killed or proc.poll() is None:
                _stop_attached(proc, name)
        return RunResult(
            proc.returncode, timed_out, time.monotonic() - t0, out.tell(), truncated, killed
        )


class Attached:
    """A second attached container read without blocking: the trial monitor (DESIGN §7).
    Its stdout is read in bounded pieces; stderr goes to a private file."""

    MAX_LINE = 4 << 20

    def __init__(self, argv: list[str], name: str, *, stderr_path: Path, max_bytes: int):
        self.name = name
        self.max_bytes = max_bytes
        self.read_bytes = 0
        self.overflow = False
        self.eof = False
        self._buf = b""
        fd = os.open(stderr_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as err:
            self.proc = subprocess.Popen(
                _argv(argv),
                env=docker_env(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=err,
            )
        os.set_blocking(self.proc.stdout.fileno(), False)

    def lines(self) -> list[bytes]:
        """Complete lines that have arrived since the last call."""
        while not self.eof and not self.overflow:
            try:
                chunk = os.read(self.proc.stdout.fileno(), 1 << 16)
            except BlockingIOError:
                break
            if not chunk:
                self.eof = True
                break
            self.read_bytes += len(chunk)
            if self.read_bytes > self.max_bytes:
                self.overflow = True
                break
            self._buf += chunk
        *complete, self._buf = self._buf.split(b"\n")
        if len(self._buf) > self.MAX_LINE:
            self.overflow = True
        return complete

    def alive(self) -> bool:
        return self.proc.poll() is None and not self.eof and not self.overflow

    def stop(self) -> None:
        try:
            if self.proc.poll() is None:
                _stop_attached(self.proc, self.name)
        finally:
            self.proc.stdout.close()


def _stop_attached(proc: subprocess.Popen, name: str) -> None:
    """Bound each stop attempt, even if the Docker CLI or daemon is wedged."""
    try:
        if kill(name):
            proc.wait(timeout=5)
            return
    except (BenchError, OSError, subprocess.TimeoutExpired):
        pass
    try:
        rm_container(name)
    finally:
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def run_to_tar(
    argv: list[str], name: str, dest: Path, *, timeout_s: float, stderr_path: Path
) -> RunResult:
    """Run a container that writes a tar stream to stdout, and extract it safely into dest."""
    with tempfile.TemporaryDirectory(prefix="bench-tar-") as td:
        tar_path = Path(td) / "out.tar"
        res = run_container(
            argv,
            name,
            stdout_path=tar_path,
            stderr_path=stderr_path,
            timeout_s=timeout_s,
            max_stdout=MAX_TAR_BYTES,
        )
        if res.exit_code == 0 and not res.timed_out and not res.truncated:
            safe_extract(tar_path, dest)
        return res


def _collector_members(stream: BinaryIO) -> Iterator[tarfile.TarInfo]:
    """Read one fixed header at a time. TarFile would expand PAX/sparse metadata before
    yielding a member, outside our limits. The collector needs only GNU long names."""
    block = tarfile.BLOCKSIZE
    zero = bytes(block)
    pending = None
    size = os.fstat(stream.fileno()).st_size
    if size > MAX_TAR_BYTES:
        raise UnsafePathError("container output too large")
    while True:
        header = stream.read(block)
        if header == zero and pending is None and stream.read(block) == zero:
            return
        try:
            member = tarfile.TarInfo.frombuf(header, "utf-8", "surrogateescape")
        except tarfile.HeaderError as exc:
            raise UnsafePathError("invalid or incomplete container archive") from exc
        end = stream.tell() + (member.size + block - 1) // block * block
        if member.size < 0 or end > size:
            raise UnsafePathError("invalid container member size")
        if member.type == tarfile.GNUTYPE_LONGNAME:
            if pending is not None or not 1 <= member.size <= 4096:
                raise UnsafePathError("invalid long name in container output")
            raw = stream.read(member.size)
            if not raw.endswith(b"\0") or b"\0" in raw[:-1]:
                raise UnsafePathError("invalid long name in container output")
            pending = os.fsdecode(raw[:-1])
        else:
            if member.type not in (
                tarfile.REGTYPE,
                tarfile.AREGTYPE,
                tarfile.DIRTYPE,
                tarfile.SYMTYPE,
                tarfile.LNKTYPE,
                tarfile.CHRTYPE,
                tarfile.BLKTYPE,
                tarfile.FIFOTYPE,
            ):
                raise UnsafePathError("unsupported container archive metadata")
            if pending is not None:
                member.name, pending = pending, None
            yield member
        stream.seek(end)


def safe_extract(tar_path: Path, dest: Path) -> list[str]:
    """Extract only regular files and directories, with no absolute paths, no `..`, no links,
    and size and count limits. Files are written mode 0600, directories 0700."""
    dest.mkdir(parents=True, exist_ok=True, mode=0o700)
    root = dest.resolve()
    names: list[str] = []
    paths: set[Path] = set()
    total = 0
    with tar_path.open("rb") as stream:
        for count, m in enumerate(_collector_members(stream), 1):
            if count > MAX_FILES:
                raise UnsafePathError("too many members in container output")
            rel = Path(m.name)
            if rel.is_absolute() or ".." in rel.parts or m.name.startswith("/"):
                raise UnsafePathError(f"bad path in container output: {m.name!r}")
            if len(rel.parts) > MAX_PATH_DEPTH:
                raise UnsafePathError("path too deep in container output")
            if not (m.isdir() or m.isreg()):
                continue  # links, devices and FIFOs count but are never created
            # A single file can create many implicit directories. Count shared parents once.
            prefix = Path()
            for part in rel.parts:
                prefix /= part
                paths.add(prefix)
                if len(paths) > MAX_FILES:
                    raise UnsafePathError("too many paths in container output")
            target = (root / rel).resolve()
            if root not in target.parents and target != root:
                raise UnsafePathError(f"path escapes output dir: {m.name!r}")
            if m.isdir():
                target.mkdir(parents=True, exist_ok=True, mode=0o700)
                continue
            if m.size > MAX_FILE_BYTES:
                raise UnsafePathError(f"file too large in container output: {m.name!r}")
            total += m.size
            if total > MAX_TAR_BYTES:
                raise UnsafePathError("container output too large")
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as out:
                remaining = m.size
                while remaining:
                    chunk = stream.read(min(remaining, 1 << 20))
                    if not chunk:
                        raise UnsafePathError("truncated file in container output")
                    out.write(chunk)
                    remaining -= len(chunk)
            names.append(m.name)
    return names


def kill(name: str) -> bool:
    return docker("kill", check_name(name), check=False, timeout=10).returncode == 0


def rm_container(name: str) -> None:
    docker("rm", "-f", check_name(name), check=False, timeout=60)


def volume_create(name: str, labels: dict[str, str]) -> None:
    lab = [x for k, v in sorted(labels.items()) for x in ("--label", f"{k}={v}")]
    docker("volume", "create", *lab, check_name(name))


def volume_rm(name: str) -> None:
    docker("volume", "rm", "-f", check_name(name), check=False, timeout=120)


ISOLATED_GATEWAY = "com.docker.network.bridge.gateway_mode_ipv4"
MIN_ENGINE = (28, 0)  # first engine with the isolated gateway mode


def network_create(name: str, labels: dict[str, str], *, internal: bool) -> None:
    """Internal networks get no gateway address on the host (`gateway_mode_ipv4=isolated`).

    M1 finding: with Docker's default gateway mode, a container on an --internal network can
    still connect to services listening on the Docker host through the bridge's gateway address
    (on native Linux, your machine). Isolated mode removes that path (DESIGN §5.0.1)."""
    lab = [x for k, v in sorted(labels.items()) for x in ("--label", f"{k}={v}")]
    flags = ["--internal", "--ipv6=false", "-o", f"{ISOLATED_GATEWAY}=isolated"] if internal else []
    docker("network", "create", "--driver", "bridge", *flags, *lab, check_name(name))
    if internal:
        cp = docker("network", "inspect", "--format", "{{json .}}", check_name(name))
        info = json.loads(cp.stdout)
        if (
            (info.get("Options") or {}).get(ISOLATED_GATEWAY) != "isolated"
            or info.get("Internal") is not True
            or info.get("EnableIPv6") is not False
        ):
            network_rm(name)
            raise BenchError(
                "Docker did not confirm an isolated IPv4 gateway and disabled IPv6 "
                "for the internal network (needs Docker Engine 28 or newer)"
            )


def require_engine() -> str:
    v = engine_version()
    try:
        major, minor = (int(x) for x in v.split(".")[:2])
    except ValueError:
        raise BenchError(f"cannot parse Docker Engine version {v!r}") from None
    if (major, minor) < MIN_ENGINE:
        raise BenchError(f"Docker Engine {v} is too old: the bench needs 28.0 or newer")
    return v


def network_exists(name: str) -> bool:
    return docker("network", "inspect", check_name(name), check=False).returncode == 0


def network_connect(network: str, container: str) -> None:
    docker("network", "connect", check_name(network), check_name(container))


def network_rm(name: str) -> None:
    docker("network", "rm", check_name(name), check=False, timeout=60)


def ensure_out_network() -> None:
    """The proxy's outbound bridge network (not internal). Agents are never attached to it."""
    if not network_exists("bench-out"):
        network_create("bench-out", {"bench.role": "egress-out"}, internal=False)


def save_logs(name: str, path: Path) -> None:
    """Copy the proxy's size-limited Docker logs without accumulating them on the host."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        subprocess.run(
            _argv(["docker", "logs", check_name(name)]),
            env=docker_env(),
            stdout=f,
            stderr=subprocess.STDOUT,
            check=True,
            timeout=60,
        )


def image_id(ref: str) -> str | None:
    cp = docker("image", "inspect", "--format", "{{.Id}}", ref, check=False)
    return cp.stdout.decode().strip() if cp.returncode == 0 else None


@functools.cache
def image_has(image: str, path: str) -> bool:
    """Whether an image holds anything at a path, read from a container that is never started.
    `docker cp` is stopped after its first bytes, so a large directory costs nothing."""
    cp = docker("create", "--pull", "never", "--network", "none", image, "true")
    ctr = cp.stdout.decode().strip()
    try:
        with tempfile.TemporaryFile() as err:
            proc = subprocess.Popen(
                _argv(["docker", "cp", f"{ctr}:{path}", "-"]),
                env=docker_env(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=err,
            )
            with proc:
                ready, _, _ = select.select([proc.stdout], [], [], 60)
                found = bool(ready and os.read(proc.stdout.fileno(), 512))
                if found or not ready:
                    proc.kill()
            err.seek(0)
            why = err.read(4096).decode(errors="replace")
    finally:
        docker("rm", "-v", ctr, check=False)
    if not found and "Could not find the file" not in why:
        raise BenchError(f"cannot tell whether {image} holds {path}: {why[-800:] or 'timed out'}")
    return found


def image_build(
    context: Path, tag: str, *, timeout: float = 1800, network: str | None = None
) -> str:
    net = ("--network", network) if network else ()
    docker("build", "--pull=false", *net, "-t", tag, str(context), timeout=timeout)
    iid = image_id(tag)
    if not iid:
        raise BenchError(f"built {tag} but cannot inspect it")
    return iid


@functools.cache
def engine_version() -> str:
    return docker("version", "--format", "{{.Server.Version}}").stdout.decode().strip()


def security_options() -> list[str]:
    out = docker("info", "--format", "{{json .SecurityOptions}}").stdout.decode().strip()
    try:
        return [str(x) for x in json.loads(out)]
    except ValueError:
        return [out]


def keeps_loaded_digests() -> bool:
    """Whether an image from `docker load` can be named by its digest. Only Docker's containerd
    image store keeps the digest."""
    out = docker("info", "--format", "{{json .DriverStatus}}").stdout.decode()
    return "io.containerd.snapshotter" in out


def codex_host_problem(options: list[str] | None = None) -> str | None:
    """Why this Docker host can't run Codex arms, or None (DESIGN §5.0.1). Docker's AppArmor
    profile denies the mounts bubblewrap needs; the bench never relaxes AppArmor, so it refuses
    before starting anything rather than letting every trial end at the preflight."""
    opts = security_options() if options is None else options
    if any(o.split(",")[0] == "name=apparmor" for o in opts):
        return (
            "Docker runs containers under AppArmor on this host, which blocks Codex's sandbox "
            "(bubblewrap). Codex arms need a host without it, such as Docker Desktop "
            "(DESIGN §5.0.1)."
        )
    return None


def cleanup(label: str) -> None:
    """Remove every container, volume and network carrying the label (bench.trial=<id>)."""
    for listing, removal in (
        (("ps", "-aq"), ("rm", "-f")),
        (("volume", "ls", "-q"), ("volume", "rm", "-f")),
        (("network", "ls", "-q"), ("network", "rm")),
    ):
        query = (*listing, "--filter", f"label={label}")
        ids = docker(*query).stdout.decode().split()
        if ids and docker(*removal, *ids, check=False).returncode and docker(*query).stdout.strip():
            raise BenchError(f"could not clean up {label} with docker {removal[0]}")


def run_detached(argv: list[str]) -> str:
    """Start a detached container (the egress proxy). argv comes from profile.proxy_argv."""
    if "--detach" not in argv:
        raise BenchError("run_detached needs a --detach argv")
    cp = subprocess.run(
        _argv(argv), env=docker_env(), capture_output=True, timeout=120, check=False
    )
    if cp.returncode != 0:
        raise BenchError(f"docker run failed: {cp.stderr.decode(errors='replace')[-800:]}")
    return cp.stdout.decode().strip()


def git_ls_tree(objects: Path, commit: str, pathspec: str, algo: str) -> bytes | None:
    """List a committed tree using only another repository's object store (bench/provenance.py).

    The git directory is private and empty but for HEAD and a config that names the object
    format; no system, global or repository config is read, so no fsmonitor, filter, hook or
    include from the source repository applies. Pathspecs are literal."""
    git = shutil.which("git")
    if not git or not re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", commit):
        return None
    with tempfile.TemporaryDirectory(prefix="bench-git-") as td:
        gd = Path(td) / "git"
        (gd / "refs").mkdir(parents=True)
        (gd / "objects").mkdir()
        (gd / "HEAD").write_text(commit + "\n")
        fmt = "\n[extensions]\n\tobjectformat = sha256" if algo == "sha256" else ""
        (gd / "config").write_text(f"[core]\n\trepositoryformatversion = 1{fmt}\n")
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": td,
            "LANG": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_OBJECT_DIRECTORY": str(objects),
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_LITERAL_PATHSPECS": "1",
            "GIT_TERMINAL_PROMPT": "0",
        }
        argv = [str(Path(git).resolve()), f"--git-dir={gd}", "ls-tree", "-r", "-z", "--full-tree"]
        argv += [commit, "--", pathspec] if pathspec else [commit]
        try:
            cp = subprocess.run(argv, env=env, capture_output=True, timeout=60, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        return cp.stdout if cp.returncode == 0 else None


def host_claude_status() -> dict | None:
    """What the user's own `claude` says about its login (`bench doctor`, DESIGN §5.1). It runs
    outside any project, with a scrubbed environment, and makes no model call. The CLI may update
    its own state files in the user's home. None if there is no `claude`, login or usable answer."""
    claude = shutil.which("claude")
    if not claude:
        return None
    env = {
        k: os.environ[k] for k in ("PATH", "HOME", "LANG", "CLAUDE_CONFIG_DIR") if k in os.environ
    }
    env |= {"DISABLE_AUTOUPDATER": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
    # Not resolved: a version manager's shim goes by the name it was called with.
    argv = [os.path.abspath(claude), "auth", "status", "--json"]
    try:
        cp = subprocess.run(
            argv, env=env, cwd="/", stdin=subprocess.DEVNULL, capture_output=True, timeout=30
        )
        doc = json.loads(cp.stdout)
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
        return None
    return doc if isinstance(doc, dict) and doc.get("loggedIn") is True else None


def host_git_head(repo: Path) -> dict | None:
    """The bench's own commit and dirty flag, for the trial record (our repo, not task data)."""
    git = shutil.which("git")
    if not git:
        return None
    base = [str(Path(git).resolve()), "-C", str(repo), "-c", "core.fsmonitor=false"]
    env = {k: v for k, v in docker_env().items() if k in ("PATH", "HOME", "LANG")}
    try:
        head = (
            subprocess.run(
                [*base, "rev-parse", "HEAD"], env=env, capture_output=True, timeout=30, check=True
            )
            .stdout.decode()
            .strip()
        )
        dirty = subprocess.run(
            [*base, "status", "--porcelain", "--untracked-files=no"],
            env=env,
            capture_output=True,
            timeout=30,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return {"commit": head, "dirty": bool(dirty)}
