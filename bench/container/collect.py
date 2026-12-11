"""Collect a finished trial (DESIGN §6 step 3). Runs with no network after the agent has exited.

The diff is computed in a fresh git directory against the pristine task repo (/task/repo), never
with the agent's own .git, whose config and hooks the agent controls. Writes a tar to stdout:
patch.diff, meta.json, claude/ (transcripts), codex/ (rollouts) and, for the super_team probe,
probes/super-team/<run>/state.yaml. codex-auth/auth.json is the trial's Codex login, which the host
takes out at once and checks before keeping a refresh (bench/codex_auth.py); it is never
published.
Mounts: /task/repo (ro), /work (the trial volume).
"""

import hashlib
import json
import os
import re
import secrets
import stat
import sys
import tarfile
from pathlib import Path

sys.path.insert(0, "/bench")
from _common import git, rm_rf, tar_add_bytes, tar_add_file, tar_add_tree

MAX_PATCH = 64 << 20
# Matches bench/probes/super_team.py.
MAX_STATE = 1 << 20
MAX_STATES = 20
MAX_AUTH = 64 << 10  # bench/codex_auth.py
RUN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


def state_files(repo: Path) -> list[tuple[str, Path]]:
    """The super team's checkpoint files: regular files, no links, bounded in number and size."""
    top = repo / ".super-team"
    try:
        if not stat.S_ISDIR(top.lstat().st_mode):
            return []
        runs = sorted(os.listdir(top))
    except OSError:
        return []
    out = []
    for run in runs:
        if len(out) >= MAX_STATES:
            break
        if not RUN_RE.fullmatch(run):
            continue
        d, f = top / run, top / run / "state.yaml"
        try:
            if not stat.S_ISDIR(d.lstat().st_mode):
                continue
            st = f.lstat()
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode) and st.st_size <= MAX_STATE:
            out.append((run, f))
    return out


def main() -> None:
    gd = Path(f"/work/.bench-collect-{secrets.token_hex(6)}")
    rm_rf(gd)
    git("init", "-q", "--bare", str(gd))
    git("add", "-A", git_dir=gd, work_tree="/task/repo")
    git("commit", "-q", "--allow-empty", "-m", "base", git_dir=gd, work_tree="/task/repo")
    meta: dict = {}
    repo = Path("/work/repo")
    if repo.is_dir() and not repo.is_symlink():
        git("add", "-A", "--", ".", ":(exclude).super-team", git_dir=gd, work_tree=repo)
        diff = git("diff", "--cached", "--binary", "HEAD", git_dir=gd, work_tree=repo).stdout
        names = git(
            "diff", "--cached", "--name-status", "-z", "HEAD", git_dir=gd, work_tree=repo
        ).stdout
    else:
        diff, names = b"", b""
        meta["repo_missing"] = True
    rm_rf(gd)
    meta["patch_bytes"] = len(diff)
    if len(diff) > MAX_PATCH:
        meta["patch_truncated"] = True
        diff = b""
    home = Path("/work/home")
    hashes = {}
    for name in ("remote-settings.json", "policy-limits.json"):
        p = home / ".claude" / name
        if p.is_file() and not p.is_symlink():
            hashes[name] = hashlib.sha256(p.read_bytes()).hexdigest()
    meta["claude_fetched_settings_sha256"] = hashes
    # The host accepts regular GNU tar headers and one bounded long-name record per file.
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|", format=tarfile.GNU_FORMAT) as tf:
        tar_add_bytes(tf, diff, "patch.diff")
        tar_add_bytes(tf, names, "files.txt")
        tar_add_bytes(tf, json.dumps(meta, sort_keys=True).encode(), "meta.json")
        tar_add_tree(tf, home / ".claude" / "projects", "claude/projects")
        tar_add_tree(tf, home / ".codex" / "sessions", "codex/sessions")
        auth = home / ".codex" / "auth.json"
        try:
            st = auth.lstat()
        except OSError:
            st = None
        if st is not None and stat.S_ISREG(st.st_mode) and st.st_size <= MAX_AUTH:
            tar_add_file(tf, auth, "codex-auth/auth.json", MAX_AUTH)
        if repo.is_dir() and not repo.is_symlink():
            for run, f in state_files(repo):
                tar_add_file(tf, f, f"probes/super-team/{run}/state.yaml", MAX_STATE)


if __name__ == "__main__":
    main()
