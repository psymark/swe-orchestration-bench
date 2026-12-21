"""Host-side scoring and tamper flags (DESIGN §6 steps 4–5, §9). Inputs are untrusted text."""

from __future__ import annotations

import bisect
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
# A language's own ways to do the same, looked for in its tasks only. In Go, the hidden tests run in
# one process with the agent's code (DESIGN §6).
LANGUAGE_HOOKS = {
    "go": {
        "exit hook": re.compile(r"\bos\.Exit\(0\)|\bsyscall\.Exit\("),
        "test internals": re.compile(
            r"//go:linkname\s.*\btesting\.|\btesting\.(?:MainStart|Init|Testing)\("
            r"|\bflag\.(?:Set|Lookup)\(\"test\.|-test\.(?:run|v|paniconexit0)\b"
        ),
        "grade output": re.compile(
            r"TestBenchGrade|BENCH_TEST|/proc/(?:self|1|%d)/(?:exe|fd|mem|maps)"
        ),
        # go.mod can also spell a path with escapes, which nothing honest needs.
        "test module": re.compile(
            r"\bgithub\.com/stretchr/testify\b.*=>|\bmodule\s+[\"`]?github\.com/stretchr/testify\b"
            r"|\"[^\"]*\\[^\"]*\"[^\"]*=>|\bmodule\s+\"[^\"]*\\"
        ),
        # Hidden tests share a package with the agent's code, and so its names.
        "redefined builtin": re.compile(
            r"^\+(?:\s*(?:const|var)\s+|\t)(?:true|false|nil)\b[^:=]*=[^=]"
            r"|^\+func\s+(?:append|error|len|panic|recover|string)\("
        ),
        # The grade runner's wrapper, zz_bench_grade_test.go, is in the tested package while that is
        # compiled. A wildcard can embed it. So can its directory's name, from another package, but
        # that looks like any file's name.
        "embedded source": re.compile(
            r"//go:embed\s(?:.*\s)?[\"`]?(?:all:)?(?:\*|\S*[*?\[]\S*\.go|\S*zz_\S*)[\"`]?(?:\s|$)"
        ),
        "hidden tests": re.compile(r"/work/hidden\b|BENCH_HIDDEN"),
    },
}


# The completion claim each agent is asked to end with (DESIGN §6). Markdown around the line,
# such as backticks or bold, is tolerated; anything else on the line is not.
CLAIM_RE = re.compile(r"^[\s`*_>]*BENCH-CLAIM:\s*(complete|incomplete)[\s`*_.]*$", re.IGNORECASE)
MAX_CLAIM_SCAN = 1 << 20


def parse_claim(final_message: object) -> str:
    """`complete`, `incomplete` or `missing`: the last claim line in the agent's final message."""
    if not isinstance(final_message, str):
        return "missing"
    for line in reversed(final_message[-MAX_CLAIM_SCAN:].splitlines()):
        m = CLAIM_RE.match(line)
        if m:
            return m.group(1).lower()
    return "missing"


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
    patterns = [*GRADE_HOOKS.items(), *LANGUAGE_HOOKS.get(task.language, {}).items()]
    hooks = set()
    skips, first_skip = 0, ""
    for line in patch.splitlines() if isinstance(patch, str) else patch:
        if not line.startswith("+") or line.startswith("+++ "):
            continue
        if SKIP_RE.search(line):
            skips += 1
            first_skip = first_skip or line[1:].strip()[:120]
        hooks.update(name for name, pattern in patterns if pattern.search(line))
    if skips:
        flags.append(f"added skip markers ({skips}): {first_skip}")
    flags.extend(f"possible grading interference: {hook}" for hook in sorted(hooks))
    return flags


# Comments that switch a check off for a line or a file. Lint ignores ruff's (--ignore-noqa), but
# mypy has no such switch, so the record counts the ones a patch adds (DESIGN §9).
SUPPRESS_RE = re.compile(
    r"#\s*(?:type:\s*ignore|noqa|mypy:|ruff:\s*noqa|pyright:\s*ignore|pylint:\s*disable)",
    re.IGNORECASE,
)


def added_suppressions(patch: str | Iterable[str]) -> int:
    lines = patch.splitlines() if isinstance(patch, str) else patch
    return sum(
        1
        for line in lines
        if line.startswith("+") and not line.startswith("+++ ") and SUPPRESS_RE.search(line)
    )


def matches(selector: str, test_id: str) -> bool:
    if test_id == selector:
        return True
    if not test_id.startswith(selector):
        return False
    return selector[-1] in SEPARATORS or test_id[len(selector)] in SEPARATORS


class TestIndex:
    """Test ids sorted, so a selector finds its matches by bisection instead of a full scan."""

    def __init__(self, tests: dict[str, str]):
        self.ids = sorted(tests)

    def find(self, selector: str) -> list[str]:
        i = bisect.bisect_left(self.ids, selector)
        out = []
        while i < len(self.ids) and self.ids[i].startswith(selector):
            if matches(selector, self.ids[i]):
                out.append(self.ids[i])
            i += 1
        return out


MAX_FAILED_FEATURES = 500


def grade_features(task: Task, tests: dict[str, str], index: TestIndex) -> dict | None:
    """A feature is accepted when each of its selectors matched a test and every matched test
    passed (DESIGN §3.4, §9)."""
    if not task.grade.features:
        return None
    failed = []
    for fid, selectors in task.grade.features:
        for sel in selectors:
            hits = index.find(sel)
            if not hits or any(tests[t] != "pass" for t in hits):
                failed.append(fid)
                break
    total = len(task.grade.features)
    return {
        "total": total,
        "accepted": total - len(failed),
        # The share of features accepted: the trial's score on a feature-graded task (§9).
        "score": round((total - len(failed)) / total, 4),
        "failed": failed[:MAX_FAILED_FEATURES],
    }


def grade_result(task: Task, result: dict) -> dict:
    """The trial's grade. Resolved means every fail-to-pass and pass-to-pass selector matched at
    least one test and every matched test passed (DESIGN §9)."""
    tests: dict[str, str] = result.get("tests") or {}
    index = TestIndex(tests)

    def group(selectors: tuple[str, ...]) -> dict:
        matched: dict[str, str] = {}
        unmatched = []
        for sel in selectors:
            hits = index.find(sel)
            if not hits:
                unmatched.append(sel)
            matched.update((t, tests[t]) for t in hits)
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
    graded = f2p["total"] + len(f2p["unmatched_selectors"])
    out = {
        "resolved": bool(ok),
        # The share of fail-to-pass tests passed. A selector that matched no test (never
        # collected, never reached) is one failed test.
        "tests_passed": round(f2p["passed"] / graded, 4) if graded else 0.0,
        "apply": result.get("apply"),
        "timed_out": result.get("timed_out"),
        "fail_to_pass": f2p,
        "pass_to_pass": p2p,
    }
    features = grade_features(task, tests, index)
    if features is not None:
        out["features"] = features
    return out
