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
        "HTTPS_PROXY",
        "https_proxy",
        "NO_PROXY",
        "no_proxy",
        "BENCH_ROLE",
        "BENCH_RUNNER",
        "BENCH_TRIAL",
        "BENCH_SECCOMP",
        "BENCH_FAKE_SCRIPT",
        "BENCH_MODEL",
        "BENCH_EFFORT",
    }
)
ENV_DENY_RE = re.compile(
    r"^(ANTHROPIC_.*|OPENAI_.*|CODEX_API_KEY|CLAUDE_CODE_USE_(BEDROCK|VERTEX|FOUNDRY)|AWS_.*|"
    r"GOOGLE_.*|AZURE_.*|GITHUB_TOKEN|GH_TOKEN)$"
)
FORBIDDEN_FLAGS = (
    "--privileged",
    "--cap-add",
    "--device",
    "--pid",
    "--ipc",
    "--userns",
    "--uts",
    "--network=host",
    "--net",
    "--volumes-from",
    "--security-opt=apparmor=unconfined",
    "--group-add",
    "-v",
    "--volume",
    "-e",
    "--env",
    "--add-host",
)


@dataclass(frozen=True)
class Mount:
    """A mount for one container. Binds are always read-only; the only writable storage is a
    named volume and /tmp."""

    kind: str  # "bind" or "volume"
    src: str
    dst: str

    def flag(self) -> str:
        if self.kind == "bind":
            return f"type=bind,src={self.src},dst={self.dst},readonly"
        if self.kind == "volume":
            return f"type=volume,src={self.src},dst={self.dst}"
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


def check_argv(argv: list[str]) -> list[str]:
    """Assert the floor is present and nothing forbidden is. Raises on any violation."""
    if argv[:2] != ["docker", "run"]:
        raise BenchError("argv must start with docker run")
    joined = argv[2:]
    # Each floor flag (with its value) must appear as a contiguous pair or single flag.
    pairs = _flag_pairs(FLOOR)
    have = _flag_pairs(tuple(joined[: joined.index("--") if "--" in joined else len(joined)]))
    for p in pairs:
        if p not in have:
            raise BenchError(f"hardening floor flag missing: {' '.join(p)}")
    for tok in joined[: joined.index("--") if "--" in joined else len(joined)]:
        t = tok.split("=", 1)[0] if tok.startswith("--") else tok
        if t in FORBIDDEN_FLAGS or tok in FORBIDDEN_FLAGS:
            raise BenchError(f"forbidden docker flag: {tok}")
        if "unconfined" in tok or "docker.sock" in tok:
            raise BenchError(f"forbidden docker flag value: {tok}")
    if ("--user", container_user()) not in have:
        raise BenchError("container must run as the host user's uid:gid")
    nets = [v for (k, *v) in have if k == "--network"]
    if (
        len(nets) != 1
        or nets[0][0] in ("host", "bridge", "default")
        or not (
            nets[0][0] == "none"
            or nets[0][0].startswith("bench-egress-")
            or nets[0][0] == "bench-out"
        )
    ):
        raise BenchError(f"bad network: {nets}")
    return argv


_VALUED = {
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
    "--name",
    "--label",
    "--workdir",
    "--hostname",
    "--entrypoint",
    "--stop-timeout",
    "--log-driver",
    "--log-opt",
}


def _flag_pairs(tokens: tuple[str, ...]) -> list[tuple[str, ...]]:
    out: list[tuple[str, ...]] = []
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if t in _VALUED and i + 1 < len(tokens):
            out.append((t, tokens[i + 1]))
            i += 2
        else:
            out.append((t,))
            i += 1
    return out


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
    if seccomp is not None and seccomp.name != "codex-seccomp.json":
        raise BenchError("the only seccomp relaxation is the generated Codex profile")
    _check_bind_sources(mounts, allowed_roots)
    argv = _base(name, labels, network, mounts, env_file, seccomp, "/work/repo")
    return check_argv([*argv, "--", image, *command])


def offline_argv(
    *,
    name: str,
    image: str,
    mounts: list[Mount],
    labels: dict[str, str],
    allowed_roots: list[Path],
    command: list[str],
    env_file: Path | None = None,
    seccomp: Path | None = None,
) -> list[str]:
    """Prepare, collect and grading containers: no network, Docker's default seccomp.

    `seccomp` is accepted only so the self-tests can run Codex-profile probes offline."""
    _check_bind_sources(mounts, allowed_roots)
    argv = _base(name, labels, "none", mounts, env_file, seccomp, None)
    return check_argv([*argv, "--", image, *command])


def proxy_argv(
    *,
    name: str,
    image: str,
    out_network: str,
    script: Path,
    allow: list[str],
    labels: dict[str, str],
) -> list[str]:
    """The egress proxy: on an outbound network, later connected to the trial's internal one."""
    if out_network != "bench-out":
        raise BenchError("the proxy's outbound network must be bench-out")
    mounts = [Mount("bind", str(script), "/bench/proxy.py")]
    _check_bind_sources(mounts, [script.parent])
    argv = _base(name, labels, out_network, mounts, None, None, None, keep_logs=True)
    argv.insert(2, "--detach")
    cmd = ["python3", "-I", "/bench/proxy.py", "--allow", ",".join(allow)]
    return check_argv([*argv, "--", image, *cmd])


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
