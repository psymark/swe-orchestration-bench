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
"""

import ctypes
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

# The tests run the agent's code as this same user. Without this, a process they start could
# reopen the report fd through /proc/<pid>/fd and rewrite the outcomes (DESIGN §6).
if ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE to 0
    raise OSError(ctypes.get_errno(), "cannot protect the grade runner")
fd = int(sys.argv[-1])
os.set_inheritable(fd, False)
hidden = Path(os.environ["BENCH_HIDDEN"])
cfg = json.loads((hidden / "run_tests.json").read_text())
repo = Path.cwd()
tmp = repo.parent / "tmp"
tmp.mkdir(exist_ok=True)

CHILD = r"""
import json, os, sys
from pathlib import Path
import pytest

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


code = pytest.main(sys.argv[2:], plugins=[Recorder()])
out.close()
sys.exit(int(code))
"""

# The task's import roots in the tree, such as py-polars/src. Older tasks have none: the tree.
roots = [str(repo / d) if d != "." else str(repo) for d in cfg.get("python_path", ["."])]
env = {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    "HOME": os.environ.get("HOME", str(repo.parent)),
    "LANG": "C.UTF-8",
    "TMPDIR": str(tmp),
    "PYTHONPATH": ":".join(roots),
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONHASHSEED": "0",
    "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
}
results: dict[str, str] = {}


def drain(stream, into: dict, name: str) -> None:
    """A child's results count only for its own file: the agent's code runs in that process."""
    for line in stream:
        try:
            nodeid, status = json.loads(line)
        except ValueError:
            continue
        if (isinstance(nodeid, str) and nodeid.startswith(name + "::")
                and status in ("pass", "fail", "error", "skip")):  # fmt: skip
            into[nodeid] = status


where = subprocess.run(
    [sys.executable, "-s", "-c", f"import {cfg['package']} as m; print(m.__file__)"],
    cwd=repo, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=300,
)  # fmt: skip
found = f"{cfg['package']} imports from: {where.stdout.strip() or where.stderr[-500:]}"
print(found, flush=True)

for name in cfg["files"]:
    r, w = os.pipe()
    args = ["-c", str(hidden / "pytest.ini"), "--rootdir", str(hidden), "-o", "addopts=",
            "-p", "no:cacheprovider", "--basetemp", str(tmp / name), "-q",
            str(hidden / name)]  # fmt: skip
    proc = subprocess.Popen(
        [sys.executable, "-s", "-c", CHILD, str(w), *args],
        cwd=repo, env=env, stdin=subprocess.DEVNULL, pass_fds=(w,), start_new_session=True,
    )  # fmt: skip
    os.close(w)
    got: dict[str, str] = {}
    with os.fdopen(r) as stream:
        reader = threading.Thread(target=drain, args=(stream, got, name), daemon=True)
        reader.start()
        try:
            proc.wait(timeout=cfg["file_timeout_s"])
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, 9)
            proc.wait()
            print(f"{name}: stopped after {cfg['file_timeout_s']} s", flush=True)
        reader.join(timeout=10)
    print(f"{name}: exit {proc.returncode}, {len(got)} results", flush=True)
    results.update(got)
# Again last: the grade record keeps only the tail of this output, which failures fill.
print(found, flush=True)

with os.fdopen(fd, "w") as report:
    json.dump({"tests": results}, report)
