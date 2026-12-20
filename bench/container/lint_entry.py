"""Static checks in a fresh container (DESIGN §6 step 4b). No network, Docker's default seccomp.

Runs on the bench base image, which carries ruff and mypy under /opt/lint, off PATH. Mounts:
/task/repo, /task/patch.diff and /task/lint.json (all ro), /work (a fresh lint volume). Builds the
base tree and the patched tree exactly as grading does, runs both tools on each, and prints one
JSON object on stdout with the findings the patch added.

Neither tool runs the code it checks, and both ignore the repository's configuration, so nothing
the agent wrote is executed or can switch checks off: ruff runs with --isolated, and mypy with an
empty --config-file, which also keeps a plugin named in the repository's config from loading.
"""

import json
import os
import re
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, "/bench")
from _common import copy_tree, patched_tree

RUFF = "/opt/lint/bin/ruff"
# ruff's default rules plus bugbear (likely bugs). Never the repository's own selection.
RUFF_RULES = "E4,E7,E9,F,B"
RUFF_ARGS = [
    "check",
    "--isolated",
    "--no-cache",
    "--no-respect-gitignore",
    "--ignore-noqa",
    "--no-fix",
    "--exit-zero",
    "--select",
    RUFF_RULES,
    "--output-format",
    "json",
    ".",
]
MYPY_RUNNER = (
    "import sys; sys.path[:0] = ['/opt/lint/site']; "
    "from mypy.__main__ import console_entry; console_entry()"
)
MYPY_ARGS = [
    "--config-file=",
    "--ignore-missing-imports",
    "--cache-dir=/dev/null",
    "--no-error-summary",
    "--output",
    "json",
]
TOOL_TIMEOUT_S = 900
MAX_NEW = 200
MAX_TEXT = 300
LINE_RE = re.compile(r"\bline \d+")


def tail(data: bytes, n: int = 2000) -> str:
    return data[-n:].decode(errors="replace")


def key(tree: Path, path: str, code: object, message: object) -> tuple[str, str, str]:
    """Findings compare by file, rule and message, never by line, so moved code isn't new."""
    if os.path.isabs(path):
        path = os.path.relpath(path, tree)
    text = LINE_RE.sub("line N", str(message))
    return (path[:MAX_TEXT], str(code or "syntax")[:50], text[:MAX_TEXT])


def run(cmd: list[str], tree: Path, env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        cwd=tree,
        env=env,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=TOOL_TIMEOUT_S,
    )


def ruff(tree: Path, env: dict) -> Counter:
    cp = run([RUFF, *RUFF_ARGS], tree, env)
    if cp.returncode != 0:
        raise RuntimeError(f"ruff exited {cp.returncode}: {tail(cp.stderr)}")
    return Counter(
        key(tree, f.get("filename", ""), f.get("code"), f.get("message"))
        for f in json.loads(cp.stdout)
    )


def mypy_targets(tree: Path, roots: tuple[str, ...] = (".",)) -> list[str]:
    """Top-level packages and modules, packages under src/, and the packages and modules at the
    top of each of the task's import roots (DESIGN §3.4). Checking `.` would trip on directories
    that aren't valid package names and on duplicate module names in test folders."""
    out: list[str] = []
    bases = [(tree, True), (tree / "src", False)]
    for r in roots:
        # An import root of `src` adds its modules to the packages looked for there anyway.
        if r != "." and not Path(r).is_absolute() and ".." not in Path(r).parts:
            bases.append((tree / r, True))
    for base, modules in bases:
        # A root that is, or passes through, a link the patch made is not one of the task's.
        if not base.is_dir() or base.resolve() != tree.resolve() / base.relative_to(tree):
            continue
        for p in sorted(base.iterdir()):
            if p.is_symlink():
                continue
            rel = str(p.relative_to(tree))
            if p.is_dir() and (p / "__init__.py").is_file() and p.name.isidentifier():
                out.append(rel)
            elif modules and p.is_file() and p.suffix == ".py" and p.stem.isidentifier():
                out.append(rel)
    return list(dict.fromkeys(out))


def mypy(tree: Path, env: dict, roots: tuple[str, ...] = (".",)) -> Counter:
    targets = mypy_targets(tree, roots)
    if not targets:
        return Counter()
    cp = run([sys.executable, "-I", "-c", MYPY_RUNNER, *MYPY_ARGS, *targets], tree, env)
    if cp.returncode not in (0, 1):
        raise RuntimeError(f"mypy exited {cp.returncode}: {tail(cp.stdout + cp.stderr)}")
    found: Counter = Counter()
    for line in cp.stdout.decode(errors="replace").splitlines():
        if not line.startswith("{"):
            continue
        f = json.loads(line)
        if f.get("severity") == "error":
            found[key(tree, f.get("file", ""), f.get("code"), f.get("message"))] += 1
    return found


def compare(base: Counter, patched: Counter) -> dict:
    new = patched - base
    by_code = Counter()
    for (_path, code, _msg), n in new.items():
        by_code[code] += n
    return {
        "status": "ok",
        "base_total": sum(base.values()),
        "patched_total": sum(patched.values()),
        "new_total": sum(new.values()),
        "new_by_code": dict(by_code.most_common()),
        "new": [
            {"path": p, "code": c, "message": m, "count": n}
            for (p, c, m), n in sorted(new.items())[:MAX_NEW]
        ],
    }


def main() -> None:
    cfg = json.loads(Path("/task/lint.json").read_text())
    t0 = time.monotonic()
    base, repo = Path("/work/base"), Path("/work/repo")
    copy_tree(Path("/task/repo"), base)
    out: dict = patched_tree(repo, cfg["protected_paths"])
    home = Path("/work/lint-home")
    home.mkdir()
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    roots = tuple(r for r in cfg.get("python_path", ["."]) if isinstance(r, str))
    for name, tool in (("ruff", ruff), ("mypy", lambda tree, env: mypy(tree, env, roots))):
        try:
            out[name] = compare(tool(base, env), tool(repo, env))
        except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as e:
            out[name] = {"status": "error", "error": str(e)[-2000:]}
    out["seconds"] = round(time.monotonic() - t0, 2)
    print(json.dumps(out, sort_keys=True))


if __name__ == "__main__":
    main()
