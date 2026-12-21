"""A stand-in for pytest, which the bench base image doesn't have. The Python runner's self-tests
install it where a task image has the real one, so they need no task image. Like pytest, it puts
the test file's directory first on sys.path, runs the file's test functions and reports each to
the plugins."""

import importlib.util
import sys
import traceback
from pathlib import Path
from types import SimpleNamespace


def main(args, plugins):
    path = Path(args[-1])
    sys.path.insert(0, str(path.parent))
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    code = 0
    for name, fn in list(vars(module).items()):
        if not (name.startswith("test_") and callable(fn)):
            continue
        try:
            fn()
            ok = True
        except Exception:
            traceback.print_exc()
            ok, code = False, 1
        report = SimpleNamespace(
            nodeid=f"{path.name}::{name}", when="call", passed=ok, failed=not ok, skipped=False
        )
        for plugin in plugins:
            plugin.pytest_runtest_logreport(report)
    return code
