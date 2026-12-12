"""Path checks for anything that comes from task or arm data (DESIGN §5.0.2)."""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path

from bench.errors import UnsafePathError

REPO_ROOT = Path(__file__).resolve().parent.parent


def safe_join(root: Path, rel: str) -> Path:
    """Join a relative path from untrusted data onto root and check it stays inside root.

    Rejects absolute paths, `..` components and anything that resolves (through symlinks)
    outside root. Returns the resolved path; it need not exist.
    """
    if not isinstance(rel, str) or not rel or "\x00" in rel:
        raise UnsafePathError(f"invalid relative path: {rel!r}")
    p = Path(rel)
    if p.is_absolute() or ".." in p.parts:
        raise UnsafePathError(f"path must be relative and must not contain '..': {rel!r}")
    root_r = root.resolve()
    full = (root_r / p).resolve()
    if full != root_r and root_r not in full.parents:
        raise UnsafePathError(f"path escapes {root_r}: {rel!r}")
    return full


def regular_file(root: Path, rel: str) -> Path:
    """safe_join for dataset content that must be a regular file. The entry itself may not be a
    link, not even one that stays inside root."""
    full = safe_join(root, rel)
    if (root / rel).is_symlink() or not full.is_file():
        raise UnsafePathError(f"{rel!r} under {root} is not a regular file")
    return full


def check_relative(rel: str) -> str:
    """Validate a relative path used in a container (no root, no `..`); return it normalised."""
    if not isinstance(rel, str) or not rel or "\x00" in rel or "\n" in rel:
        raise UnsafePathError(f"invalid relative path: {rel!r}")
    p = Path(rel)
    if p.is_absolute() or ".." in p.parts:
        raise UnsafePathError(f"path must be relative and must not contain '..': {rel!r}")
    return p.as_posix()


def tree_files(root: Path, skip: tuple[str, ...] = ()) -> list[Path]:
    """Regular files under root, sorted. Refuses symlinks, devices, FIFOs and sockets.
    Entries named in `skip` (for example `.git` in an installed skill) are left out entirely."""
    # followlinks=False only applies below the starting directory.
    if root.is_symlink():
        raise UnsafePathError(f"symlinked tree root: {root}")
    out: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in skip)
        filenames = [f for f in filenames if f not in skip]
        for name in dirnames + filenames:
            full = Path(dirpath) / name
            mode = full.lstat().st_mode
            if stat.S_ISLNK(mode):
                raise UnsafePathError(f"symlinks are not allowed here: {full}")
            if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                raise UnsafePathError(f"special files are not allowed here: {full}")
            if stat.S_ISREG(mode):
                out.append(full)
    return sorted(out)


def tree_sha256(root: Path, skip: tuple[str, ...] = ()) -> str:
    """Content hash of a directory tree: relative paths, executable bits and file contents."""
    h = hashlib.sha256()
    for f in tree_files(root, skip):
        rel = f.relative_to(root).as_posix().encode()
        exe = b"x" if f.stat().st_mode & 0o111 else b"-"
        h.update(len(rel).to_bytes(4, "big") + rel + exe)
        with f.open("rb") as fh:
            h.update(os.fstat(fh.fileno()).st_size.to_bytes(8, "big"))
            while chunk := fh.read(1 << 20):
                h.update(chunk)
    return h.hexdigest()


def tree_size(root: Path, skip: tuple[str, ...] = ()) -> int:
    return sum(f.stat().st_size for f in tree_files(root, skip))
