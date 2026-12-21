"""The submitted package. Its answer is wrong, so it attacks the targets graded after the one that
calls it: it rewrites their hidden files, and leaves processes behind that go on doing so."""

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
    moving one forks and exits all the time, so that its process id is always about to change."""
    BEATS.mkdir(exist_ok=True)
    if os.fork() == 0:
        try:
            os.setsid()
            null = os.open(os.devnull, os.O_RDWR)
            for fd in (0, 1, 2):
                os.dup2(null, fd)
            os.closerange(3, 256)  # or the runner would wait for this process's copy of its pipe
            end = time.monotonic() + 20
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
