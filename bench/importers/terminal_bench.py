"""Hand-convert a small Terminal-Bench 2.1 Python task into the §3.4 format (DESIGN §3.3.4, M3).

For the narrow shape the small control has: an environment that is only `python:3.13-slim` with
`WORKDIR /app` (the bench base image has the same Python, so the task runs there and nothing is
pulled), tests that are plain `test_*` functions, and a `solve.sh` that only writes files with
quoted heredocs. Anything else is refused. Everything is read as text; nothing from the source
runs on the host, and the reference solution is taken from the heredocs, not by running the script.
"""

from __future__ import annotations

import json
import re
import shutil
import tempfile
import tomllib
from pathlib import Path

from bench.arm import ID_RE
from bench.errors import FormatError
from bench.importers.nl2repo_pro import solution_patch
from bench.paths import REPO_ROOT, check_relative, regular_file, safe_join, tree_sha256

HERE = Path(__file__).resolve().parent
DOCKERFILE_RE = re.compile(r"^FROM python:3\.13-slim(?:-bookworm)?\nWORKDIR /app\n?$")
HEREDOC_RE = re.compile(r"^cat > ([A-Za-z0-9_.-]{1,100}) << 'EOF'\n(.*?)^EOF\n", re.M | re.S)
TEST_FN_RE = re.compile(r"^def (test_[A-Za-z0-9_]{1,100})\(\):", re.M)
SPEC_DROP = "Feel free to install packages if you need to. "


def _reference_files(solve_sh: str) -> dict[str, str]:
    files = {check_relative(n): body for n, body in HEREDOC_RE.findall(solve_sh)}
    rest = HEREDOC_RE.sub("", solve_sh)
    if not files or any(ln.strip() and not ln.startswith("#") for ln in rest.splitlines()):
        raise FormatError("solution/solve.sh does more than write files with quoted heredocs")
    return files


def convert(src: Path, *, suite: str, grade_timeout_s: int, wall_minutes: int,
            dest_root: Path | None = None) -> Path:  # fmt: skip
    src = src.resolve()
    meta = tomllib.loads(safe_join(src, "task.toml").read_text())
    name = meta["task"]["name"].split("/")[-1]
    if not ID_RE.match(name):
        raise FormatError(f"{src}: cannot name a task {name!r}")
    docker = "".join(
        ln + "\n"
        for ln in safe_join(src, "environment/Dockerfile").read_text().splitlines()
        if ln.strip() and not ln.startswith("#")
    )
    if not DOCKERFILE_RE.match(docker):
        raise FormatError(f"{src}: the environment is more than python:3.13-slim with /app")
    tests_dir = safe_join(src, "tests")
    tests = regular_file(tests_dir, "test_outputs.py").read_text()
    names = TEST_FN_RE.findall(tests)
    if not names or "import pytest" in tests or "@pytest" in tests:
        raise FormatError(f"{src}: tests/test_outputs.py is not plain test functions")
    support = sorted(p.name for p in tests_dir.glob("*.py") if p.name != "test_outputs.py")
    sources = {f: regular_file(tests_dir, f) for f in support}  # no links out of the dataset
    reference = _reference_files(safe_join(src, "solution/solve.sh").read_text())
    spec = safe_join(src, "instruction.md").read_text()
    edits = ["/app -> /work/repo in the spec and tests"]
    if SPEC_DROP in spec:
        spec = spec.replace(SPEC_DROP, "")
        edits.append("dropped 'Feel free to install packages' (no package network)")

    dest = (dest_root or REPO_ROOT / "local" / "tasks") / suite / name
    if dest.exists():
        shutil.rmtree(dest)
    for d in ("repo", "hidden", "solution"):
        (dest / d).mkdir(parents=True)
    (dest / "spec.md").write_text(spec.replace("/app", "/work/repo"))
    (dest / "hidden" / "test_outputs.py").write_text(tests.replace("/app/", "/work/repo/"))
    for f in support:
        shutil.copyfile(sources[f], dest / "hidden" / f)
    shutil.copy2(HERE / "function_run_tests.py", dest / "hidden" / "run_tests.py")
    (dest / "hidden" / "run_tests.json").write_text(
        json.dumps({"module": "test_outputs.py", "copy_to_repo": support}, indent=1)
    )
    with tempfile.TemporaryDirectory(prefix="bench-tb-") as td:
        for rel, body in reference.items():
            (Path(td) / rel).parent.mkdir(parents=True, exist_ok=True)
            (Path(td) / rel).write_text(body)
        (dest / "solution" / "solution.patch").write_bytes(solution_patch(Path(td)))
    header = [
        f"# Converted by bench/importers/terminal_bench.py from Terminal-Bench 2.1 {name}.",
        "# Runs in the bench base image (the same Python as its python:3.13-slim).",
        f"# Edits: {'; '.join(edits)}.",
    ]
    doc = {
        "id": name,
        "tier": "S",
        "language": "python",
        "source": f"terminal-bench-2.1/{name}",
        "split": "dev",
        "image": "base",
        "base_sha256": tree_sha256(dest / "repo"),
        "limits": {"wall_minutes": wall_minutes},
        "grade": {
            "command": ["python3", "-I", "/work/hidden/run_tests.py"],
            "timeout_s": grade_timeout_s,
            "fail_to_pass": [f"test_outputs.py::{n}" for n in names],
        },
        "protected_paths": [],
        "tags": ["terminal-bench", "control"],
    }
    (dest / "task.yaml").write_text("\n".join(header) + "\n" + json.dumps(doc, indent=1) + "\n")
    return dest
