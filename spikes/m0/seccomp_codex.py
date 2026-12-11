"""M0 spike: derive a seccomp profile that lets Codex's bubblewrap sandbox start.

Usage: python3 -I spikes/m0/seccomp_codex.py <docker-default.json> <out.json> [SYSCALL ...]

Copies Docker's default profile unchanged and appends one rule that allows the
given syscalls unconditionally (default: the set M0 found to be minimal).
Docker's default allows unshare, mount and umount2 only with CAP_SYS_ADMIN,
allows clone only without namespace flags, and never allows pivot_root. The
hardened profile drops every capability, so bwrap cannot create its user
namespace.

The input is the profile vendored into the Docker engine in use, for example
moby/moby@docker-v29.10.1 vendor/github.com/moby/profiles/seccomp/default.json.
"""

from __future__ import annotations

import json
import sys

MINIMAL = ["clone", "unshare", "mount", "umount2", "pivot_root"]


def main() -> None:
    src, dst, *names = sys.argv[1:]
    names = names or MINIMAL
    with open(src) as f:
        prof = json.load(f)
    prof["syscalls"].append({
        "names": sorted(names),
        "action": "SCMP_ACT_ALLOW",
        "comment": "swe-orchestration-bench: Codex bubblewrap sandbox (DESIGN §5.0.1)",
    })
    with open(dst, "w") as f:
        json.dump(prof, f, indent=1)
    print(f"{dst}: default + {sorted(names)}")


if __name__ == "__main__":
    main()
