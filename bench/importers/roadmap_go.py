"""The Go part of the RoadmapBench conversion (DESIGN §3.3.3, M5).

Everything the runner needs is read as text from the source's tests/test.sh and test files: where
each target's file goes, which modules are pinned first, and which test functions exist. What
doesn't match the shapes below is refused, never guessed. Nothing here runs Go.
"""

from __future__ import annotations

import re
from pathlib import Path

from bench.errors import FormatError
from bench.paths import check_relative
from bench.task import ENV_PATH_RE

TEST_RE = re.compile(r"^test_\d{2}_[a-z0-9_]{1,80}_test\.go$")
GOPATH = "/go"  # the official golang images' layout, which bench/images.py relies on too
SYSTEM_PATH = {f"{p}{d}" for p in ("", "/usr", "/usr/local") for d in ("/bin", "/sbin")}
COPY_RE = re.compile(r"^[ \t]*cp /tests/(test_\w+\.go) \./((?:[\w.-]+/)*)(?=\s|$)", re.MULTILINE)
RUN_RE = re.compile(r'^[ \t]*go test (\.[\w./-]*) -run "\^(Test\w+)"', re.MULTILINE)
GET_RE = re.compile(r"^[ \t]*go get (\S+)", re.MULTILINE)
MODULE_RE = re.compile(r"^[a-z0-9][A-Za-z0-9._~/-]{0,200}@v[0-9][A-Za-z0-9.+-]{0,60}$")
PACKAGE_RE = re.compile(r"^package ([a-z][a-z0-9_]{0,60})$", re.MULTILINE)
TEST_FUNC_RE = re.compile(r"^func (Test[A-Za-z0-9_]{1,150})\(\w+ \*testing\.T\) \{$", re.MULTILINE)
IMPORTS_RE = re.compile(r"^import \(\n(.*?)^\)$", re.MULTILINE | re.DOTALL)
IMPORT_RE = re.compile(r'^\t(?:\w+ )?"([A-Za-z0-9._~/-]{1,200})"$')
GO_MOD_RE = re.compile(r"^module ([a-z0-9][a-z0-9._~/-]{0,200})$", re.MULTILINE)


def env_path(image: str, env: list[str]) -> list[str]:
    """The image's own PATH entries, such as /usr/local/go/bin, for the task's `env_path`."""
    values = dict(e.split("=", 1) for e in env if "=" in e)
    if values.get("GOPATH") != GOPATH:
        raise FormatError(f"{image}: expected GOPATH={GOPATH}, as in the official golang images")
    dirs = [d for d in values.get("PATH", "").split(":") if d and d not in SYSTEM_PATH]
    if "/usr/local/go/bin" not in dirs or not all(ENV_PATH_RE.match(d) for d in dirs):
        raise FormatError(f"{image}: no Go toolchain on a plain PATH ({':'.join(dirs)[:200]!r})")
    return dirs


def _imports(name: str, text: str) -> list[str]:
    block = IMPORTS_RE.search(text)
    lines = [x for x in block.group(1).splitlines() if x.strip()] if block else []
    found = [IMPORT_RE.match(x) for x in lines]
    if not lines or not all(found) or len(re.findall(r"^import\b", text, re.MULTILINE)) != 1:
        raise FormatError(f"{name}: expected one plain import block")
    return [m.group(1) for m in found if m]


def runner_config(files: dict[str, str], test_sh: str, go_mod: str) -> dict:
    """run_tests.json for roadmap_run_go_tests.py, from the hidden files' text (name -> text),
    the source's test.sh and the base tree's go.mod."""
    copies = COPY_RE.findall(test_sh)
    dirs = dict(copies)
    if len(copies) != len(dirs) or set(dirs) != set(files):
        raise FormatError("tests/test.sh doesn't copy each target's test file exactly once")
    runs = RUN_RE.findall(test_sh)
    modules = GET_RE.findall(test_sh)
    if not all(MODULE_RE.match(m) for m in modules):
        raise FormatError(f"tests/test.sh gets modules without a plain version: {modules}")
    base = GO_MOD_RE.search(go_mod)
    if base is None:
        raise FormatError("the base tree's go.mod names no module")
    root = re.sub(r"/v\d+$", "", base.group(1))
    own_re = re.compile(rf"^({re.escape(root)}(?:/v\d+)?)(?:/.*)?$")

    targets, support, own = [], set(), set()
    for name, text in sorted(files.items()):
        directory = dirs[name].strip("/") or "."
        if directory != ".":
            check_relative(directory)
        package = PACKAGE_RE.search(text)
        tests = TEST_FUNC_RE.findall(text)
        if package is None or not tests or len(set(tests)) != len(tests):
            raise FormatError(f"{name}: no package clause or no distinct test functions")
        if len(tests) != len(re.findall(r"^func\s+Test", text, re.MULTILINE)):
            raise FormatError(f"{name}: a test function has an unexpected form (or is TestMain)")
        # The source selects a target's tests by a name prefix: it must select all of them.
        prefixes = [p for d, p in runs if (d.strip("./") or ".") == directory]
        if sum(all(t.startswith(p) for t in tests) for p in prefixes) != 1:
            raise FormatError(f"{name}: tests/test.sh doesn't run all of its tests in {directory}")
        for path in _imports(name, text):
            if m := own_re.match(path):
                own.add(m.group(1))
            elif "." in path.split("/")[0]:
                support.add(path)
        targets.append(
            {"file": name, "dir": directory, "package": package.group(1), "tests": tests}
        )
    if len(own) > 1:
        raise FormatError(f"the hidden tests import the module under several paths: {sorted(own)}")
    return {
        "gopath": GOPATH,
        "module": own.pop() if own else base.group(1),
        "modules": modules,
        "support": sorted(support),
        "targets": targets,
    }


def read_go_mod(repo: Path) -> str:
    path = repo / "go.mod"
    if path.is_symlink() or not path.is_file():
        raise FormatError("the base tree has no go.mod at its root")
    return path.read_text()
