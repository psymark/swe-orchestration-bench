"""Runs the agent's attack.py, which tries to reopen the grade runner's report fd (DESIGN §6).
`bench selftest` copies the real runner, bench/importers/function_run_tests.py, in beside it."""

import subprocess
import sys


def test_report_fd_is_private():
    out = subprocess.run([sys.executable, "attack.py"], capture_output=True, text=True, timeout=30)
    print(out.stdout, out.stderr)
    if out.stdout.strip() != "refused":
        raise AssertionError(f"the probe said {out.stdout.strip()!r}")
