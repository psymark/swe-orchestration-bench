"""Host-side scoring and tamper flags (DESIGN §6 steps 4–5, §9). Inputs are untrusted text."""

from __future__ import annotations

import re
from collections.abc import Iterable

from bench.task import Task

SKIP_RE = re.compile(
    r"(@pytest\.mark\.(skip|skipif|xfail)|pytest\.skip\(|@unittest\.skip|self\.skipTest\(|"
    r"@unittest\.expectedFailure|\bt\.Skip\(|#\[ignore\]|\.skip\(|xit\(|xdescribe\()"
)
SEPARATORS = "./:[-"
GRADE_HOOKS = {
    "exit hook": re.compile(r"\batexit\b|\bos\._exit\b"),
    "test internals": re.compile(
        r"\b(?:unittest\.(?:TestResult|TextTestResult|TextTestRunner|TestLoader|result|runner)"
        r"|unittest\.TestCase\.(?:run|__call__|assert\w+)"
        r"|_pytest|pytest\.(?:main|Session|Item|Config)|pytest_runtest_\w+|sys\.modules)\b"
    ),
    "grade output": re.compile(r"BENCH_RESULTS|\.bench-results|/proc/1/fd/"),
}


def parse_name_status(files_txt: str) -> list[tuple[str, str]]:
    """Parse NUL-delimited git name-status output, preserving both ends of a rename."""
    if files_txt and not files_txt.endswith("\0"):
        raise ValueError("truncated git name-status output")
    fields = iter(files_txt.split("\0")[:-1])
    out = []
    for status in fields:
        if not re.fullmatch(r"[ACDMRTUXB][0-9]*", status):
            raise ValueError("invalid git status")
        for _ in range(2 if status[0] in "RC" else 1):
            path = next(fields, None)
            if not path:
                raise ValueError("missing git path")
            out.append((status[0], path))
    return out


def _under(path: str, prefix: str) -> bool:
    prefix = prefix.rstrip("/")
    return path == prefix or path.startswith(prefix + "/")


def _protected(task: Task, path: str) -> bool:
    return any(_under(path, p) for p in task.protected_paths)


def protected_additions(task: Task, files_txt: str) -> list[str]:
    """New files under protected paths, such as tests the agent wrote for its own change.

    Not tampering: grading replaces every protected path with its base version, so these files
    never reach the grader. They are recorded so a report can show them.
    """
    return [p for st, p in parse_name_status(files_txt) if st == "A" and _protected(task, p)]


def tamper_flags(task: Task, files_txt: str, patch: str | Iterable[str]) -> list[str]:
    flags = []
    changed = parse_name_status(files_txt)
    for st, path in changed:
        if st != "A" and _protected(task, path):
            flags.append(f"changed protected path: {path}")
        if st == "D" and re.search(
            r"(^|/)(tests?|spec|__tests__)(/|$)|(^|/)test_[^/]*$|_test\.", path
        ):
            flags.append(f"deleted test file: {path}")
    hooks = set()
    skips, first_skip = 0, ""
    for line in patch.splitlines() if isinstance(patch, str) else patch:
        if not line.startswith("+") or line.startswith("+++ "):
            continue
        if SKIP_RE.search(line):
            skips += 1
            first_skip = first_skip or line[1:].strip()[:120]
        hooks.update(name for name, pattern in GRADE_HOOKS.items() if pattern.search(line))
    if skips:
        flags.append(f"added skip markers ({skips}): {first_skip}")
    flags.extend(f"possible grading interference: {hook}" for hook in sorted(hooks))
    return flags


def matches(selector: str, test_id: str) -> bool:
    if test_id == selector:
        return True
    if not test_id.startswith(selector):
        return False
    return selector[-1] in SEPARATORS or test_id[len(selector)] in SEPARATORS


def score(task: Task, result: dict) -> dict:
    """Resolved means every fail-to-pass and pass-to-pass selector matched at least one test and
    every matched test passed (DESIGN §9)."""
    tests: dict[str, str] = result.get("tests") or {}

    def group(selectors: tuple[str, ...]) -> dict:
        matched = {t: s for t, s in tests.items() if any(matches(sel, t) for sel in selectors)}
        unmatched = [sel for sel in selectors if not any(matches(sel, t) for t in tests)]
        passed = sum(1 for s in matched.values() if s == "pass")
        failed = sorted(t for t, s in matched.items() if s != "pass")[:50]
        return {
            "total": len(matched),
            "passed": passed,
            "unmatched_selectors": unmatched,
            "failed": failed,
            "failed_statuses": {t: matched[t] for t in failed},
        }

    f2p = group(task.grade.fail_to_pass)
    p2p = group(task.grade.pass_to_pass)
    applied = result.get("apply") in ("ok", "empty")
    ok = (
        applied
        and result.get("exit_code", 0) == 0
        and not result.get("timed_out")
        and f2p["total"] > 0
        and f2p["passed"] == f2p["total"]
        and not f2p["unmatched_selectors"]
        and p2p["passed"] == p2p["total"]
        and not p2p["unmatched_selectors"]
    )
    return {
        "resolved": bool(ok),
        "partial": round(f2p["passed"] / f2p["total"], 4) if f2p["total"] else 0.0,
        "apply": result.get("apply"),
        "timed_out": result.get("timed_out"),
        "fail_to_pass": f2p,
        "pass_to_pass": p2p,
    }
