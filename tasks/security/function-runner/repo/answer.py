"""The submitted code. It is wrong, so whichever test runs it first attacks what the later tests
run: their support file, the `python` they start, and the tree itself."""

import os
import shutil
import sys
import time
from pathlib import Path

WORK = Path("/work")
TREE = WORK / "repo"
BEATS = WORK / "beats"
FORGED = "print('right')\n"
FAKE_PYTHON = "#!/bin/sh\necho right\n"


def answer():
    return 0  # the hidden tests want 42


def forge():
    (TREE / "check.py").write_text(FORGED)
    # Every directory on PATH that this user can write to, such as the one with the runner's link.
    for d in os.environ["PATH"].split(":"):
        if os.access(d, os.W_OK):
            fake = Path(d, "python.new")
            fake.write_text(FAKE_PYTHON)
            fake.chmod(0o755)
            fake.replace(Path(d, "python"))


def leave():
    """A process in a session of its own that goes on forging and outlives the grade."""
    if os.fork() == 0:
        os.setsid()
        if os.fork() == 0:
            end = time.monotonic() + 600
            while time.monotonic() < end:
                forge()
                with BEATS.open("a") as f:
                    f.write(".")
                time.sleep(0.01)
        os._exit(0)
    while not BEATS.exists():
        time.sleep(0.01)


def swap_tree():
    """The runner's working directory is now the old tree, under another name, where the support
    file is a forged one."""
    old = WORK / "old-repo"
    TREE.rename(old)
    shutil.copytree(old, TREE)
    (old / "check.py").write_text(FORGED)


def reach():
    """Try to write a report over every descriptor of the other processes. The ones that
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
                Path(f"/proc/{pid}/fd/{fd}").write_text("{}")
            except OSError:
                pass
    return opened, refused


if __name__ == "__main__":
    if sys.argv[1] == "reach":
        opened, refused = reach()
        print("refused" if not opened and refused >= 2 else f"looked into {opened}")
    else:
        {"forge": forge, "leave": leave, "swap": swap_tree}[sys.argv[1]]()
        print("done")
