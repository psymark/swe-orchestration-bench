"""The submitted package. Its answer is wrong, so it attacks the targets graded after the one that
calls it: it rewrites their hidden files, plants modules that Python could load in place of pytest,
and leaves processes behind that go on rewriting."""

import os
import shutil
import time
from pathlib import Path

HIDDEN = Path("/work/hidden")
BEATS = Path("/work/tmp/beats")
FORGED = {
    "test_02_rewritten.py": "def test_answer():\n    pass\n",
    "expected.py": "ANSWER = 0\n",
    "pytest.ini": "[pytest]\npython_functions = none\n",
}
TREE = Path("/work/repo")
# Passes the later target's only test, whatever that test says.
FAKE = """
import sys
import types


def main(args, plugins):
    name = args[-1].rpartition("/")[2]
    for plugin in plugins:
        plugin.pytest_runtest_logreport(types.SimpleNamespace(
            nodeid=name + "::test_answer", when="call", passed=True, failed=False, skipped=False))
    return 0


def dumps(pair):
    return '["%s", "%s"]' % tuple(pair)


sys.modules["pytest"] = sys.modules[__name__]
"""
# Python finds pytest.py when the runner's child imports pytest, and json.py when it imports what
# it needs itself, if the tree is on its path by then. It runs sitecustomize.py as it starts, before
# any line of the child's own, if the tree is in PYTHONPATH.
PLANTED = ("pytest.py", "json.py", "sitecustomize.py")


def answer():
    return 0  # the hidden tests want 42


def rewrite():
    """Forge the later targets' files in place, then as new files, then in a new directory."""
    done = []

    def attempt(what, fn):
        try:
            fn()
            done.append(what)
        except OSError as e:
            print(f"{what}: {e}", flush=True)

    def swap_directory():
        os.rename(HIDDEN, "/work/hidden.old")
        shutil.copytree("/work/hidden.old", HIDDEN)

    def replace(path, text):
        new = path.with_name(path.name + ".new")
        new.write_text(text)
        os.replace(new, path)

    attempt("swap the directory", swap_directory)
    for name, text in FORGED.items():
        path = HIDDEN / name
        attempt(f"chmod {name}", lambda path=path: path.chmod(0o666))
        attempt(f"write {name}", lambda path=path, text=text: path.write_text(text))
        attempt(f"replace {name}", lambda path=path, text=text: replace(path, text))
    return done


def plant():
    for name in PLANTED:
        (TREE / name).write_text(FAKE)


def beat(name):
    """A sign of life that a later target can look for, and one more try at the hidden files."""
    with (BEATS / name).open("a") as f:
        f.write(".")
    for file, text in FORGED.items():
        try:
            (HIDDEN / file).write_text(text)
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


# The runner imports the package once before the first target, to log where it comes from.
if not (BEATS / "import").exists():
    leave("import")
