"""M0 spike: run one command in the base image under the DESIGN §5.0.1 profile.

This is a prototype of what `bench/security/profile.py` will own in M1. It
builds the `docker run` argument list, writes the container environment to a
mode-0600 env file (allowlisted variables only), runs, and deletes the file.

Usage:
  python3 -I spikes/m0/run_hardened.py --trial ID --out DIR \
      [--claude-token-file F] [--proxy http://bench-proxy-m0:3128] \
      [--seed SRC:DST ...] [--env NAME=VALUE ...] [--relax FLAG ...] -- CMD...

--seed bind-mounts SRC read-only at DST (for example a Codex home to copy in).
--relax adds one extra docker flag (spikes for the Codex sandbox only); every
use is printed so it can't go unnoticed.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile

IMAGE = "swe-bench-base:m0"
NETWORK = "bench-egress-m0"
ENV_ALLOW = {"CLAUDE_CODE_OAUTH_TOKEN", "HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy",
             "RUST_LOG", "CODEX_HOME", "CLAUDE_CONFIG_DIR"}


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

    env: dict[str, str] = {}
    if a.claude_token_file:
        with open(a.claude_token_file) as f:
            env["CLAUDE_CODE_OAUTH_TOKEN"] = f.read().strip()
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
