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

The report goes to the inherited fd in the last argument, rewritten every few tests so that a
grading timeout still keeps the outcomes so far.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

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

# 3. Run the tests in a child that inherits only the report fd.
RUNNER = r"""
import json, os, sys
import pytest

fd, keep = int(sys.argv[1]), set(json.load(open(sys.argv[2])))
results = {}
since = 0


def flush():
    data = json.dumps({"tests": results}).encode()
    os.lseek(fd, 0, 0)
    os.ftruncate(fd, 0)
    os.write(fd, data)


class Recorder:
    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, session, config, items):
        drop = [i for i in items if i.nodeid not in keep]
        items[:] = [i for i in items if i.nodeid in keep]
        config.hook.pytest_deselected(items=drop)

    def pytest_runtest_logreport(self, report):
        global since
        if report.when == "call":
            if report.passed:
                results[report.nodeid] = "pass"
            elif report.skipped:
                results[report.nodeid] = "skip"  # includes xfail
            else:
                results[report.nodeid] = "fail"
        elif report.failed:
            results[report.nodeid] = "error"
        elif report.skipped:
            results[report.nodeid] = "skip"
        since += 1
        if since >= 20:
            since = 0
            flush()

    def pytest_sessionfinish(self, session, exitstatus):
        flush()


code = pytest.main(sys.argv[3:], plugins=[Recorder()])
os.close(fd)
sys.exit(int(code))
"""
files = sorted({n.split("::")[0] for n in keep})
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
os.set_inheritable(fd, True)
proc = subprocess.run(
    [python, "-s", "-P", "-c", RUNNER, str(fd), str(hidden / "selection.json"), *args, *files],
    cwd=repo, env=env, stdin=subprocess.DEVNULL, pass_fds=(fd,),
)  # fmt: skip
os.close(fd)
sys.exit(0 if proc.returncode in (0, 1) else proc.returncode)
