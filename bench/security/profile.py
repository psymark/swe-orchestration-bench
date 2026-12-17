"""The one place `docker run` flags are built (AGENTS.md, DESIGN §5.0.1).

Every container the harness starts gets the hardening floor below. Builders return argument lists
and check them with `check_argv` before returning, so nothing can drop a floor flag or add a
forbidden one. Changing the floor needs the user's approval and a recorded reason (DESIGN §5.0.1).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from bench.errors import BenchError

SECCOMP_DIR = Path(__file__).resolve().parent / "seccomp"
# Docker's own default profile, vendored from moby docker-v29.10.1
# vendor/github.com/moby/profiles/seccomp/default.json (DESIGN §5.0.1).
SECCOMP_DEFAULT = SECCOMP_DIR / "moby-docker-v29.10.1-default.json"
SECCOMP_DEFAULT_SHA256 = "6416b47770785a41ac59073cdc77d9fe98517df2799dc83ef207e622de3053f6"
SECCOMP_DEFAULT_ENGINE = "29.10.1"
# The minimal set bubblewrap needs (M0, DESIGN §5.0.1). Codex arms only; never grading.
CODEX_SYSCALLS = ("clone", "unshare", "mount", "umount2", "pivot_root")

TMPFS_SIZE = "1g"
PIDS_LIMIT = "512"
MEMORY = "6g"
CPUS = "4"

# The floor: every container gets all of these (DESIGN §5.0.1).
# fmt: off
FLOOR = (
    "--rm",
    "--read-only",
    "--pull", "never",
    "--cap-drop", "ALL",
    "--security-opt", "no-new-privileges",
    "--pids-limit", PIDS_LIMIT,
    "--memory", MEMORY,
    "--memory-swap", MEMORY,  # no swap on top of the memory limit
    "--cpus", CPUS,
    "--tmpfs", f"/tmp:rw,nosuid,nodev,size={TMPFS_SIZE}",  # noqa: S108 - the container's tmpfs
    "--ulimit", "core=0",
)
# fmt: on

NAME_RE = re.compile(r"^bench-[a-z0-9][a-z0-9_.-]{0,100}$")
# Only these may appear in a container's environment. Values come from the harness, never from
# the host shell. API-key variables are refused outright (DESIGN §5.1).
ENV_ALLOW = frozenset(
    {
        "CLAUDE_CODE_OAUTH_TOKEN",
        "BENCH_ROLE",
        "BENCH_RUNNER",
        "BENCH_TRIAL",
        "BENCH_SECCOMP",
        "BENCH_FAKE_SCRIPT",
        "BENCH_MODEL",
        "BENCH_EFFORT",
        "BENCH_CODEX_MODEL",
        "BENCH_CODEX_EFFORT",
    }
)
ENV_DENY_RE = re.compile(
    r"^(ANTHROPIC_.*|OPENAI_.*|CODEX_API_KEY|CLAUDE_CODE_USE_(BEDROCK|VERTEX|FOUNDRY)|AWS_.*|"
    r"GOOGLE_.*|AZURE_.*|GITHUB_TOKEN|GH_TOKEN)$"
)


@dataclass(frozen=True)
class Mount:
    """A mount for one container. Binds are always read-only; the only writable storage is a
    named volume and /tmp. A volume may also be mounted read-only (the trial monitor)."""

    kind: str  # "bind" or "volume"
    src: str
    dst: str
    readonly: bool = False

    def flag(self) -> str:
        # Docker parses --mount as CSV, including quotes and repeated src/dst fields.
        if any(c in self.src or c in self.dst for c in ',"\r\n\x00'):
            raise BenchError("unsafe character in mount path")
        if not Path(self.dst).is_absolute():
            raise BenchError("mount destination must be absolute")
        if self.kind == "bind":
            if not Path(self.src).is_absolute():
                raise BenchError("bind source must be absolute")
            return f"type=bind,src={self.src},dst={self.dst},readonly"
        if self.kind == "volume":
            check_name(self.src)
            if self.dst != "/work":
                raise BenchError("a trial volume must be mounted at /work")
            return f"type=volume,src={self.src},dst={self.dst}" + (",readonly" * self.readonly)
        raise BenchError(f"unknown mount kind {self.kind}")


def container_user() -> str:
    """Containers run as the host user's uid:gid, never root (DESIGN §5.0.1, M1 change)."""
    uid, gid = os.getuid(), os.getgid()
    if uid == 0 or gid == 0:
        raise BenchError("refusing to run as root: run bench as your normal user")
    return f"{uid}:{gid}"


def check_name(name: str) -> str:
    if not NAME_RE.match(name):
        raise BenchError(f"bad container/volume/network name {name!r}")
    return name


def write_env_file(path: Path, env: dict[str, str]) -> None:
    """Write a docker --env-file with mode 0600. Every line is KEY=value: a bare KEY would make
    the docker CLI copy that variable from the host environment."""
    for k, v in env.items():
        if ENV_DENY_RE.match(k):
            raise BenchError(f"refusing to pass {k} into a container (DESIGN §5.1)")
        if k not in ENV_ALLOW:
            raise BenchError(f"{k} is not on the container environment allowlist")
        if not isinstance(v, str) or "\n" in v or "\r" in v or "\x00" in v:
            raise BenchError(f"bad value for {k}")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        for k, v in sorted(env.items()):
            f.write(f"{k}={v}\n")


def _check_bind_sources(mounts: list[Mount], allowed_roots: list[Path]) -> None:
    home = Path.home().resolve()
    for m in mounts:
        if m.kind != "bind":
            continue
        src = Path(m.src).resolve()
        if "docker.sock" in m.src or src == home or src in home.parents or src == Path("/"):
            raise BenchError(f"refusing bind mount of {m.src}")
        if not any(src == r or r in src.parents for r in allowed_roots):
            raise BenchError(f"bind mount {m.src} is outside the allowed roots")


def _proxy_environment(network: str) -> list[str]:
    """Override every Docker client proxy default. Only the trial's proxy may be nonempty."""
    proxy = ""
    if network.startswith("bench-egress-"):
        trial = network.removeprefix("bench-egress-")
        proxy = f"http://bench-{trial}-proxy:3128"
    values = []
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "FTP_PROXY", "ALL_PROXY", "NO_PROXY"):
        value = proxy if key == "HTTPS_PROXY" else ""
        values.extend((f"{key}={value}", f"{key.lower()}={value}"))
    return values


_SWITCHES = {"--rm", "--read-only", "--detach"}
_REPEATABLE = {"--mount", "--label", "--security-opt", "--env"}
_VALUED = {
    "--pull",
    "--cap-drop",
    "--security-opt",
    "--pids-limit",
    "--memory",
    "--memory-swap",
    "--cpus",
    "--tmpfs",
    "--ulimit",
    "--user",
    "--network",
    "--mount",
    "--env-file",
    "--env",
    "--name",
    "--label",
    "--workdir",
    "--hostname",
    "--entrypoint",
    "--log-driver",
    "--log-opt",
}


def _parse_flags(tokens: list[str] | tuple[str, ...]) -> dict[str, list[str]]:
    flags: dict[str, list[str]] = {}
    it = iter(tokens)
    for flag in it:
        if flag not in _SWITCHES and flag not in _VALUED:
            raise BenchError(f"unknown docker flag: {flag}")
        if flag in flags and flag not in _REPEATABLE:
            raise BenchError(f"repeated docker flag: {flag}")
        value = ""
        if flag in _VALUED:
            value = next(it, "")
            if not value or value.startswith("-"):
                raise BenchError(f"missing value for {flag}")
        flags.setdefault(flag, []).append(value)
    return flags


def check_argv(
    argv: list[str], *, allowed_roots: list[Path] | None = None, seccomp: Path | None = None
) -> list[str]:
    """Parse only our exact Docker syntax. The image and its arguments follow --."""
    if argv[:2] != ["docker", "run"] or "--" not in argv:
        raise BenchError("expected docker run ... -- IMAGE")
    end = argv.index("--")
    if end + 1 >= len(argv) or argv[end + 1].startswith("-"):
        raise BenchError("missing image")
    flags = _parse_flags(argv[2:end])
    expected = _parse_flags(FLOOR)
    expected["--user"] = [container_user()]
    if seccomp is not None:
        if seccomp.name != "codex-seccomp.json" or seccomp.read_bytes() != codex_seccomp_profile():
            raise BenchError("expected the generated Codex profile")
        expected["--security-opt"].append(f"seccomp={seccomp}")
    for key, values in expected.items():
        if flags.get(key) != values:
            raise BenchError(f"incorrect or missing hardening flag: {key}")
    if "--entrypoint" not in flags:
        raise BenchError("explicit entrypoint required")
    net = flags.get("--network", [""])[0]
    if flags.get("--env") != _proxy_environment(net):
        raise BenchError("expected only explicit, isolated proxy settings")
    if "--detach" in flags:
        from bench.images import base_tag

        if net != "bench-out" or argv[end + 1] != base_tag() or seccomp or "--env-file" in flags:
            raise BenchError("invalid proxy configuration")
        if flags.get("--log-driver") != ["local"] or flags.get("--log-opt") != ["max-size=20m"]:
            raise BenchError("expected size-capped proxy logs")
    else:
        if net != "none" and not re.fullmatch(r"bench-egress-[a-z0-9_.-]+", net):
            raise BenchError(f"bad network: {net}")
        if flags.get("--log-driver") != ["none"] or "--log-opt" in flags:
            raise BenchError("unexpected Docker logging")
    for value in flags.get("--mount", []):
        match = re.fullmatch(r"type=(bind|volume),src=([^,]+),dst=([^,]+)(,readonly)?", value)
        if not match:
            raise BenchError("invalid mount options")
        kind, src, dst, ro = match.groups()
        mount = Mount(kind, src, dst, readonly=bool(ro))
        if mount.flag() != value:
            raise BenchError("expected canonical mount with read-only binds")
        _check_bind_sources([mount], allowed_roots or [])
    return argv


def _base(
    name: str,
    labels: dict[str, str],
    network: str,
    mounts: list[Mount],
    env_file: Path | None,
    seccomp: Path | None,
    workdir: str | None,
    keep_logs: bool = False,
) -> list[str]:
    # Attached containers stream stdout to the harness; Docker itself keeps no copy of it.
    logs = (
        ["--log-driver", "local", "--log-opt", "max-size=20m"]
        if keep_logs
        else ["--log-driver", "none"]
    )
    argv = [
        "docker",
        "run",
        *FLOOR,
        "--user",
        container_user(),
        "--name",
        check_name(name),
        "--hostname",
        "bench",
        "--network",
        network,
        *[arg for pair in _proxy_environment(network) for arg in ("--env", pair)],
        *logs,
    ]
    for k, v in sorted(labels.items()):
        argv += ["--label", f"{k}={v}"]
    for m in mounts:
        argv += ["--mount", m.flag()]
    if env_file is not None:
        argv += ["--env-file", str(env_file)]
    if seccomp is not None:
        argv += ["--security-opt", f"seccomp={seccomp}"]
    if workdir:
        argv += ["--workdir", workdir]
    return argv


def agent_argv(
    *,
    name: str,
    image: str,
    network: str,
    mounts: list[Mount],
    env_file: Path,
    seccomp: Path | None,
    labels: dict[str, str],
    allowed_roots: list[Path],
    command: list[str],
) -> list[str]:
    """An agent (or preflight) container on the trial's internal egress network."""
    if not network.startswith("bench-egress-"):
        raise BenchError("agent containers must use the trial's internal egress network")
    argv = _base(name, labels, network, mounts, env_file, seccomp, "/work/repo")
    return check_argv(
        [*argv, "--entrypoint", command[0], "--", image, *command[1:]],
        allowed_roots=allowed_roots,
        seccomp=seccomp,
    )


def window_probe_argv(
    *,
    name: str,
    network: str,
    mounts: list[Mount],
    env_file: Path,
    labels: dict[str, str],
    allowed_roots: list[Path],
    command: list[str],
) -> list[str]:
    """The window mode's start reading (DESIGN §5.2): on the trial's egress network, like an
    agent, but on the bench base image, with Docker's default seccomp and no trial volume, so
    nothing of the task or the arm is in it."""
    from bench.images import base_tag

    if not network.startswith("bench-egress-"):
        raise BenchError("the window probe must use the trial's internal egress network")
    if any(m.kind != "bind" for m in mounts):
        raise BenchError("the window probe gets no trial volume")
    workdir = "/tmp"  # noqa: S108 - the container's tmpfs
    argv = _base(name, labels, network, mounts, env_file, None, workdir)
    return check_argv(
        [*argv, "--entrypoint", command[0], "--", base_tag(), *command[1:]],
        allowed_roots=allowed_roots,
    )


def offline_argv(
    *,
    name: str,
    image: str,
    mounts: list[Mount],
    labels: dict[str, str],
    allowed_roots: list[Path],
    command: list[str],
    env_file: Path | None = None,
) -> list[str]:
    """Prepare, collect and grading containers: no network, Docker's default seccomp."""
    argv = _base(name, labels, "none", mounts, env_file, None, None)
    return check_argv(
        [*argv, "--entrypoint", command[0], "--", image, *command[1:]], allowed_roots=allowed_roots
    )


def proxy_argv(
    *,
    name: str,
    script: Path,
    allow: list[str],
    labels: dict[str, str],
) -> list[str]:
    """The egress proxy: on an outbound network, later connected to the trial's internal one."""
    from bench.images import base_tag

    mounts = [Mount("bind", str(script), "/bench/proxy.py")]
    argv = _base(name, labels, "bench-out", mounts, None, None, None, keep_logs=True)
    argv.insert(2, "--detach")
    cmd = ["-I", "/bench/proxy.py", "--allow", ",".join(allow)]
    return check_argv(
        [*argv, "--entrypoint", "python3", "--", base_tag(), *cmd], allowed_roots=[script.parent]
    )


def _load_default() -> dict:
    data = SECCOMP_DEFAULT.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if digest != SECCOMP_DEFAULT_SHA256:
        raise BenchError(
            f"vendored seccomp profile hash {digest} != pinned {SECCOMP_DEFAULT_SHA256}"
        )
    return json.loads(data)


def codex_seccomp_profile() -> bytes:
    """Docker's default profile plus exactly one allow rule for the bwrap syscalls."""
    prof = _load_default()
    prof["syscalls"].append({"names": list(CODEX_SYSCALLS), "action": "SCMP_ACT_ALLOW"})
    return json.dumps(prof, indent=1, sort_keys=True).encode() + b"\n"


def write_codex_seccomp(trial_dir: Path) -> tuple[Path, str]:
    """Write the Codex profile into the trial directory. Returns (path, sha256)."""
    data = codex_seccomp_profile()
    path = trial_dir / "codex-seccomp.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return path, hashlib.sha256(data).hexdigest()
