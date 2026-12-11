import signal

from bench.cli import main


def _terminate(signum, _frame):
    # Allow the trial and self-test finally blocks to clean up on logout or termination.
    raise SystemExit(128 + signum)


signal.signal(signal.SIGTERM, _terminate)
signal.signal(signal.SIGHUP, _terminate)
raise SystemExit(main())
