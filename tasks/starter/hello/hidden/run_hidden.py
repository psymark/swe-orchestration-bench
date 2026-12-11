"""Run the hidden tests and the repo's own tests; write per-test results to $BENCH_RESULTS.

Runs inside the grading container (cwd = the patched repo). Standard library only.
Test ids: hidden.<module>.<Class>.<test> and tests.<module>.<Class>.<test>.
"""

import json
import os
import sys
import unittest

repo = os.getcwd()
hidden = os.environ["BENCH_HIDDEN"]
sys.path.insert(0, repo)
results = {}


class Recorder(unittest.TextTestResult):
    prefix = ""

    def _put(self, test, status):
        results[self.prefix + test.id()] = status

    def addSuccess(self, test):
        super().addSuccess(test)
        self._put(test, "pass")

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self._put(test, "fail")

    def addError(self, test, err):
        super().addError(test, err)
        self._put(test, "error")

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self._put(test, "skip")

    def addExpectedFailure(self, test, err):
        super().addExpectedFailure(test, err)
        self._put(test, "fail")

    def addUnexpectedSuccess(self, test):
        super().addUnexpectedSuccess(test)
        self._put(test, "fail")


def run(prefix, suite):
    Recorder.prefix = prefix
    unittest.TextTestRunner(resultclass=Recorder, verbosity=2, stream=sys.stdout).run(suite)


loader = unittest.TestLoader()
run("hidden.", loader.discover(hidden, top_level_dir=hidden))
run("", loader.discover(os.path.join(repo, "tests"), top_level_dir=repo))
with open(os.environ["BENCH_RESULTS"], "w") as f:
    json.dump({"tests": results}, f)
