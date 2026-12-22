"""Grade runner for a task whose tests are plain `test_*` functions (DESIGN §3.3.4). Copied
into the task's hidden/.

Runs in the grading container as the bench user, from the patched tree (cwd). It copies the
source's support files into the tree, as the source's tests/test.sh does, puts a `python` link
to this interpreter first on PATH (the tests call `python`; the base image has only `python3`),
then calls each test function in definition order and writes its outcome to the report fd. The
agent's code runs only in the subprocesses the tests start, which don't inherit the fd and,
because the runner is not dumpable, can't reopen it through /proc.

That code can write wherever this runner can, and the source starts its support files from the
tree. So before each test the runner kills every process an earlier one left behind, in whatever
session, waits until all of them are gone, and then makes the copies, the link and its working
directory anew (DESIGN §6). If it can't, no further test runs.
"""

import ctypes
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time
import traceback
from pathlib import Path

# The tests run the agent's code as this same user. Without this, a process they start could
# reopen the report fd through /proc/<pid>/fd and rewrite the outcomes (DESIGN §6).
libc = ctypes.CDLL(None, use_errno=True)
if libc.prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE to 0
    raise OSError(ctypes.get_errno(), "cannot protect the grade runner")
# A process whose parent dies becomes this runner's child, not PID 1's, so end_all can find it.
if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER to 1
    raise OSError(ctypes.get_errno(), "cannot adopt the processes the tests leave behind")
fd = int(sys.argv[-1])
os.set_inheritable(fd, False)
hidden = Path(os.environ["BENCH_HIDDEN"])
cfg = json.loads((hidden / "run_tests.json").read_text())
repo = Path.cwd()
path = os.environ.get("PATH", "/usr/bin:/bin")


def children() -> list[int]:
    found = []
    for entry in os.scandir("/proc"):
        if entry.name.isdigit():
            try:
                stat = Path(entry.path, "stat").read_bytes()
            except OSError:
                continue  # gone since the listing
            # "pid (name) state ppid ...", and the name can hold any bytes, ")" included.
            if int(stat.rpartition(b")")[2].split()[1]) == os.getpid():
                found.append(int(entry.name))
    return found


def end_all(timeout_s: float = 10) -> bool:
    """Kill what the agent's code left running, until this runner has no child, dead or alive.
    Then there is no descendant either: each one becomes a child here once its parents are gone.
    Killing a process group isn't enough, because a process can leave its group."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        for pid in children():
            os.kill(pid, 9)  # not reaped yet, so the id can't belong to another process
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            return True
        time.sleep(0.001)
    return False


def place() -> None:
    """What the tests start, made anew: the support files in the tree and the `python` link."""
    os.chdir(repo)  # by name: a test's code can have moved the tree this runner was in
    for name in cfg["copy_to_repo"]:
        target = repo / name
        if target.is_symlink() or target.is_file():
            target.unlink()
        elif target.is_dir():
            shutil.rmtree(target)
        shutil.copyfile(hidden / name, target)
    bindir = Path(tempfile.mkdtemp(prefix="grade-bin-", dir=repo.parent))
    (bindir / "python").symlink_to(sys.executable)
    os.environ["PATH"] = f"{bindir}:{path}"


spec = importlib.util.spec_from_file_location("bench_hidden_tests", hidden / cfg["module"])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
results = {}
for name, fn in list(vars(module).items()):
    if not (name.startswith("test_") and callable(fn)):
        continue
    if not end_all():
        print(f"{name}: not run, nor any later test: processes left behind won't end", flush=True)
        break
    try:
        place()
    except (OSError, RecursionError) as e:
        print(f"{name}: not run, nor any later test: can't put its files back: {e}", flush=True)
        break
    try:
        fn()
        results[f"{cfg['module']}::{name}"] = "pass"
        print(f"{name}: pass", flush=True)
    except AssertionError:
        results[f"{cfg['module']}::{name}"] = "fail"
        print(f"{name}: fail\n{traceback.format_exc(limit=3)}", flush=True)
    except Exception:
        results[f"{cfg['module']}::{name}"] = "error"
        print(f"{name}: error\n{traceback.format_exc(limit=3)}", flush=True)

with os.fdopen(fd, "w") as report:
    json.dump({"tests": results}, report)
