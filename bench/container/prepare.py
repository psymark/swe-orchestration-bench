"""Prepare a trial volume: a fresh single-commit repo and the config homes (DESIGN §3.4, §4).

Runs with no network. Mounts: /task/repo (ro), /seed (ro), /work (the trial volume).
Prints {"base_commit": ...} on stdout.
"""

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, "/bench")
from _common import copy_tree, git

WORK = Path("/work")


def main() -> None:
    os.umask(0o022)
    repo = WORK / "repo"
    if repo.exists():
        sys.exit("volume is not fresh")
    copy_tree(Path("/task/repo"), repo, skip_git=True)
    # No remotes, tags, other refs or reflog: the agent can't `git log` its way to an answer.
    git("init", "-q", "-b", "main", cwd=repo)
    git("add", "-A", cwd=repo)
    git("commit", "-q", "--allow-empty", "-m", "base", cwd=repo)
    base = git("rev-parse", "HEAD", cwd=repo).stdout.decode().strip()
    git("reflog", "expire", "--expire=all", "--all", cwd=repo)

    home = WORK / "home"
    for d in (".claude", ".codex"):
        (home / d).mkdir(parents=True, exist_ok=True)
    seed = Path("/seed")
    if (seed / "claude").is_dir():
        copy_tree(seed / "claude", home / ".claude")
    if (seed / "codex").is_dir():
        copy_tree(seed / "codex", home / ".codex")
    (home / ".gitconfig").write_text(
        "[user]\n\tname = bench agent\n\temail = agent@bench.invalid\n"
    )
    meta = WORK / ".bench"
    meta.mkdir(exist_ok=True)
    for name in ("prompt.md", "fake.json"):
        if (seed / name).is_file():
            (meta / name).write_bytes((seed / name).read_bytes())
    print(json.dumps({"base_commit": base}))


if __name__ == "__main__":
    main()
