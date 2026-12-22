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

The source keeps its tests inside the tree, where the agent's code can write, and some of them
rely on being there. The verifier lets root own them; here everything has one owner. So (§6):

- Each test file runs in a pytest process of its own. Before each one, every process the agent's
  code left behind is dead, the build's included, and step 2 is done again.
- The code of the hidden tests comes from /tests/repo, on the image's read-only root, compiled under
  the name and path it has in the tree. So rewriting a test in the tree changes nothing.
- Data files are read from the tree. After each test the process waits while this parent compares
  the source's files there with the image's. A test that changed one is an error, and the file is
  put back. If one has changed before the first test or after the last, no test of the process
  counts. (Read-only files would stop such a write, but the tests copy them, mode and all, and
  write to the copies.)
- pytest and its plugins are loaded before the agent's tree is on the path.

Each pytest process reports through pipes of its own, for its own file's tests. Only this parent
writes the report, to the inherited fd in the last argument, every few seconds, so that a grading
timeout keeps the outcomes so far. A pytest that dies inside a test is restarted on the file's
tests not reached yet, with that test counted as an error.
"""

import contextlib
import ctypes
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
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
keep = json.loads((hidden / "selection.json").read_text())
repo = Path.cwd()
tests_root = Path(cfg["tests_root"])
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

INSTALL_TIMEOUT_S = 900
SAVE_EVERY_S = 10
MAX_RESTARTS = 25
STATUSES = ("pass", "fail", "error", "skip")

CHILD = r"""
import ast, importlib.machinery, importlib.util, json, os, sys
import pytest

told, checked, repo, tests_root, restore, path, keep = json.loads(sys.argv[1])
keep = set(json.load(open(keep)))
for pipe in (told, checked):
    os.set_inheritable(pipe, False)
worst = {}


def tell(what, nodeid):
    # Goes on once the runner has compared the source's files. It closes the pipe to stop.
    os.write(told, (json.dumps([what, nodeid]) + "\n").encode())
    if not os.read(checked, 1):
        os._exit(1)


class FromImage(importlib.machinery.SourceFileLoader):
    # Compiles a hidden module from the image's copy, under its name and path in the tree.
    def __init__(self, name, path, image, rewrite):
        super().__init__(name, path)
        self.image, self.rewrite = image, rewrite

    def get_code(self, name):
        with open(self.image, "rb") as f:
            source = f.read()
        tree = ast.parse(source, self.path)
        if self.rewrite:  # as pytest's own loader does
            self.rewrite(tree, source, self.path)
        return compile(tree, self.path, "exec", dont_inherit=True)


class HiddenModules:
    # Looks for a module in the image wherever Python would look for it in the tree.
    def __init__(self, hook):
        self.finders = (hook, importlib.machinery.PathFinder)
        asserts = getattr(sys.modules[type(hook).__module__], "rewrite_asserts", None)
        self.rewrite = asserts and (lambda *source: asserts(*source, hook.config))

    def find_spec(self, name, path=None, target=None):
        for entry in sys.path if path is None else path:
            rel = os.path.relpath(entry or ".", repo)
            if rel.startswith(".."):
                continue
            there = os.path.normpath(os.path.join(tests_root, rel))
            for finder in self.finders:
                spec = finder.find_spec(name, [there])
                if spec is None or not spec.has_location or not spec.origin.endswith(".py"):
                    continue
                file = os.path.relpath(spec.origin, tests_root)
                if not any(file == r or file.startswith(r + "/") for r in restore):
                    continue
                file = os.path.join(repo, file)
                rewrite = self.rewrite if finder is self.finders[0] else None
                package = spec.submodule_search_locations is not None
                return importlib.util.spec_from_file_location(
                    name, file, loader=FromImage(name, file, spec.origin, rewrite),
                    submodule_search_locations=[os.path.dirname(file)] if package else None)
        return None


class Recorder:
    @pytest.hookimpl(tryfirst=True)
    def pytest_load_initial_conftests(self, early_config):
        # pytest and its plugins are loaded. From here on the tree comes first, for this process
        # and for those the tests start.
        sys.meta_path.insert(0, HiddenModules(early_config.pluginmanager.rewrite_hook))
        sys.path[:0] = path
        os.environ["PYTHONPATH"] = ":".join([*path, os.environ["PYTHONPATH"]])

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, session, config, items):
        drop = [i for i in items if i.nodeid not in keep]
        items[:] = [i for i in items if i.nodeid in keep]
        config.hook.pytest_deselected(items=drop)

    def pytest_runtest_logstart(self, nodeid, location):
        tell("start", nodeid)

    def pytest_runtest_logreport(self, report):
        status = worst.get(report.nodeid, "pass")
        if report.failed and status != "error":
            status = "fail" if report.when == "call" else "error"
        elif report.skipped and status == "pass":
            status = "skip"  # includes xfail
        worst[report.nodeid] = status
        if report.when == "teardown":
            tell(worst.pop(report.nodeid), report.nodeid)


sys.exit(int(pytest.main(sys.argv[2:], plugins=[Recorder()])))
"""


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


def install() -> None:
    """The agent's build backend runs here, before any test is placed. The output goes to a file:
    a process that the build leaves behind could hold a pipe open, and the runner would wait."""
    install_env = {
        **env,
        "TREE_DIR": str(repo),
        "PIP_PREFIX": str(site),
        "PIP_NO_INDEX": "1",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "PYTHONPATH": ":".join(pythonpath),
    }
    with tempfile.TemporaryFile(dir=tmp) as out:
        proc = subprocess.Popen(
            ["/bin/bash", cfg["install"]], cwd=repo, env=install_env,
            stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True,
        )  # fmt: skip
        try:
            print(f"install exit {proc.wait(timeout=INSTALL_TIMEOUT_S)}", flush=True)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, 9)
            proc.wait()
            print(f"install stopped after {INSTALL_TIMEOUT_S} s", flush=True)
        end = os.fstat(out.fileno()).st_size
        print(os.pread(out.fileno(), 4000, max(0, end - 4000)).decode(errors="replace"), flush=True)


def changed(src: Path, dst: Path) -> Iterator[tuple[Path, Path]]:
    """The source's files, here or below, that aren't in the tree as the image has them. Files added
    beside them don't count."""
    if src.is_symlink():
        same = dst.is_symlink() and os.readlink(src) == os.readlink(dst)
    elif src.is_dir():
        if not dst.is_symlink() and dst.is_dir():
            for entry in src.iterdir():
                yield from changed(entry, dst / entry.name)
            return
        same = False
    elif src.exists():
        # The size first: a test can make a file larger than memory.
        same = (
            not dst.is_symlink() and dst.is_file() and dst.stat().st_size == src.stat().st_size
            and dst.read_bytes() == src.read_bytes()
        )  # fmt: skip
    else:  # a path the source only clears
        same = True
    if not same:
        yield src, dst


def replace(src: Path, dst: Path) -> None:
    if dst.is_symlink() or dst.is_file():
        dst.unlink()
    elif dst.is_dir():
        shutil.rmtree(dst)
    elif dst.exists():
        dst.unlink()
    if src.is_dir():
        shutil.copytree(src, dst, symlinks=True)
    elif src.is_file():
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)


def mend() -> list[str]:
    """Put the source's files that changed back, and name them."""
    found = [pair for rel in cfg["restore"] for pair in changed(tests_root / rel, repo / rel)]
    for src, dst in found:
        replace(src, dst)
    return [str(dst.relative_to(repo)) for _, dst in found]


def place() -> None:
    """Put the source's files in the tree as the image has them. Only its conftest.py files stay."""
    for dirpath, dirnames, filenames in os.walk(repo, followlinks=False):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        if "conftest.py" in filenames:
            os.unlink(os.path.join(dirpath, "conftest.py"))
    for rel in cfg["restore"]:
        replace(tests_root / rel, repo / rel)


class Outcomes:
    """What one pytest process reports. Its results count only for the tests it was started for,
    and the first one stands."""

    def __init__(self, pending: set) -> None:
        self.pending = pending
        self.got: dict[str, str] = {}
        self.begun = ""  # the test that is running, or died
        self.void = ""  # why none of the process's results count

    def follow(self, told: int, checked: int) -> None:
        """Read what the process tells, and compare the source's files before it goes on."""
        first = True
        with os.fdopen(told, errors="replace") as stream, os.fdopen(checked, "wb", 0) as go_on:
            for line in stream:
                try:
                    status, nodeid = json.loads(line)
                except (ValueError, TypeError):
                    status = nodeid = None  # not ours, or ours spoiled: it may be waiting
                try:
                    files = mend() if first or status != "start" else []
                except (OSError, RecursionError) as e:
                    self.void = f"the source's files can't be put back: {e}"
                    return
                if first and files:
                    self.void = f"changed {', '.join(files[:5])} before the first test"
                    return
                first = False
                if files:  # whatever it says, the test that is running did it
                    status, nodeid = "error", self.begun or nodeid
                if isinstance(nodeid, str) and nodeid in self.pending - set(self.got):
                    if status == "start":
                        self.begun = nodeid
                    elif status in STATUSES:
                        self.got[nodeid] = status
                        self.begun = ""
                        if files:
                            print(f"{nodeid}: error, changed {', '.join(files[:5])}", flush=True)
                with contextlib.suppress(OSError):  # it is gone: the stream ends too
                    go_on.write(b".")


def run_file(name: str, pending: set) -> tuple[dict, str, int, bool]:
    """Run a file's pending tests in one pytest process: their outcomes, the test it died in if it
    did, its exit code, and whether everything it started is gone."""
    # A directory no earlier process has seen, for all that this one is given.
    own = Path(tempfile.mkdtemp(prefix="grade-run-", dir=work))
    (own / "tmp").mkdir()
    selection = own / "selection.json"
    selection.write_text(json.dumps(sorted(pending)))
    # Not under the name pytest.toml, where pytest would ignore a [tool.pytest.ini_options] table.
    # The source's verifier renames it too.
    config = own / "bench-pytest.toml"
    shutil.copyfile(cfg["pytest_config"], config)
    r, told = os.pipe()
    checked, w = os.pipe()
    given = [told, checked, str(repo), str(tests_root), cfg["restore"], pythonpath, str(selection)]
    args = [
        "-c", str(config), "--rootdir", str(repo), "--confcutdir", str(repo),
        "-o", "addopts=", "-p", "no:cacheprovider", "--continue-on-collection-errors",
        "--basetemp", str(own / "base"), "-q", "-rN",
    ]  # fmt: skip
    for plugin in [*cfg["plugins"], "nl2repo_deadline"]:
        args += ["-p", plugin]
    proc = subprocess.Popen(
        [cfg["python"], "-s", "-P", "-c", CHILD, json.dumps(given), *args, name],
        cwd=repo, env={**test_env, "TMPDIR": str(own / "tmp")}, stdin=subprocess.DEVNULL,
        pass_fds=(told, checked), start_new_session=True,
    )  # fmt: skip
    os.close(told)
    os.close(checked)
    outcomes = Outcomes(pending)
    reader = threading.Thread(target=outcomes.follow, args=(r, w), daemon=True)
    reader.start()
    while proc.poll() is None:
        try:
            proc.wait(timeout=SAVE_EVERY_S)
        except subprocess.TimeoutExpired:
            save(dict(outcomes.got))
    # With every process gone the pipe has no writer, so the reader gets to its end. One that won't
    # end may hold the pipe for good: the reader keeps what it has, and is left waiting.
    clean = end_all()
    reader.join(timeout=10 if clean else 1)
    got, died_in, void = dict(outcomes.got), outcomes.begun, outcomes.void
    if not void and not died_in:  # what a dying test changed costs only that test
        try:
            files = mend()
        except (OSError, RecursionError) as e:
            files = [str(e)]
        if files:
            void = f"changed {', '.join(files[:5])} after the last test"
    if void:
        print(f"{name}: none of its tests count: {void}", flush=True)
        return dict.fromkeys(pending, "error"), "", proc.returncode, clean
    return got, died_in, proc.returncode, clean


results: dict[str, str] = {}


def save(more: dict[str, str]) -> None:
    data = json.dumps({"tests": results | more}).encode()
    os.lseek(fd, 0, 0)
    os.ftruncate(fd, 0)
    while data:
        data = data[os.write(fd, data) :]


# plugin_dir is the image's. What the tree offers comes in front of it once pytest is loaded.
test_env = {
    **env,
    **cfg["env"],
    "PYTHONHASHSEED": "0",
    "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
    "NL2REPO_CASE_TIMEOUT_SEC": str(cfg["case_timeout_s"]),
    "PYTHONPATH": cfg["plugin_dir"],
}
files: dict[str, set] = {}
for nodeid in keep:
    files.setdefault(nodeid.split("::")[0], set()).add(nodeid)

save({})
install()
clean = end_all()  # what the build left running
runs, restarts, notes, why = 0, 0, [], ""
for name in sorted(files):
    pending = files[name]
    while pending:
        if not clean:
            why = "processes left behind won't end"
        elif restarts > MAX_RESTARTS:
            why = f"stopped after {MAX_RESTARTS} restarts"
        else:
            try:
                place()
                got, died_in, code, clean = run_file(name, pending)
            except (OSError, RecursionError) as e:
                why = f"the hidden tests can't be put back: {e}"
        if why:
            break
        runs += 1
        results.update(got)
        if died_in:
            results[died_in] = "error"
            restarts += 1
        pending = pending - set(results)
        save({})
        if code not in (0, 1, 5):  # finished, with or without failures; 5: nothing collected
            during = f"during {died_in}: counted as an error" if died_in else "outside a test"
            notes.append(f"{name}: pytest exited {code} {during}, {len(pending)} test(s) left")
        if not died_in:
            break  # the tests still pending weren't collected, or never will be
    if why:
        notes.append(f"{name}: not run to its end, nor any later file: {why}")
        break
# Last: the grade record keeps only the tail of this output, which failures fill.
print("\n".join([*notes, f"{len(files)} files, {runs} pytest processes, {len(results)}/{len(keep)} "
                 f"tests reported"]), flush=True)  # fmt: skip
os.close(fd)
sys.exit(1 if why or any("outside a test" in note for note in notes) else 0)
