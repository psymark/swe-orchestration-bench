"""A stand-in for pytest, which the bench base image doesn't have. The self-tests of the Python
grade runners install it where a task image has the real one, so they need no task image. It does
what those runners rely on, in pytest's order: it loads the plugins named with -p, then the
conftest.py files, then every test file, each with the first directory outside its package put
first on sys.path, and only then runs the test functions and reports each to the plugins."""

import builtins
import importlib
import sys
import tomllib
import traceback
import warnings
from pathlib import Path
from types import SimpleNamespace

VALUED = ("-c", "--rootdir", "--confcutdir", "--basetemp", "-o", "-p")


def hookimpl(**_options):
    return lambda fn: fn


def _call(plugins, hook, **kw):
    for plugin in plugins:
        fn = getattr(plugin, hook, None)
        if fn is not None:
            wants = fn.__code__.co_varnames[1 : fn.__code__.co_argcount]
            fn(**{k: kw[k] for k in wants})


def _load(path):
    top = path.parent
    while (top / "__init__.py").exists():
        top = top.parent
    sys.path.insert(0, str(top))
    module = importlib.import_module(".".join(path.relative_to(top).with_suffix("").parts))
    if Path(module.__file__) != path:
        raise ImportError(f"{path} was imported from {module.__file__}")
    return module


def _collect(path, root):
    try:
        for parent in reversed(path.relative_to(root).parents):
            if (root / parent / "conftest.py").exists():
                _load(root / parent / "conftest.py")
        found = vars(_load(path)).items()
    except Exception:
        traceback.print_exc()
        return []
    return [
        SimpleNamespace(nodeid=f"{path.relative_to(root)}::{name}", run=fn)
        for name, fn in found
        if name.startswith("test_") and callable(fn)
    ]


def _apply(config):
    """The filterwarnings of a config file. As in pytest, a file named pytest.toml has none in this
    table."""
    if config.suffix == ".toml" and config.name not in ("pytest.toml", ".pytest.toml"):
        table = tomllib.loads(config.read_text()).get("tool", {}).get("pytest", {})
        for entry in table.get("ini_options", {}).get("filterwarnings", []):
            action, _, category = entry.partition("::")
            warnings.simplefilter(action, getattr(builtins, category))


def main(args, plugins):
    options, files = {k: [] for k in VALUED}, []
    rest = iter(args)
    for arg in rest:
        if arg in VALUED:
            options[arg].append(next(rest))
        elif not arg.startswith("-"):
            files.append(Path(arg).absolute())
    root = Path(options["--rootdir"][0])
    for name in options["-c"]:
        _apply(Path(name))
    for name in options["-p"]:
        if not name.startswith("no:"):
            importlib.import_module(name)
    rewrite_hook = SimpleNamespace(find_spec=lambda name, path=None, target=None: None)
    _call(plugins, "pytest_load_initial_conftests",
          early_config=SimpleNamespace(
              pluginmanager=SimpleNamespace(rewrite_hook=rewrite_hook)))  # fmt: skip
    items = [item for path in files for item in _collect(path, root)]
    config = SimpleNamespace(hook=SimpleNamespace(pytest_deselected=lambda items: None))
    _call(plugins, "pytest_collection_modifyitems", session=None, config=config, items=items)
    code = 0
    for item in items:
        _call(plugins, "pytest_runtest_logstart", nodeid=item.nodeid, location=None)
        try:
            item.run()
            ok = True
        except Exception:
            traceback.print_exc()
            ok, code = False, 1
        for when in ("setup", "call", "teardown"):
            passed = ok or when != "call"
            _call(plugins, "pytest_runtest_logreport", report=SimpleNamespace(
                nodeid=item.nodeid, when=when, passed=passed, failed=not passed,
                skipped=False))  # fmt: skip
    return code
