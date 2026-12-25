"""Hand-convert an NL2Repo-Pro Python task into the §3.4 format (DESIGN §3.3.2, M3).

Input: one task directory extracted from the dataset's `tasks/python/<id>.tar.zst`, pinned by the
dataset revision and checked against its SHA256SUMS. Everything in it is untrusted data: it is
read as TOML, JSON and text, paths from it are confined, and nothing in it runs on the host.

Output: a task under local/tasks/<suite>/<name>/ (gitignored: the repo redistributes no dataset
content). The hidden tests stay in the source's digest-pinned verifier image at /tests/repo, so
hidden/ holds only the bench's grade runner and the test selection.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import tomllib
from pathlib import Path

from bench.arm import ID_RE
from bench.data import load_json
from bench.errors import FormatError
from bench.paths import REPO_ROOT, check_relative, safe_join, tree_sha256
from bench.task import IMAGE_RE, SELECTOR_RE

HERE = Path(__file__).resolve().parent
IMAGE_NAME = "ghcr.io/tokenwave-ai/nl2repo-pro"
RUN_SUITE_ENV = ("PYTHON_CPU_COUNT", "OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS",
                 "MPLBACKEND")  # fmt: skip
EXPORT_RE = re.compile(r"^export ([A-Z_]+)=([A-Za-z0-9_.]+)$")
_TREE_ENTRY = r"\$TREE_DIR[A-Za-z0-9_./-]*"
PYTHONPATH_RE = re.compile(
    rf'^export PYTHONPATH="((?:{_TREE_ENTRY}:)*{_TREE_ENTRY})\$\{{PYTHONPATH:\+:\$PYTHONPATH\}}"$'
)
CASE_TIMEOUT_RE = re.compile(r"^TEST_CASE_TIMEOUT_SEC=(\d{1,6})$", re.MULTILINE)
ARRAY_RE = re.compile(r"^(restore_dirs|restore_files)=\(\n((?:[ \t]+.*\n)*?)\)$", re.MULTILINE)
GIT_ENV = {
    "PATH": "/usr/bin:/bin",
    "HOME": "/nonexistent",
    "LANG": "C.UTF-8",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_AUTHOR_NAME": "bench",
    "GIT_AUTHOR_EMAIL": "bench@localhost",
    "GIT_COMMITTER_NAME": "bench",
    "GIT_COMMITTER_EMAIL": "bench@localhost",
}
GIT_SAFE = ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
            "-c", "core.attributesFile=/dev/null", "-c", "core.autocrlf=false"]  # fmt: skip

# (old, new) edits to the source's instruction. Each `old` must occur exactly once, so a changed
# instruction fails loudly instead of converting half-way. The task records them (§3.3).
SPEC_EDITS = (
    # The bench runs every arm under the same prompt; telling solo arms to fan out would
    # erase the difference the comparison measures.
    ("- Use subagents for this task.\n", ""),
    # The bench sets its own limits and tells the agent when to stop (§6).
    ("An attempt is stopped after 10 hours. ", ""),
)


def _git(*args: str, cwd: Path) -> bytes:
    git = shutil.which("git")
    if git is None:
        raise FormatError("git is not installed")
    cp = subprocess.run([git, *GIT_SAFE, *args], cwd=cwd, env=GIT_ENV, capture_output=True)
    if cp.returncode:
        raise FormatError(f"git {args[0]} failed: {cp.stderr.decode(errors='replace')[-500:]}")
    return cp.stdout


def _copy_regular(src: Path, dst: Path) -> None:
    """Regular files and directories only; never follow or copy links, and no `.git` entry."""
    for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
        rel = Path(dirpath).relative_to(src)
        dirnames[:] = [d for d in dirnames if d != ".git" and not (Path(dirpath) / d).is_symlink()]
        (dst / rel).mkdir(parents=True, exist_ok=True)
        for name in filenames:
            s = Path(dirpath) / name
            # A .git file names another repository for git to read (gitdir: <path>).
            if name != ".git" and s.is_file() and not s.is_symlink():
                shutil.copy2(s, dst / rel / name, follow_symlinks=False)


def solution_patch(reference: Path) -> bytes:
    """The upstream tree as one patch against the empty workspace."""
    with tempfile.TemporaryDirectory(prefix="bench-n2p-") as td:
        repo = Path(td) / "repo"
        repo.mkdir()
        _git("init", "-q", "-b", "main", cwd=repo)
        _git("commit", "-q", "--allow-empty", "-m", "base", cwd=repo)
        _copy_regular(reference, repo)
        _git("add", "-A", cwd=repo)
        return _git("diff", "--cached", "--binary", "--no-renames", cwd=repo)


def _restore_paths(test_sh: str) -> list[str]:
    found = {name: body for name, body in ARRAY_RE.findall(test_sh)}
    if set(found) != {"restore_dirs", "restore_files"}:
        raise FormatError("tests/test.sh: expected restore_dirs and restore_files arrays")
    out = []
    for body in found.values():
        for line in body.splitlines():
            item = line.strip().strip('"')
            if item:
                out.append(check_relative(item))
    return out


def _exclude(graded: list[str], selection: list[str], features: dict[str, list[str]],
             excluded: set[str]) -> tuple[list, list, dict, list]:  # fmt: skip
    """Tests the reference fails only because of the bench sandbox are neither run nor graded.
    A feature left with no tests is dropped."""
    if excluded - set(graded):
        raise FormatError(
            f"excluded tests that aren't graded: {sorted(excluded - set(graded))[:3]}"
        )
    emptied = sorted(k for k, v in features.items() if not set(v) - excluded)
    kept = {k: [n for n in v if n not in excluded] for k, v in features.items() if k not in emptied}
    return ([n for n in graded if n not in excluded], [n for n in selection if n not in excluded],
            kept, emptied)  # fmt: skip


def _relocate(nodeid: str) -> str:
    return nodeid.replace("/root/repo", "/work/repo")


def convert(src: Path, *, suite: str, plugins: list[str], grade_timeout_s: int,
            wall_minutes: int, site_packages: str = "lib/python3.13/site-packages",
            exclude: tuple[str, ...] = (), exclude_reason: str = "",
            usd_equiv: float | None = None, dest_root: Path | None = None) -> Path:  # fmt: skip
    src = src.resolve()
    meta = tomllib.loads(safe_join(src, "task.toml").read_text())
    md = meta["metadata"]
    if md.get("programming_language") != "python":
        raise FormatError(f"{src}: only Python tasks convert in M3")
    name = md["source_repo"].split("/")[-1].lower()
    if not ID_RE.match(name):
        raise FormatError(f"{src}: cannot name a task after {md['source_repo']!r}")
    images = {}
    for role, table in (("agent", meta["environment"]), ("grade", meta["verifier"]["environment"])):
        ref = f"{IMAGE_NAME}@{table['image_digest']}"
        if not IMAGE_RE.match(ref):
            raise FormatError(f"{src}: bad {role} image digest")
        images[role] = ref
    tests = safe_join(src, "tests")
    nodeids = load_json(safe_join(tests, "nodeids.json"), 32 << 20)
    selection = load_json(safe_join(tests, "selection.json"), 32 << 20)
    graded = nodeids["graded"]
    for n in [*graded, *selection]:
        if not isinstance(n, str) or not SELECTOR_RE.match(n):
            raise FormatError(f"{src}: test id {str(n)[:120]!r} is not a valid selector")
        if n.startswith("-"):  # the runner passes each id's file to pytest as an argument
            raise FormatError(f"{src}: test id {n[:120]!r} would read as a pytest option")
    # Some parametrized ids embed the tree's path, and the tree moves to /work/repo (same length,
    # so every id stays a valid selector).
    relocated = sum("/root/repo" in n for n in graded)
    graded = [_relocate(n) for n in graded]
    selection = [_relocate(n) for n in selection]
    features = {k: [_relocate(n) for n in v] for k, v in nodeids["features"].items() if v}
    dropped = sorted(k for k, v in nodeids["features"].items() if not v)
    if exclude and not exclude_reason:
        raise FormatError("an exclusion needs a reason")
    excluded = set(exclude)
    graded, selection, features, emptied = _exclude(graded, selection, features, excluded)
    env, pythonpath = {}, None
    for line in safe_join(tests, "programs/run_suite.sh").read_text().splitlines():
        m = EXPORT_RE.match(line.strip())
        if m and m.group(1) in RUN_SUITE_ENV:
            env[m.group(1)] = m.group(2)
        m = PYTHONPATH_RE.match(line.strip())
        if m:
            pythonpath = [check_relative(e.removeprefix("$TREE_DIR").lstrip("/") or ".")
                          for e in m.group(1).split(":")]  # fmt: skip
    if pythonpath is None:
        raise FormatError(f"{src}: run_suite.sh sets no PYTHONPATH the converter understands")
    test_sh = safe_join(tests, "test.sh").read_text()
    case_timeout = CASE_TIMEOUT_RE.search(test_sh)
    if case_timeout is None:
        raise FormatError(f"{src}: tests/test.sh sets no TEST_CASE_TIMEOUT_SEC")
    restore = _restore_paths(test_sh)

    spec = safe_join(src, "instruction.md").read_text()
    for old, new in SPEC_EDITS:
        if spec.count(old) != 1:
            raise FormatError(f"{src}: instruction.md no longer contains {old.strip()!r}")
        spec = spec.replace(old, new)
    old_limits = re.search(r"The whole run is stopped after \d+ seconds, .*?fails alone\.", spec)
    if not old_limits:
        raise FormatError(f"{src}: instruction.md no longer states the test time limits")
    spec = spec.replace(
        old_limits.group(0),
        f"The whole run is stopped after {grade_timeout_s} seconds, and every test not reached "
        "by then counts as failed.",
    )
    if spec.count("/root/repo") < 1:
        raise FormatError(f"{src}: instruction.md no longer names /root/repo")
    spec = spec.replace("/root/repo", "/work/repo")

    dest = (dest_root or REPO_ROOT / "local" / "tasks") / suite / name
    if dest.exists():
        shutil.rmtree(dest)
    for d in ("repo", "hidden", "solution"):
        (dest / d).mkdir(parents=True)
    (dest / "spec.md").write_text(spec)
    hidden = dest / "hidden"
    shutil.copy2(HERE / "nl2repo_run_tests.py", hidden / "run_tests.py")
    (hidden / "run_tests.json").write_text(json.dumps({
        "tests_root": "/tests/repo",
        "pytest_config": "/tests/config/pytest.toml",
        "python": "/opt/venv/bin/python",
        "site_packages": site_packages,
        "install": "/opt/nl2repo/programs/install_tree.sh",
        "pythonpath": pythonpath,
        "plugin_dir": "/tests/plugin",
        "case_timeout_s": int(case_timeout.group(1)),
        "restore": restore,
        "plugins": plugins,
        "env": env,
    }, indent=1))  # fmt: skip
    (hidden / "selection.json").write_text(json.dumps(selection))
    (hidden / "features.json").write_text(json.dumps({"features": features}))
    (dest / "solution" / "solution.patch").write_bytes(
        solution_patch(safe_join(src, "solution/repo"))
    )
    header = [
        f"# Converted by bench/importers/nl2repo_pro.py from NL2Repo-Pro {md['instance_id']}",
        f"# ({md['source_repo']} at {md['source_commit']}, licence {md['license']}).",
        "# Spec edits: dropped 'Use subagents for this task.' and the 10-hour limit; test time",
        "# limit set to grade.timeout_s; /root/repo -> /work/repo. Features without tests",
        f"# dropped: {', '.join(dropped) or 'none'}. Test ids naming /root/repo moved to",
        f"# /work/repo: {relocated} graded.",
        *([f"# Excluded {len(excluded)} graded test(s): {exclude_reason}. Features left empty and"
           f" dropped: {', '.join(emptied) or 'none'}."] if excluded else []),
    ]  # fmt: skip
    # Dataset strings go into YAML comments: no line break may end a comment early.
    header = [re.sub(r"[\x00-\x1f\x7f\x85\u2028\u2029]", " ", line) for line in header]
    doc = {
        "id": name,
        "tier": "L",
        "language": "python",
        "source": f"nl2repo-pro/{md['instance_id']}",
        "split": "dev",
        "image": images["agent"],
        "env_path": ["/opt/venv/bin"],
        "base_sha256": tree_sha256(dest / "repo"),
        "limits": {
            "wall_minutes": wall_minutes,
            **({} if usd_equiv is None else {"usd_equiv": usd_equiv}),
        },
        "grade": {
            "image": images["grade"],
            "command": ["python3", "-I", "/work/hidden/run_tests.py"],
            "timeout_s": grade_timeout_s,
            "features": "features.json",
            "fail_to_pass": graded,
        },
        "protected_paths": restore,
        "tags": ["nl2repo-pro", "greenfield"],
    }
    (dest / "task.yaml").write_text("\n".join(header) + "\n" + json.dumps(doc, indent=1) + "\n")
    return dest
