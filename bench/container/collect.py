"""Collect a finished trial (DESIGN §6 step 3). Runs with no network after the agent has exited.

The diff is computed in a fresh git directory against the pristine task repo (/task/repo), never
with the agent's own .git, whose config and hooks the agent controls. Writes a tar to stdout:
patch.diff, meta.json, claude/ (transcripts) and codex/ (rollouts).
Mounts: /task/repo (ro), /work (the trial volume).
"""

import hashlib
import json
import secrets
import sys
import tarfile
from pathlib import Path

sys.path.insert(0, "/bench")
from _common import git, rm_rf, tar_add_bytes, tar_add_tree

MAX_PATCH = 64 << 20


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
        names = (
            git("diff", "--cached", "--name-status", "HEAD", git_dir=gd, work_tree=repo)
            .stdout.decode(errors="replace")
            .splitlines()
        )
    else:
        diff, names = b"", []
        meta["repo_missing"] = True
    rm_rf(gd)
    meta["patch_bytes"] = len(diff)
    meta["files_changed"] = len(names)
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
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as tf:
        tar_add_bytes(tf, diff, "patch.diff")
        tar_add_bytes(tf, "\n".join(names).encode(), "files.txt")
        tar_add_bytes(tf, json.dumps(meta, sort_keys=True).encode(), "meta.json")
        tar_add_tree(tf, home / ".claude" / "projects", "claude/projects")
        tar_add_tree(tf, home / ".codex" / "sessions", "codex/sessions")


if __name__ == "__main__":
    main()
