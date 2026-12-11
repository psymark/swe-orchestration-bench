"""M0 spike: run one command in the base image under the DESIGN §5.0.1 profile.

This is a prototype of what `bench/security/profile.py` will own in M1. It
builds the `docker run` argument list, writes the container environment to a
mode-0600 env file (allowlisted variables only), runs, and deletes the file.

Usage:
  python3 -I spikes/m0/run_hardened.py --trial ID --out DIR \
      [--claude-token-file F] [--proxy http://bench-proxy-m0:3128] \
      [--seed SRC:DST ...] [--env NAME=VALUE ...] [--relax FLAG ...] -- CMD...

--seed bind-mounts SRC read-only at DST, which must be under /seed. SRC may not
be /, $HOME or any parent of $HOME.
--relax accepts only `--security-opt=seccomp=<existing file>` (the Codex
sandbox profile); every use is printed so it can't go unnoticed.
--network accepts only `none` or a network named bench-egress*.
The token file must be mode 0600 and hold an `sk-ant-oat01-` token.
Assumes the host user is uid 1000 (the container runs as 1000:1000).
"""

from __future__ import annotations

import argparse
import os
import stat
import subprocess
import sys
import tempfile

IMAGE = "swe-bench-base:m0"
NETWORK = "bench-egress-m0"
ENV_ALLOW = {"CLAUDE_CODE_OAUTH_TOKEN", "HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy",
             "RUST_LOG", "CODEX_HOME", "CLAUDE_CONFIG_DIR"}


def check_args(network: str, seeds: list[str], relax: list[str]) -> None:
    if network != "none" and not network.startswith("bench-egress"):
        sys.exit(f"refusing --network {network!r}: only none or bench-egress*")
    home = os.path.realpath(os.path.expanduser("~"))
    for s in seeds:
        src, _, dst = s.partition(":")
        real = os.path.realpath(src)
        if real == "/" or home == real or home.startswith(real.rstrip("/") + "/"):
            sys.exit(f"refusing --seed {src!r}: it is /, $HOME or a parent of $HOME")
        if not dst.startswith("/seed/"):
            sys.exit(f"refusing --seed destination {dst!r}: must be under /seed/")
    for r in relax:
        prefix = "--security-opt=seccomp="
        if not r.startswith(prefix) or not os.path.isfile(r[len(prefix):]):
            sys.exit(f"refusing --relax {r!r}: only {prefix}<existing profile file>")


def build_argv(trial: str, out: str, env_file: str, network: str, seeds: list[str],
               relax: list[str], cmd: list[str]) -> list[str]:
    argv = [
        "docker", "run", "--rm", "--user", "1000:1000", "--read-only",
        "--tmpfs", "/tmp:size=1g",
        "--mount", f"type=volume,src=trial-{trial},dst=/work",
        "--mount", f"type=bind,src={os.path.abspath(out)},dst=/out",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--pids-limit", "512", "--memory", "6g", "--cpus", "4",
        "--network", network,
        "--env-file", env_file,
    ]
    for s in seeds:
        src, dst = s.split(":", 1)
        argv += ["--mount", f"type=bind,src={os.path.abspath(src)},dst={dst},readonly"]
    for r in relax:
        print(f"[run_hardened] RELAXATION: {r}", file=sys.stderr)
        argv.append(r)
    return argv + [IMAGE] + cmd


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--trial", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--network", default=NETWORK)
    ap.add_argument("--claude-token-file")
    ap.add_argument("--proxy")
    ap.add_argument("--seed", action="append", default=[])
    ap.add_argument("--env", action="append", default=[])
    ap.add_argument("--relax", action="append", default=[])
    ap.add_argument("--keep-volume", action="store_true")
    ap.add_argument("cmd", nargs=argparse.REMAINDER)
    a = ap.parse_args()
    cmd = a.cmd[1:] if a.cmd[:1] == ["--"] else a.cmd

    check_args(a.network, a.seed, a.relax)
    env: dict[str, str] = {}
    if a.claude_token_file:
        if stat.S_IMODE(os.stat(a.claude_token_file).st_mode) != 0o600:
            sys.exit("token file must be mode 0600")
        with open(a.claude_token_file) as f:
            token = f.read().strip()
        if not token.startswith("sk-ant-oat01-"):
            sys.exit("token file does not hold a `claude setup-token` OAuth token")
        env["CLAUDE_CODE_OAUTH_TOKEN"] = token
    if a.proxy:
        env["HTTPS_PROXY"] = env["https_proxy"] = a.proxy
    for kv in a.env:
        k, v = kv.split("=", 1)
        env[k] = v
    bad = set(env) - ENV_ALLOW
    if bad:
        sys.exit(f"env not in allowlist: {sorted(bad)}")

    os.makedirs(a.out, exist_ok=True)
    # The env file sits beside out/, never inside it: out/ is mounted in the container.
    fd, env_file = tempfile.mkstemp(prefix="env-", dir=os.path.dirname(os.path.abspath(a.out)))
    try:
        with os.fdopen(fd, "w") as f:
            for k, v in env.items():
                if "\n" in v:
                    sys.exit(f"newline in {k}")
                f.write(f"{k}={v}\n")
        argv = build_argv(a.trial, a.out, env_file, a.network, a.seed, a.relax, cmd)
        return subprocess.run(argv, check=False).returncode
    finally:
        os.unlink(env_file)
        if not a.keep_volume:
            subprocess.run(["docker", "volume", "rm", "-f", f"trial-{a.trial}"],
                           capture_output=True, check=False)


if __name__ == "__main__":
    sys.exit(main())
