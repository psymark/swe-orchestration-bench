"""Grade a patch in a fresh container (DESIGN §6 step 4). No network, Docker's default seccomp.

Mounts: /task/repo, /task/hidden, /task/patch.diff and /task/grade.json (all ro), /work (a fresh
grading volume). Applies the patch to a clean base, resets protected paths, copies the hidden
tests in and runs the grade command. Prints one JSON object on stdout.

The grade command writes one JSON report to the inherited fd in its last argument.
"""

import contextlib
import ctypes
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, "/bench")
from _common import copy_tree, patched_tree

STATUSES = {"pass", "fail", "error", "skip"}
PR_SET_DUMPABLE = 4


def tail(p: Path, n: int = 4000) -> str:
    try:
        with p.open("rb") as f:
            f.seek(max(0, os.fstat(f.fileno()).st_size - n))
            data = f.read(n)
    except OSError:
        return ""
    return data[-n:].decode(errors="replace")


def main() -> None:
    # A same-uid child must not be able to reopen the supervisor's stdout via /proc/1/fd.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "cannot protect grading supervisor")
    cfg = json.loads(Path("/task/grade.json").read_text())
    repo = Path("/work/repo")
    out: dict = patched_tree(repo, cfg["protected_paths"])
    copy_tree(Path("/task/hidden"), Path("/work/hidden"))
    home = Path("/work/grade-home")
    home.mkdir(exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "BENCH_HIDDEN": "/work/hidden",
    }
    so, se = Path("/work/.grade-stdout"), Path("/work/.grade-stderr")
    t0 = time.monotonic()
    # No named file to replace at exit. The test runner closes the fd before exit hooks run.
    with tempfile.TemporaryFile() as report, so.open("wb") as fo, se.open("wb") as fe:
        proc = subprocess.Popen(
            [*cfg["command"], str(report.fileno())],
            pass_fds=(report.fileno(),),
            cwd=repo,
            env=env,
            stdout=fo,
            stderr=fe,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            code = proc.wait(timeout=cfg["timeout_s"])
            out["timed_out"] = False
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            code = proc.wait(timeout=10)
            out["timed_out"] = True
        # Nothing the tests started may still be writing when the report is read.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        report.seek(0)
        data = report.read(8 << 20)
    out["exit_code"] = code
    out["seconds"] = round(time.monotonic() - t0, 2)
    out["stdout_tail"] = tail(so)
    out["stderr_tail"] = tail(se)
    tests: dict = {}
    try:
        if len(data) < (8 << 20):
            raw = json.loads(data)
            for k, v in (raw.get("tests") or {}).items():
                if isinstance(k, str) and len(k) < 500 and isinstance(v, str) and v in STATUSES:
                    tests[k] = v
    except (OSError, ValueError, AttributeError):
        out["results_error"] = "unreadable results report"
    out["tests"] = tests
    print(json.dumps(out, sort_keys=True))


if __name__ == "__main__":
    main()
