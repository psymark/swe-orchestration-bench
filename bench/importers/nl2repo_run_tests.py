"""Grade runner for an NL2Repo-Pro Python task (DESIGN §3.3.2). Copied into the task's hidden/.

Runs in the grading container as the bench user, from the patched tree (cwd), with the source's
verifier image: its interpreter at /opt/venv and the hidden tests baked in at /tests/repo. It
follows the source's own verifier (tests/test.sh) where the bench sandbox allows:

1. Install the tree with the image's own install program, as the verifier does, but with pip
   pointed at /work/site, because the image's venv belongs to root. A failed install is
   recorded and the tests still run.
2. Remove every conftest.py the agent wrote, then place the hidden tests and the source's data
   files over the tree.
3. Run the selected tests with pytest under the verifier's config file, plugin autoload off,
   only the image's own plugins and the source's per-test deadline, recording each outcome.

The report goes to the inherited fd in the last argument, rewritten every few seconds so that a
grading timeout still keeps the outcomes so far. A pytest that dies inside a test is restarted
on the tests not reached yet, with that test counted as an error.
"""

import ctypes
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

# The tests run the agent's code as this same user. Without this, a process they start could
# reopen the report fd through /proc/<pid>/fd and rewrite the outcomes (DESIGN §6).
if ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE to 0
    raise OSError(ctypes.get_errno(), "cannot protect the grade runner")
fd = int(sys.argv[-1])
os.set_inheritable(fd, False)
hidden = Path(os.environ["BENCH_HIDDEN"])
cfg = json.loads((hidden / "run_tests.json").read_text())
keep = json.loads((hidden / "selection.json").read_text())
repo = Path.cwd()
tests_root = Path(cfg["tests_root"])
python = cfg["python"]
work = repo.parent
site = work / "site"
tmp = work / "tmp"
tmp.mkdir(exist_ok=True)
env = {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    "HOME": os.environ.get("HOME", str(work)),
    "LANG": "C.UTF-8",
    "TMPDIR": str(tmp),
    "PYTHONDONTWRITEBYTECODE": "1",
}

pythonpath = [str(repo / e) for e in cfg["pythonpath"]] + [str(site / cfg["site_packages"])]

# 1. Install. The agent's build backend runs here, before any test is placed.
install_env = {
    **env,
    "TREE_DIR": str(repo),
    "PIP_PREFIX": str(site),
    "PIP_NO_INDEX": "1",
    "PIP_DISABLE_PIP_VERSION_CHECK": "1",
    "PYTHONPATH": ":".join(pythonpath),
}
install = subprocess.run(
    ["/bin/bash", cfg["install"]],
    cwd=repo, env=install_env, capture_output=True, stdin=subprocess.DEVNULL, timeout=900,
)  # fmt: skip
print(f"install exit {install.returncode}", flush=True)
sys.stdout.write(install.stdout.decode(errors="replace")[-4000:])
sys.stderr.write(install.stderr.decode(errors="replace")[-4000:])

# 2. Place the hidden tests. Only conftest.py files the source ships survive.
for dirpath, dirnames, filenames in os.walk(repo, followlinks=False):
    dirnames[:] = [d for d in dirnames if d != ".git"]
    if "conftest.py" in filenames:
        os.unlink(os.path.join(dirpath, "conftest.py"))
for rel in cfg["restore"]:
    dst, src = repo / rel, tests_root / rel
    if dst.is_symlink() or dst.is_file():
        dst.unlink()
    elif dst.exists():
        shutil.rmtree(dst)
    if src.is_dir():
        shutil.copytree(src, dst, symlinks=True)
    elif src.is_file():
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
shutil.copy2(cfg["pytest_config"], work / "bench-pytest.toml")

# 3. Run the tests in a child that inherits no fd. It notes each test as it starts and appends
# each outcome to a progress file. If the child dies inside a test (the kernel's OOM killer, a
# crash, os._exit), that test is an error and a fresh child runs the tests not reached yet, as
# the source's verifier does. This parent alone writes the report, every few seconds.
RUNNER = r"""
import json, sys
import pytest

started, progress, keep = sys.argv[1], sys.argv[2], set(json.load(open(sys.argv[3])))
out = open(progress, "a", buffering=1)
worst = {}


class Recorder:
    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, session, config, items):
        drop = [i for i in items if i.nodeid not in keep]
        items[:] = [i for i in items if i.nodeid in keep]
        config.hook.pytest_deselected(items=drop)

    def pytest_runtest_logstart(self, nodeid, location):
        with open(started, "w") as f:
            f.write(nodeid)

    def pytest_runtest_logreport(self, report):
        status = worst.get(report.nodeid, "pass")
        if report.failed and status != "error":
            status = "fail" if report.when == "call" else "error"
        elif report.skipped and status == "pass":
            status = "skip"  # includes xfail
        worst[report.nodeid] = status
        if report.when == "teardown":
            out.write(f"{worst.pop(report.nodeid)}\t{report.nodeid}\n")


code = pytest.main(sys.argv[4:], plugins=[Recorder()])
out.close()
sys.exit(int(code))
"""
args = [
    "-c", str(work / "bench-pytest.toml"), "--rootdir", str(repo), "-o", "addopts=",
    "-p", "no:cacheprovider", "--continue-on-collection-errors",
    "--basetemp", str(tmp / "pytest"), "-q", "-rN",
]  # fmt: skip
for plugin in [*cfg["plugins"], "nl2repo_deadline"]:
    args += ["-p", plugin]
env.update(cfg["env"])
env["PYTHONHASHSEED"] = "0"
env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
env["NL2REPO_CASE_TIMEOUT_SEC"] = str(cfg["case_timeout_s"])
env["PYTHONPATH"] = ":".join([*pythonpath, cfg["plugin_dir"]])

MAX_RESTARTS = 25
STATUSES = ("pass", "fail", "error", "skip")
started, progress = tmp / "bench-started", tmp / "bench-progress.tsv"
results: dict[str, str] = {}


def write_report() -> None:
    data = json.dumps({"tests": results}).encode()
    os.lseek(fd, 0, 0)
    os.ftruncate(fd, 0)
    os.write(fd, data)


def read_progress(pos: int, pending: set) -> int:
    with progress.open("rb") as f:
        f.seek(pos)
        chunk = f.read()
    end = chunk.rfind(b"\n") + 1
    for line in chunk[:end].decode(errors="replace").splitlines():
        status, _, nodeid = line.partition("\t")
        if status in STATUSES and nodeid in pending and nodeid not in results:
            results[nodeid] = status
    return pos + end


remaining, final = list(keep), 0
for attempt in range(MAX_RESTARTS + 1):
    selection = tmp / f"bench-selection-{attempt}.json"
    selection.write_text(json.dumps(remaining))
    pending = set(remaining)
    started.unlink(missing_ok=True)
    progress.write_bytes(b"")
    files = sorted({n.split("::")[0] for n in remaining})
    proc = subprocess.Popen(
        [python, "-s", "-P", "-c", RUNNER, str(started), str(progress), str(selection),
         *args, *files],
        cwd=repo, env=env, stdin=subprocess.DEVNULL,
    )  # fmt: skip
    pos = 0
    while proc.poll() is None:
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pos = read_progress(pos, pending)
            write_report()
    read_progress(pos, pending)
    final = proc.returncode
    if final in (0, 1, 5):  # finished, with or without failures; 5: nothing collected
        final = 0
        break
    crashed = started.read_text() if started.exists() else ""
    if crashed not in pending or crashed in results:
        print(f"\nbench: pytest exited {final} outside a test; the rest stay unreached", flush=True)
        break
    results[crashed] = "error"
    remaining = [n for n in remaining if n not in results]
    print(f"\nbench: pytest exited {final} during {crashed}: counted as an error, "
          f"{len(remaining)} test(s) left", flush=True)  # fmt: skip
    if not remaining:
        final = 0
        break
else:
    print(f"\nbench: stopped after {MAX_RESTARTS} restarts; the rest stay unreached", flush=True)
write_report()
os.close(fd)
sys.exit(0 if final == 0 else 128 + abs(final) if final < 0 else final)
