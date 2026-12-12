"""Grade runner for a task whose tests are plain `test_*` functions (DESIGN §3.3.4). Copied
into the task's hidden/.

Runs in the grading container as the bench user, from the patched tree (cwd). It copies the
source's support files into the tree, as the source's tests/test.sh does, puts a `python` link
to this interpreter first on PATH (the tests call `python`; the base image has only `python3`),
then calls each test function in definition order and writes its outcome to the report fd. The
agent's code runs only in the subprocesses the tests start, which don't inherit the fd and,
because the runner is not dumpable, can't reopen it through /proc.
"""

import ctypes
import importlib.util
import json
import os
import shutil
import sys
import traceback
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

for name in cfg["copy_to_repo"]:
    target = repo / name
    if target.is_symlink() or target.is_file():
        target.unlink()
    elif target.is_dir():
        shutil.rmtree(target)
    shutil.copyfile(hidden / name, target)
bindir = repo.parent / "grade-bin"
bindir.mkdir(exist_ok=True)
(bindir / "python").symlink_to(sys.executable)
os.environ["PATH"] = f"{bindir}:{os.environ.get('PATH', '/usr/bin:/bin')}"

spec = importlib.util.spec_from_file_location("bench_hidden_tests", hidden / cfg["module"])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
results = {}
for name, fn in list(vars(module).items()):
    if not (name.startswith("test_") and callable(fn)):
        continue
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
