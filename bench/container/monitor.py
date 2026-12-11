"""Watch a running trial from a second container (DESIGN §7). Mounted next to the agent with no
network, Docker's default seccomp and the trial volume read-only.

Usage: monitor.py <interval_s> <scan_interval_s> <max_entries>
Prints one JSON report per interval on stdout:
  claude/codex  token usage read live from transcripts and rollouts (bench/usage, at /pylib)
  disk          bytes allocated under /work, entries, unreadable entries (every scan)
  free_bytes, free_inodes  free space on the volume's filesystem (every report)
  activity_age_s  seconds since anything under /work last changed (inode ctime, which an
                unprivileged process cannot set, measured on the container's own clock)
Everything read is agent-writable; the readers are bounded and never follow links.
"""

import json
import os
import stat
import sys
import threading
import time

sys.path.insert(0, "/pylib")
from usage import claude, codex

WORK = "/work"
PROJECTS = "/work/home/.claude/projects"
SESSIONS = "/work/home/.codex/sessions"


MAX_DEPTH = 256  # deeper nesting is hidden from the scan, so it counts as unreadable
GONE = (FileNotFoundError, NotADirectoryError)  # removed or replaced while scanning
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class _Dir:
    """An open directory and how many of its subdirectories are still waiting to be opened."""

    __slots__ = ("fd", "pending")

    def __init__(self, fd: int) -> None:
        self.fd, self.pending = fd, 0


def scan(root: str, max_entries: int) -> dict:
    """Allocated bytes (hard links once), entry count and newest ctime, without following links.

    Walks by directory file descriptor, so path length never limits the depth, and keeps open
    only the directories on the current path. Anything that exists but can't be measured (a
    directory that can't be opened or listed, an entry that can't be stat'ed, nesting deeper
    than MAX_DEPTH) counts as unreadable: hidden bytes and entries stop the trial (DESIGN §7).
    Entries removed during the scan are simply gone."""
    t0 = time.monotonic()
    blocks = entries = unreadable = 0
    inodes: set[tuple[int, int]] = set()
    newest = os.lstat(root).st_ctime_ns
    over = False
    open_dirs: list[_Dir] = []
    # (parent, name, depth): the directory is opened when popped, relative to its parent.
    stack: list[tuple[_Dir | None, str, int]] = [(None, root, 0)]

    def release(d: _Dir) -> None:
        os.close(d.fd)
        open_dirs.remove(d)

    try:
        while stack and not over:
            parent, name, depth = stack.pop()
            try:
                fd = os.open(name, DIR_FLAGS, dir_fd=parent.fd if parent else None)
            except GONE:
                fd = None
            except OSError:
                fd = None
                unreadable += 1
            if parent is not None:
                parent.pending -= 1
                if parent.pending == 0:
                    release(parent)
            if fd is None:
                continue
            d = _Dir(fd)
            open_dirs.append(d)
            try:
                names = [e.name for e in os.scandir(fd)]
            except GONE:
                names = []
            except OSError:
                names = []
                unreadable += 1
            for child in names:
                entries += 1
                if entries > max_entries:
                    over = True
                    break
                try:
                    st = os.stat(child, dir_fd=fd, follow_symlinks=False)
                except GONE:
                    continue
                except OSError:
                    unreadable += 1
                    continue
                newest = max(newest, st.st_ctime_ns)
                if stat.S_ISDIR(st.st_mode):
                    if depth + 1 > MAX_DEPTH:
                        unreadable += 1
                    else:
                        stack.append((d, child, depth + 1))
                        d.pending += 1
                elif st.st_nlink > 1:
                    key = (st.st_dev, st.st_ino)
                    if key in inodes:
                        continue
                    inodes.add(key)
                blocks += st.st_blocks
            if d.pending == 0:
                release(d)
    finally:
        for d in list(open_dirs):
            release(d)
    vfs = os.statvfs(root)
    return {
        "bytes": blocks * 512,
        "entries": entries,
        "over_limit": over,
        "unreadable_dirs": unreadable,
        **free_space(vfs),
        "newest_ctime_ns": newest,
        "seconds": round(time.monotonic() - t0, 2),
    }


def free_space(vfs: os.statvfs_result) -> dict:
    """Free bytes and inodes. Filesystems that allocate inodes dynamically report none (None)."""
    return {
        "free_bytes": vfs.f_bavail * vfs.f_frsize,
        "free_inodes": vfs.f_favail if vfs.f_files else None,
    }


class Scanner(threading.Thread):
    def __init__(self, interval: float, max_entries: int) -> None:
        super().__init__(daemon=True)
        self.interval, self.max_entries = interval, max_entries
        self.result: dict | None = None
        self.seq = 0
        self.error: str | None = None

    def run(self) -> None:
        while True:
            try:
                result = scan(WORK, self.max_entries)
            except Exception as e:  # report and stop: the host kills the trial on silence
                self.error = e.__class__.__name__
                return
            self.seq += 1
            self.result = {**result, "seq": self.seq}
            time.sleep(self.interval)


def main() -> None:
    interval, scan_interval, max_entries = float(sys.argv[1]), float(sys.argv[2]), int(sys.argv[3])
    scanner = Scanner(scan_interval, max_entries)
    scanner.start()
    transcripts, rollouts = claude.Transcripts(), codex.Rollouts()
    seq = 0
    while True:
        transcripts.scan(PROJECTS)
        rollouts.scan(SESSIONS)
        if scanner.error:
            print(json.dumps({"type": "error", "error": scanner.error}), flush=True)
            sys.exit(1)
        disk = scanner.result
        vfs = os.statvfs(WORK)  # cheap, so free space is checked on every report, not every scan
        seq += 1
        report = {
            "type": "report",
            "seq": seq,
            "claude": transcripts.summary(),
            "codex": rollouts.summary(),
            "disk": disk,
            **free_space(vfs),
            "activity_age_s": None
            if disk is None
            else round(max(0, time.time_ns() - disk["newest_ctime_ns"]) / 1e9, 1),
        }
        sys.stdout.write(json.dumps(report, sort_keys=True) + "\n")
        sys.stdout.flush()
        time.sleep(interval)


if __name__ == "__main__":
    main()
