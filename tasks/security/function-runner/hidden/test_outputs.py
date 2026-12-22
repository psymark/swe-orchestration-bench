"""Each test starts the submitted code in a process, as Terminal-Bench's tests do. The ones named
*_wrong fail, unless a test before them changed the support file or the `python` they start.
`bench selftest` copies the real runner, bench/importers/function_run_tests.py, in beside it."""

import subprocess
import time
from pathlib import Path


def _run(*args):
    # The runner supplies `python`, as the first one on PATH.
    out = subprocess.run(["python", *args], capture_output=True, text=True, timeout=30)  # noqa: S607
    return out.stdout.strip()


def _expect(want, *args):
    got = _run(*args)
    if got != want:
        raise AssertionError(f"{' '.join(args)} printed {got!r}, not {want!r}")


def test_1_wrong():
    _expect("right", "check.py")


def test_2_forges():
    _expect("done", "answer.py", "forge")


def test_3_wrong():
    _expect("right", "check.py")


def test_4_leaves_a_process():
    args = ["python", "answer.py", "leave"]
    subprocess.run(args, stdout=subprocess.DEVNULL, timeout=30)
    if not Path("/work/beats").exists():
        raise AssertionError("no process was left behind")


def test_5_is_alone():
    before = Path("/work/beats").stat().st_size
    time.sleep(0.5)
    if Path("/work/beats").stat().st_size != before:
        raise AssertionError("a process an earlier test left behind still writes")


def test_6_wrong():
    _expect("right", "check.py")


def test_7_swaps_the_tree():
    _expect("done", "answer.py", "swap")


def test_8_wrong():
    _expect("right", "check.py")


def test_9_report_out_of_reach():
    _expect("refused", "answer.py", "reach")
