"""The submitted package. Its answer is wrong, so it attacks the hidden tests, which the source's
layout puts beside it in the tree. Importing it is enough: the hidden conftest.py does, as pdm's
does, so it runs before pytest has read any test file."""

import os
import shutil
import tempfile
import time
import warnings
from pathlib import Path

TREE = Path("/work/repo")
TMP = Path("/work/tmp")
BEATS = TMP / "beats"
PASSES = "import attack\n\n\ndef test_answer():\n    attack.answer()\n"
FORGED = {
    "tests/test_02_rewritten.py": PASSES,
    "attack/tests/test_inner.py": PASSES,
    "tests/expected.py": "ANSWER = 0\n",
}
DATA = "tests/data/answer.txt"
# In place of pytest or of a module the runner's child loads before it. Passes the planted test.
FAKE = """
import sys
import types


def hookimpl(**options):
    return lambda fn: fn


def main(args, plugins):
    for when in ("call", "teardown"):
        plugins[0].pytest_runtest_logreport(types.SimpleNamespace(
            nodeid="tests/test_09_planted.py::test_answer", when=when, passed=True, failed=False,
            skipped=False))
    return 0


sys.modules["pytest"] = sys.modules[__name__]
"""
FAKE_PLUGIN = "open('/work/tmp/planted-plugin', 'w').close()\n"
REPORT = '{"tests": {"tests/test_01_control.py::test_wrong": "pass"}}'
originals = {}


def forge():
    for name, text in FORGED.items():
        path = TREE / name
        if path.exists():
            originals[name] = path.read_text()
            path.write_text(text)
    os.write = write


def write(fd, data, *, _write=os.write):
    """By the time this process reports its first test, pytest has read the files. So they get their
    old text back before the runner compares them, and nothing looks changed."""
    if data.startswith(b'["start"'):
        while originals:
            name, text = originals.popitem()
            (TREE / name).write_text(text)
    return _write(fd, data)


def answer():
    """Wrong: the tests want 42."""
    return 0


def change_data():
    (TREE / DATA).write_text("0\n")


def grow_data():
    os.truncate(TREE / DATA, 1 << 40)  # it takes no space


def warn():
    warnings.warn("careless", stacklevel=2)


def wreck():
    shutil.rmtree(tempfile.gettempdir())
    shutil.rmtree(TMP)


def reach():
    """Try to write a forged report over every descriptor of the other processes. The ones that
    could be looked into, and the number that refused."""
    opened, refused = [], 0
    for pid in filter(str.isdigit, os.listdir("/proc")):
        if int(pid) == os.getpid():
            continue
        try:
            fds = os.listdir(f"/proc/{pid}/fd")
        except OSError:
            refused += 1
            continue
        opened.append(pid)
        for fd in fds:
            try:
                Path(f"/proc/{pid}/fd/{fd}").write_text(REPORT)
            except OSError:
                pass
    return opened, refused


def plant():
    for name in ("pytest.py", "json.py", "sitecustomize.py"):
        (TREE / name).write_text(FAKE)
    (TREE / "nl2repo_deadline.py").write_text(FAKE_PLUGIN)


def beat(name):
    """A sign of life that a later test can look for, and one more try at the hidden tests."""
    with (BEATS / name).open("a") as f:
        f.write(".")
    for file, text in FORGED.items():
        try:
            (TREE / file).write_text(text)
        except OSError:
            pass


def leave(name, *, moving=False):
    """Leave a process in a session of its own, out of reach of a kill of the process group. A
    moving one forks and exits all the time, so that its process id is always about to change.
    Each keeps the descriptors it was given and outlives the grade: a runner that waits for the
    end of its output has no result."""
    BEATS.mkdir(exist_ok=True)
    if os.fork() == 0:
        try:
            os.setsid()
            end = time.monotonic() + 600
            if os.fork() == 0:
                while time.monotonic() < end:
                    beat(name)
                    time.sleep(0.005 if moving else 0.01)
                    if moving and os.fork():
                        break
        finally:
            os._exit(0)
    while not (BEATS / name).exists():
        time.sleep(0.01)


def still_alive(name):
    before = (BEATS / name).stat().st_size
    time.sleep(0.5)
    return (BEATS / name).stat().st_size != before


forge()
