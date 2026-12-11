"""Helpers shared by the scripts that run inside containers (mounted read-only at /bench).

Standard library only: task images may have nothing but python3 and git.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tarfile
from pathlib import Path

GIT_ENV = {
    "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
    "HOME": "/tmp",
    "LANG": "C.UTF-8",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_AUTHOR_NAME": "bench",
    "GIT_AUTHOR_EMAIL": "bench@localhost",
    "GIT_COMMITTER_NAME": "bench",
    "GIT_COMMITTER_EMAIL": "bench@localhost",
    "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z",
    "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z",
}
# Never run hooks, fsmonitor or signing, whatever a work tree contains.
GIT_SAFE = [
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "core.autocrlf=false",
]


def git(
    *args: str,
    cwd: str | Path | None = None,
    git_dir: str | Path | None = None,
    work_tree: str | Path | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess:
    pre = ["git", *GIT_SAFE]
    if git_dir:
        pre += [f"--git-dir={git_dir}"]
    if work_tree:
        pre += [f"--work-tree={work_tree}"]
    return subprocess.run([*pre, *args], cwd=cwd, env=GIT_ENV, capture_output=True, check=check)


def commit_base(repo: Path) -> None:
    """Give preparation and grading the same initial tree and commit metadata."""
    git("init", "-q", "-b", "main", cwd=repo)
    git("add", "-A", cwd=repo)
    git("commit", "-q", "--allow-empty", "-m", "base", cwd=repo)


def rm_rf(p: Path) -> None:
    if p.is_symlink() or p.is_file():
        p.unlink()
    elif p.exists():
        shutil.rmtree(p)


def copy_tree(src: Path, dst: Path, skip_git: bool = True) -> None:
    """Copy regular files and directories only; never follow or copy symlinks."""
    for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
        rel = Path(dirpath).relative_to(src)
        if skip_git:
            dirnames[:] = [d for d in dirnames if d != ".git"]
        (dst / rel).mkdir(parents=True, exist_ok=True)
        for name in filenames:
            s = Path(dirpath) / name
            st = s.lstat()
            if stat.S_ISREG(st.st_mode):
                shutil.copy2(s, dst / rel / name, follow_symlinks=False)


def tar_add_tree(tf: tarfile.TarFile, src: Path, arc: str, max_file: int = 200 << 20) -> None:
    """Add regular files under src to the tar under arc/. Symlinks and special files are skipped."""
    if not src.is_dir() or src.is_symlink():
        return
    for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
        dirnames.sort()
        for name in sorted(filenames):
            p = Path(dirpath) / name
            st = p.lstat()
            if not stat.S_ISREG(st.st_mode):
                continue
            if st.st_size > max_file:
                raise ValueError("transcript exceeds the collection limit")
            tar_add_file(tf, p, f"{arc}/{p.relative_to(src).as_posix()}")


def tar_add_file(
    tf: tarfile.TarFile, path: Path, arcname: str, max_file: int | None = None
) -> None:
    """Add one regular file, opened without following links and sized from the open file."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode):
            return
        if max_file is not None and st.st_size > max_file:
            raise ValueError(f"{arcname} exceeds the collection limit")
        ti = tarfile.TarInfo(arcname)
        ti.size = st.st_size
        ti.mode = 0o600
        tf.addfile(ti, f)


def tar_add_bytes(tf: tarfile.TarFile, data: bytes, arcname: str) -> None:
    import io

    ti = tarfile.TarInfo(arcname)
    ti.size = len(data)
    ti.mode = 0o600
    tf.addfile(ti, io.BytesIO(data))
