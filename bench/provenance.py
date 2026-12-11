"""Where an installed skill came from (DESIGN §4): the commit and dirty flag of its source.

Running `git status` in a repository obeys that repository's own config. `core.fsmonitor` runs a
command, clean filters and textconv drivers run on changed files, and `include.path` pulls in
more of the same. An arm may install from any directory, so this reader never runs git in the
source repository. It reads HEAD and refs as files, and asks git for exactly one thing: the
committed tree (`ls-tree`). That runs from a private git directory with an empty config that only
borrows the repository's object store, so no repository config, hook, filter or fsmonitor
applies. `ls-tree` converts nothing.

Dirty means the installed files differ from that tree. Blob ids are computed here from the files
the bench actually installs (untracked and ignored files included, `.git` excluded as in
bench/arm.py), and executable bits are compared. A checkout with CRLF conversion therefore reads
as dirty.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from pathlib import Path

from bench import sandbox
from bench.arm import INSTALL_SKIP
from bench.paths import tree_files, tree_sha256

MAX_DEPTH = 64
MAX_SMALL = 64 << 10
HEX_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
REF_RE = re.compile(r"refs/[A-Za-z0-9._/-]{1,200}")


def _small(path: Path, limit: int = MAX_SMALL) -> str | None:
    """A small regular file's text, never through a link."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
            return None
        return f.read(limit).decode("utf-8", "replace")


def find_repo(path: Path) -> tuple[Path, Path, Path] | None:
    """(work tree root, git dir, common dir) of the repository containing path."""
    cur = path.resolve()
    if not cur.is_dir():
        cur = cur.parent
    for _ in range(MAX_DEPTH):
        dot = cur / ".git"
        if dot.is_symlink():
            return None  # unknown: never follow it, and never climb past it to an outer repo
        if dot.is_dir():
            gitdir = dot
        elif dot.is_file():
            text = _small(dot) or ""
            if not text.startswith("gitdir: "):
                return None
            gitdir = (cur / text[8:].strip()).resolve()
        else:
            if cur.parent == cur:
                return None
            cur = cur.parent
            continue
        common = gitdir
        rel = _small(gitdir / "commondir")
        if rel is not None:
            common = (gitdir / rel.strip()).resolve()
        return cur, gitdir, common
    return None


def _packed(common: Path, ref: str) -> str | None:
    for line in (_small(common / "packed-refs", 16 << 20) or "").splitlines():
        oid, _, name = line.partition(" ")
        if name == ref and HEX_RE.fullmatch(oid):
            return oid
    return None


def read_head(gitdir: Path, common: Path) -> str | None:
    head = (_small(gitdir / "HEAD") or "").strip()
    for _ in range(5):
        if HEX_RE.fullmatch(head):
            return head
        if not head.startswith("ref: "):
            return None
        ref = head[5:].strip()
        if not REF_RE.fullmatch(ref) or any(p in ("", ".", "..") for p in ref.split("/")):
            return None
        for base in (gitdir, common):
            text = _small(base / ref)
            if text is not None:
                head = text.strip()
                break
        else:
            head = _packed(common, ref) or ""
    return None


def _blob_id(path: Path, algo: str) -> str:
    h = hashlib.new(algo)
    with path.open("rb") as f:
        h.update(b"blob %d\0" % os.fstat(f.fileno()).st_size)
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def _installed(src: Path, algo: str) -> dict[str, tuple[str, bool]]:
    files = tree_files(src, INSTALL_SKIP) if src.is_dir() else [src]
    out = {}
    for f in files:
        rel = f.relative_to(src).as_posix() if src.is_dir() else ""
        out[rel] = (_blob_id(f, algo), bool(f.stat().st_mode & stat.S_IXUSR))
    return out


def _committed(tree: bytes, prefix: str) -> dict[str, tuple[str, bool]]:
    out = {}
    for entry in tree.split(b"\0"):
        if not entry:
            continue
        meta, _, name = entry.partition(b"\t")
        mode, kind, oid = meta.decode().split(" ")
        path = os.fsdecode(name)
        if prefix and path != prefix and not path.startswith(prefix + "/"):
            continue
        rel = path[len(prefix) :].lstrip("/") if prefix else path
        # Links and submodules are never installed, so their presence makes the tree differ.
        out[rel] = (
            oid if kind == "blob" and mode != "120000" else f"{kind}:{mode}",
            mode == "100755",
        )
    return out


def git_provenance(src: Path) -> dict | None:
    """{"commit", "dirty", "path_in_repo"}, or None outside a git repository. Never records the
    absolute path: results may be shared."""
    found = find_repo(src)
    if found is None:
        return None
    root, gitdir, common = found
    commit = read_head(gitdir, common)
    if commit is None:
        return {"commit": None, "dirty": None, "error": "unreadable HEAD"}
    rel = src.resolve().relative_to(root).as_posix()
    rel = "" if rel == "." else rel
    algo = "sha1" if len(commit) == 40 else "sha256"
    tree = sandbox.git_ls_tree(common / "objects", commit, rel, algo)
    if tree is None:
        return {"commit": commit, "dirty": None, "path_in_repo": rel, "error": "ls-tree failed"}
    committed = _committed(tree, rel if src.is_dir() else "")
    if not src.is_dir() and len(committed) == 1:
        committed = {"": next(iter(committed.values()))}
    return {"commit": commit, "dirty": committed != _installed(src, algo), "path_in_repo": rel}


def install_record(items: list[tuple[str, Path]]) -> list[dict]:
    out = []
    for name, src in items:
        digest = (
            tree_sha256(src, INSTALL_SKIP)
            if src.is_dir()
            else hashlib.sha256(src.read_bytes()).hexdigest()
        )
        out.append({"name": name, "sha256": digest, "git": git_provenance(src)})
    return out
