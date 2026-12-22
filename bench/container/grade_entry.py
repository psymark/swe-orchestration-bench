"""Grade a patch in a fresh container (DESIGN §6 step 4). No network, Docker's default seccomp.

Mounts: /task/repo, /task/patch.diff, /task/grade.json and /work/hidden, the hidden tests (all ro),
and /work (a fresh grading volume). Applies the patch to a clean base, resets protected paths and
runs the grade command. Prints one JSON object on stdout.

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
from typing import IO

sys.path.insert(0, "/bench")
from _common import patched_tree

STATUSES = {"pass", "fail", "error", "skip"}
PR_SET_DUMPABLE = 4


def tail(f: IO[bytes], n: int = 4000) -> str:
    f.seek(max(0, f.seek(0, os.SEEK_END) - n))
    return f.read(n).decode(errors="replace")


def main() -> None:
    # A same-uid child must not be able to reopen the supervisor's stdout via /proc/1/fd.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "cannot protect grading supervisor")
    cfg = json.loads(Path("/task/grade.json").read_text())
    repo = Path("/work/repo")
    out: dict = patched_tree(repo, cfg["protected_paths"])
    home = Path("/work/grade-home")
    home.mkdir(exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "BENCH_HIDDEN": "/work/hidden",
    }
    t0 = time.monotonic()
    # No named files: a test could put something else in their place, such as a FIFO that would
    # keep this process waiting. The test runner closes the report before exit hooks run.
    with (
        tempfile.TemporaryFile() as report,
        tempfile.TemporaryFile(dir="/work") as so,
        tempfile.TemporaryFile(dir="/work") as se,
    ):
        proc = subprocess.Popen(
            [*cfg["command"], str(report.fileno())],
            pass_fds=(report.fileno(),),
            cwd=repo,
            env=env,
            stdout=so,
            stderr=se,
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
        out["stdout_tail"] = tail(so)
        out["stderr_tail"] = tail(se)
    out["exit_code"] = code
    out["seconds"] = round(time.monotonic() - t0, 2)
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
