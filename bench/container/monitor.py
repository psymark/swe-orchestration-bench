"""Watch a running trial from a second container (DESIGN §7). Mounted next to the agent with no
network, Docker's default seccomp and the trial volume read-only.

Usage: monitor.py <interval_s> <scan_interval_s> <max_entries>
Prints one JSON report per interval on stdout:
  claude/codex  token usage read live from transcripts and rollouts (bench/usage, at /pylib)
  disk          bytes allocated under /work, entries, unreadable directories (every scan)
  free_bytes    free space on the volume's filesystem (every report)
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


def scan(root: str, max_entries: int) -> dict:
    """Allocated bytes (hard links once), entry count and newest ctime, without following links."""
    t0 = time.monotonic()
    blocks = entries = unreadable = 0
    inodes: set[tuple[int, int]] = set()
    newest = os.lstat(root).st_ctime_ns
    over = False
    stack = [root]
    while stack and not over:
        d = stack.pop()
        try:
            it = os.scandir(d)
        except PermissionError:
            unreadable += 1
            continue
        except OSError:
            continue
        with it:
            for e in it:
                entries += 1
                if entries > max_entries:
                    over = True
                    break
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                newest = max(newest, st.st_ctime_ns)
                if stat.S_ISDIR(st.st_mode):
                    stack.append(e.path)
                elif st.st_nlink > 1:
                    key = (st.st_dev, st.st_ino)
                    if key in inodes:
                        continue
                    inodes.add(key)
                blocks += st.st_blocks
    vfs = os.statvfs(root)
    return {
        "bytes": blocks * 512,
        "entries": entries,
        "over_limit": over,
        "unreadable_dirs": unreadable,
        "free_bytes": vfs.f_bavail * vfs.f_frsize,
        "newest_ctime_ns": newest,
        "seconds": round(time.monotonic() - t0, 2),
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
            "free_bytes": vfs.f_bavail * vfs.f_frsize,
            "activity_age_s": None
            if disk is None
            else round(max(0, time.time_ns() - disk["newest_ctime_ns"]) / 1e9, 1),
        }
        sys.stdout.write(json.dumps(report, sort_keys=True) + "\n")
        sys.stdout.flush()
        time.sleep(interval)


if __name__ == "__main__":
    main()
