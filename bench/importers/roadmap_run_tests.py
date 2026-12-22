"""Grade runner for a RoadmapBench Python task (DESIGN §3.3.3). Copied into the task's hidden/.

Runs in the grading container as the bench user, from the patched tree (cwd). Like the source's
tests/test.sh, it runs each target's test file in its own pytest process, so a crash in one
target can't sink another. Each child gets a pipe of its own and writes one JSON line per test;
only this parent holds the report fd, in the last argument, and it is not dumpable, so no
child can reopen the fd through /proc. pytest runs with an empty config from hidden/ and its
root there, as the source ran it from /tests, so no config or conftest.py in the agent's tree
takes part. The agent's tree is imported through PYTHONPATH, set to the task's import roots in
the tree (the tree itself by default), ahead of the copy the image installed at /app; the runner
logs which one Python finds, first and last.

One target's code can't reach what judges a later one. hidden/ is mounted read-only. Each child
imports pytest before the agent's tree is on its path, so a module planted there can't replace it.
Before each target the runner kills every process the agent's code has left behind, in whatever
session, and waits until all of them are gone. If it can't, it runs no further target. The targets
do share the agent's tree, and its code runs in each test's own process (DESIGN §6).
"""

import ctypes
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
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
tmp = repo.parent / "tmp"
tmp.mkdir(exist_ok=True)

CHILD = r"""
import sys
sys.path.remove("")  # the working directory, the agent's tree: not before pytest is loaded
import json, os
from pathlib import Path
import pytest

roots = sys.argv[2]
sys.path[:0] = ["", *roots.split(":")]
os.environ["PYTHONPATH"] = roots  # for the processes the tests start
out = os.fdopen(int(sys.argv[1]), "w", buffering=1)


def put(nodeid, status):
    path, _, rest = nodeid.partition("::")
    out.write(json.dumps([Path(path).name + "::" + rest, status]) + "\n")


class Recorder:
    def pytest_runtest_logreport(self, report):
        if report.when == "call":
            put(report.nodeid, "pass" if report.passed else "skip" if report.skipped else "fail")
        elif report.failed:
            put(report.nodeid, "error")
        elif report.skipped:
            put(report.nodeid, "skip")


code = pytest.main(sys.argv[3:], plugins=[Recorder()])
out.close()
sys.exit(int(code))
"""

# The task's import roots in the tree, such as py-polars/src. Older tasks have none: the tree.
roots = ":".join(str(repo / d) if d != "." else str(repo) for d in cfg.get("python_path", ["."]))
env = {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    "HOME": os.environ.get("HOME", str(repo.parent)),
    "LANG": "C.UTF-8",
    "TMPDIR": str(tmp),
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONHASHSEED": "0",
    "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
}
results: dict[str, str] = {}


def drain(r: int, into: dict, name: str) -> None:
    """A child's results count only for its own file: the agent's code runs in that process."""
    with os.fdopen(r) as stream:
        for line in stream:
            try:
                nodeid, status = json.loads(line)
            except ValueError:
                continue
            if (isinstance(nodeid, str) and nodeid.startswith(name + "::")
                    and status in ("pass", "fail", "error", "skip")):  # fmt: skip
                into[nodeid] = status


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


def tail(f, size: int = 500) -> str:
    end = os.fstat(f.fileno()).st_size
    return os.pread(f.fileno(), size, max(0, end - size)).decode(errors="replace").strip()


def imported_from(timeout_s: int = 300) -> str:
    """Where Python finds the package. The output goes to files: a process that the import leaves
    behind could hold a pipe open, and this runner would wait for its end."""
    code = f"import {cfg['package']} as m; print(m.__file__)"
    with tempfile.TemporaryFile(dir=tmp) as out, tempfile.TemporaryFile(dir=tmp) as err:
        try:
            subprocess.run([sys.executable, "-s", "-c", code], cwd=repo,
                           env={**env, "PYTHONPATH": roots}, stdin=subprocess.DEVNULL,
                           stdout=out, stderr=err, timeout=timeout_s)  # fmt: skip
        except subprocess.TimeoutExpired:
            return f"nowhere within {timeout_s} s"
        return tail(out) or tail(err)


found = f"{cfg['package']} imports from: {imported_from()}"
print(found, flush=True)
clean = end_all()  # what the import left running

for name in cfg["files"]:
    if not clean:
        print(f"{name}: not run, nor any later target: processes left behind won't end", flush=True)
        break
    r, w = os.pipe()
    args = ["-c", str(hidden / "pytest.ini"), "--rootdir", str(hidden), "-o", "addopts=",
            "-p", "no:cacheprovider", "--basetemp", str(tmp / name), "-q",
            str(hidden / name)]  # fmt: skip
    proc = subprocess.Popen(
        [sys.executable, "-s", "-c", CHILD, str(w), roots, *args],
        cwd=repo, env=env, stdin=subprocess.DEVNULL, pass_fds=(w,), start_new_session=True,
    )  # fmt: skip
    os.close(w)
    got: dict[str, str] = {}
    reader = threading.Thread(target=drain, args=(r, got, name), daemon=True)
    reader.start()
    try:
        proc.wait(timeout=cfg["file_timeout_s"])
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, 9)
        proc.wait()
        print(f"{name}: stopped after {cfg['file_timeout_s']} s", flush=True)
    # With every process gone the pipe has no writer, so the reader gets to its end. One that won't
    # end may hold the pipe for good: the reader keeps what it has, and is left waiting.
    clean = end_all()
    reader.join(timeout=10 if clean else 1)
    print(f"{name}: exit {proc.returncode}, {len(got)} results", flush=True)
    results.update(got)
# Again last: the grade record keeps only the tail of this output, which failures fill.
print(found, flush=True)

with os.fdopen(fd, "w") as report:
    json.dump({"tests": results}, report)
