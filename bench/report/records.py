"""Trial records for the report (DESIGN §9). Records hold strings that came from agents and
datasets, so every field is read with a type check and a bound, and files are found by walking
the results directory without following links, never through a path a record names."""

from __future__ import annotations

import functools
import hashlib
import json
import math
import os
import re
import stat
from dataclasses import dataclass, field, fields
from pathlib import Path

from bench import pricing, watchdog
from bench.errors import BenchError
from bench.usage import _jsonl
from bench.usage._jsonl import epoch

RUN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}")
VERSION_RE = re.compile(r"[0-9]{4}-[0-9]{2}[a-z]?")
SHA256_RE = re.compile(r"(sha256:)?[0-9a-f]{64}")
COMMIT_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
MAX_RECORD = 16 << 20
MAX_PROMPT = 4 << 20  # a spec (256 KiB) and an arm file's `invoke` (1 MiB) at most
MAX_TRIALS = 20_000
# Runs the self-test and task validation write: not comparisons, so not reported by default.
SKIP_PREFIXES = ("selftest-", "validate-")

KILLED = watchdog.KILL_REASONS
# A trial that ended in one of these is left out of scores (DESIGN §5.2, §6). Its spend still
# counts. `collect_error` has no grade to score (§6). Most say nothing about the arm; the ones
# its agent caused or may have caused (`agent_caused` below) put a reliability warning on the arm.
UNSCORED = (
    "quota_stop",
    "window_full",
    "audit_failed",
    "watchdog_error",
    "harness_error",
    "setup_error",
    "collect_error",
)
SCORED = ("completed", "crash", *KILLED)
LINT_TOOLS = ("ruff", "mypy")
LIMITS = tuple(f.name for f in fields(watchdog.Limits))
WINDOWS = ("five_hour", "seven_day")


class ReportError(BenchError):
    pass


# ---- typed access to untrusted JSON ------------------------------------------------------------


def clean(value: object, limit: int = 300) -> str:
    """A display string: no control characters or lone surrogates, at most `limit` characters."""
    s = value if isinstance(value, str) else str(value)
    s = s.encode("utf-8", "replace").decode("utf-8")
    s = "".join(
        ch if ch in "\n\t" or (ch >= " " and not 0x7F <= ord(ch) < 0xA0) else "�" for ch in s
    )
    return s if len(s) <= limit else s[: limit - 1] + "…"


def dig(doc: object, *keys: str) -> object:
    for k in keys:
        if not isinstance(doc, dict):
            return None
        doc = doc.get(k)
    return doc


def num(value: object, lo: float = 0.0, hi: float = 1e12) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        v = float(value)
    except OverflowError:  # JSON integers have no size limit
        return None
    return v if math.isfinite(v) and lo <= v <= hi else None


def count(value: object) -> int | None:
    return value if type(value) is int and 0 <= value < 1 << 53 else None


def text(value: object, limit: int = 300) -> str | None:
    return clean(value, limit) if isinstance(value, str) else None


def strings(value: object, limit: int = 200, max_items: int = 200) -> list[str]:
    if not isinstance(value, list):
        return []
    return [clean(x, limit) for x in value[:max_items] if isinstance(x, str)]


# ---- tokens and prices -------------------------------------------------------------------------


def tokens(raw: object, vendor: str) -> dict[str, dict[str, dict[str, int]]]:
    """A record's {model: {band: {class: count}}}, checked against the vendor's classes."""
    classes = pricing.VENDORS[vendor]
    out: dict[str, dict[str, dict[str, int]]] = {}
    if not isinstance(raw, dict):
        return out
    for model, bands in list(raw.items())[: _jsonl.MAX_MODELS]:
        if not isinstance(bands, dict):
            continue
        name = _jsonl.model_name(model)
        for band, counts in bands.items():
            if band not in pricing.BAND_FLOOR or not isinstance(counts, dict):
                continue
            slot = out.setdefault(name, {}).setdefault(band, dict.fromkeys(classes, 0))
            for k in classes:
                slot[k] += _jsonl.count(counts.get(k))
    return out


def token_sum(toks: dict[str, dict[str, dict[str, int]]]) -> int:
    return sum(sum(c.values()) for bands in toks.values() for c in bands.values())


def by_class(toks: dict[str, dict[str, dict[str, int]]]) -> dict[str, dict[str, int]]:
    """{model: {class: count}} summed over price bands."""
    out: dict[str, dict[str, int]] = {}
    for model, bands in toks.items():
        slot = out.setdefault(model, {})
        for counts in bands.values():
            for k, v in counts.items():
                slot[k] = slot.get(k, 0) + v
    return out


@functools.cache
def prices(version: str) -> pricing.Pricing:
    """The pricing file a record was priced with, else the newest one."""
    if VERSION_RE.fullmatch(version):
        path = pricing.PRICING_DIR / f"{version}.yaml"
        if path.is_file() and not path.is_symlink():
            return pricing.load(path)
    return pricing.current()


def usd(version: str, vendor: str, toks: dict) -> float | None:
    try:
        return prices(version).cost(vendor, toks)["usd"]
    except (BenchError, KeyError):
        return None


# ---- one trial ---------------------------------------------------------------------------------


@dataclass
class TrialRow:
    """One trial, as the report reads it."""

    run_id: str
    trial_id: str
    arm: str
    task: str
    tier: str
    repetition: int
    runner: str
    exit_reason: str
    dir: Path
    rel: str  # the trial directory relative to the results root, as found on disk
    started: float | None = None
    ended: float | None = None
    graded: bool = False
    resolved: bool = False
    tests_passed: float | None = None
    features_total: int = 0
    features_accepted: float | None = None  # the share of the task's features accepted
    features_failed: list[str] = field(default_factory=list)
    f2p: tuple[int, int] | None = None  # (passed, total)
    overclaim: bool | None = None
    claim: str = "missing"
    usd: float | None = None
    usd_vendor: dict[str, float] = field(default_factory=dict)
    tokens: dict[str, dict[str, dict[str, dict[str, int]]]] = field(default_factory=dict)
    usd_model: dict[tuple[str, str], float] = field(default_factory=dict)
    role_tokens: dict[str, int] = field(default_factory=dict)
    role_usd: dict[str, float] = field(default_factory=dict)
    wall_s: float | None = None
    agent_s: float | None = None
    lint: dict[str, dict] = field(default_factory=dict)
    suppressions: int | None = None
    tamper_flags: list[str] = field(default_factory=list)
    protected_additions: int = 0
    probe: dict | None = None
    window_peak: dict[str, float] = field(default_factory=dict)
    window_moved: dict[str, float] = field(default_factory=dict)
    pricing: str = ""
    final_message: str = ""
    error: str = ""
    kill_detail: str = ""
    collect_cause: str = ""  # "agent" or "harness" for a collect_error; "" before it was recorded
    window_mode: bool = False  # run with a window budget (§5.2)
    quota_stop: str = ""  # for a quota stop: "start" or "during"; "" before it was recorded
    # What the trial ran with (§10.1, gate 2), as {item: value}. None: the record doesn't hold it.
    # An item that can't apply to the trial is left out.
    setup: dict[str, str | None] = field(default_factory=dict)
    limits: dict[str, str] | None = None  # the watchdog's limits, by name
    bench_dirty: bool = False  # the bench had uncommitted changes, which no hash covers

    @property
    def key(self) -> tuple[str, str]:
        return (self.run_id, self.trial_id)

    @property
    def scored(self) -> bool:
        return self.exit_reason in SCORED

    @property
    def agent_caused(self) -> bool:
        """Unscored by the agent's doing, or perhaps: collection failed on what it left (a
        collect_error the harness didn't own, so also one from before causes were recorded), the
        watchdog couldn't watch it (the monitor, which reads the agent's files, stopped reporting,
        or the window mode got no five-hour reading), its audit failed (the agent can write a
        malformed or overage line into the audited files), or a window-mode trial got a quota
        stop after its start, which a forged usage reading can cause (DESIGN §5.2, §6, §9)."""
        if self.exit_reason == "collect_error":
            return self.collect_cause != "harness"
        if self.exit_reason == "quota_stop":
            return self.window_mode and self.quota_stop != "start"
        return self.exit_reason in ("audit_failed", "watchdog_error")

    @property
    def exit_label(self) -> str:
        if self.exit_reason != "collect_error":
            return self.exit_reason
        return f"collect_error ({self.collect_cause or 'cause not recorded'})"

    @property
    def killed(self) -> bool:
        return self.exit_reason in KILLED

    @property
    def failed(self) -> bool:
        return self.scored and not self.resolved

    @property
    def feature_graded(self) -> bool:
        return self.features_total > 0

    @property
    def score(self) -> float:
        """The trial's score (§9): the share of features accepted on a feature-graded task, else
        resolved as 0 or 1. A watchdog kill keeps the features its tests accepted, but it cannot
        resolve (§7)."""
        if self.feature_graded:
            return self.features_accepted or 0.0
        return 1.0 if self.resolved else 0.0


def _lint(rec: dict) -> tuple[dict[str, dict], int | None]:
    out = {}
    # When the patch didn't apply, the tools ran on the unpatched tree and report 0 new
    # findings; the run as a whole carries the real status (§6 step 4b).
    overall = text(dig(rec, "lint", "status"), 20)
    for tool in LINT_TOOLS:
        doc = dig(rec, "lint", tool)
        if not isinstance(doc, dict):
            continue
        by_code = doc.get("new_by_code")
        codes = {}
        if isinstance(by_code, dict):
            for k, v in list(by_code.items())[:200]:
                if isinstance(k, str) and count(v) is not None:
                    codes[clean(k, 40)] = v
        status = text(doc.get("status"), 20) or "unknown"
        out[tool] = {
            "status": overall if overall not in (None, "ok") else status,
            "new": count(doc.get("new_total")),
            "by_code": codes,
            "findings": [
                {
                    "path": text(f.get("path"), 200) or "",
                    "code": text(f.get("code"), 40) or "",
                    "message": text(f.get("message"), 200) or "",
                    "count": count(f.get("count")) or 0,
                }
                for f in (doc.get("new") if isinstance(doc.get("new"), list) else [])[:50]
                if isinstance(f, dict)
            ],
        }
    return out, count(dig(rec, "lint", "suppressions_added"))


def counter(value: object) -> dict[str, int]:
    if not isinstance(value, dict):
        return {}
    out = {}
    for k, v in list(value.items())[:50]:
        c = count(v)
        if c is not None:
            out[clean(k, 40)] = c
    return out


def _probe(rec: dict) -> dict | None:
    st = dig(rec, "probes", "super_team")
    if not isinstance(st, dict) or not isinstance(st.get("runs"), dict):
        return None
    runs = {}
    for name, m in list(st["runs"].items())[:20]:
        if not isinstance(m, dict):
            continue
        # A version 2 checkpoint records checks, not attempts or rounds (DESIGN §9): None. Records
        # from before version 2 was read carry no version and are version 1.
        v2 = m.get("version") == 2
        runs[clean(name, 80)] = {
            "version": 2 if v2 else 1,
            "phase": text(m.get("phase"), 40) or "unknown",
            "lanes": count(m.get("lanes")) or 0,
            "lanes_by_status": counter(m.get("lanes_by_status")),
            "verification_rounds": None if v2 else (count(m.get("verification_rounds")) or 0),
            "review_rounds": None if v2 else (count(m.get("review_rounds")) or 0),
            "attempts": None if v2 else (count(m.get("attempts")) or 0),
            "attempts_by_role": counter(m.get("attempts_by_role")),
            "attempts_superseded": None if v2 else (count(m.get("attempts_superseded")) or 0),
            "checks": (count(m.get("checks")) or 0) if v2 else None,
            "checks_by_kind": counter(m.get("checks_by_kind")),
            "findings": count(m.get("findings")) or 0,
            "findings_by_disposition": counter(m.get("findings_by_disposition")),
        }
    return {"runs": runs, "unreadable": count(st.get("unreadable")) or 0}


def _sha256(value: object) -> str | None:
    return value if isinstance(value, str) and SHA256_RE.fullmatch(value) else None


def _effort(value: object) -> str | None:
    """The arm file's effort per model block. A block without one says so, which an older record,
    with no `arm_effort` at all, can't."""
    if not isinstance(value, dict):
        return None
    out = []
    for block in ("claude", "codex"):
        if block in value:
            effort = value[block]
            if effort is not None and not isinstance(effort, str):
                return None
            out.append(f"{block}: {'not set' if effort is None else clean(effort, 20)}")
    return ", ".join(out) or "no model in the arm file"


def _install_commits(value: object) -> str | None:
    if not isinstance(value, list):
        return None
    out = []
    for item in value[:100]:
        commit, dirty = dig(item, "git", "commit"), dig(item, "git", "dirty")
        known = isinstance(commit, str) and COMMIT_RE.fullmatch(commit)
        state = " (uncommitted changes)" if dirty is True else ""
        if not isinstance(dirty, bool):
            state = " (clean or not: unknown)"
        name = text(dig(item, "name"), 120) or "?"
        out.append(f"{name}: {commit + state if known else 'no known commit'}")
    return "; ".join(out) or "nothing installed"


def _limits(value: object) -> dict[str, str] | None:
    """The watchdog's limits, by the names it gives them: any other name is ignored."""
    if not isinstance(value, dict):
        return None
    out = {}
    for k in LIMITS:
        if k not in value:
            continue
        v = value[k]
        x = num(v, -1e15, 1e15)
        if x is not None:
            out[k] = str(int(x)) if x.is_integer() else repr(x)
        else:
            scalar = isinstance(v, str | bool | int | float)
            out[k] = "none" if v is None else clean(v, 40) if scalar else "?"
    return out


def _setup(rec: dict, row: TrialRow) -> dict[str, str | None]:
    """What gate 2 of the decision rule freezes (§10.1), but for the limits."""
    versions = rec.get("versions")
    commit, dirty = dig(versions, "bench", "commit"), dig(versions, "bench", "dirty")
    known = isinstance(commit, str) and COMMIT_RE.fullmatch(commit) and isinstance(dirty, bool)
    prompt = read_file(row.dir / "prompt.md", MAX_PROMPT)
    out = {
        "arm_file": _sha256(rec.get("arm_file_sha256")),
        "effort": _effort(rec.get("arm_effort")),
        "install": _sha256(rec.get("arm_install_sha256")),
        "install_commits": _install_commits(rec.get("arm_install")),
        "bench": f"{commit}{' (uncommitted changes)' if dirty else ''}" if known else None,
        "task_file": _sha256(rec.get("task_file_sha256")),
        "spec": _sha256(rec.get("task_spec_sha256")),
        "hidden": _sha256(rec.get("task_hidden_sha256")),
        "base": _sha256(rec.get("task_base_sha256")),
        "image": _sha256(dig(versions, "image_id")),
        "grade_image": _sha256(dig(versions, "grade_image_id")),
        "prompt": hashlib.sha256(prompt).hexdigest() if prompt is not None else None,
    }
    # Only Claude Code names its model and version at the start, and only a trial that used Codex
    # names a Codex version. Elsewhere their absence isn't a gap in the record.
    codex_versions = strings(dig(rec, "usage", "codex", "cli_versions"), 40, 20)
    models = sorted({m for toks in row.tokens.values() for m in toks})
    for key, value, expected_of in (
        ("claude_model", text(dig(rec, "agent", "init", "model"), 100), ("claude-code",)),
        (
            "claude_cli",
            text(dig(rec, "agent", "init", "claude_code_version"), 40),
            ("claude-code",),
        ),
        ("codex_cli", ", ".join(sorted(codex_versions)) or None, ("codex",)),
        ("models", ", ".join(models) or None, ("claude-code", "codex")),
    ):
        if value is not None or row.runner in expected_of:
            out[key] = value
    return out


def _exit_reason(value: object) -> str:
    reason = text(value, 40) or "unknown"
    return watchdog.OLD_EXIT_REASONS.get(reason, reason)


def parse_record(rec: dict, trial_dir: Path, rel: str) -> TrialRow:
    g = rec.get("grade") if isinstance(rec.get("grade"), dict) else None
    row = TrialRow(
        run_id=text(rec.get("run_id"), 200) or trial_dir.parent.name,
        trial_id=text(rec.get("trial_id"), 64) or trial_dir.name,
        arm=text(rec.get("arm"), 80) or "unknown-arm",
        task=text(rec.get("task"), 120) or "unknown-task",
        tier=text(rec.get("tier"), 8) or "?",
        # Records from before the glossary spell some keys and exit reasons the old way.
        repetition=count(rec.get("repetition", rec.get("rep"))) or 0,
        runner=text(rec.get("runner"), 20) or "?",
        exit_reason=_exit_reason(rec.get("exit_reason")),
        dir=trial_dir,
        rel=rel,
        started=epoch(rec.get("started_at")),
        ended=epoch(rec.get("ended_at")),
    )
    if g is not None:
        row.graded = True
        row.resolved = g.get("resolved") is True
        row.tests_passed = num(g.get("tests_passed", g.get("partial")), 0.0, 1.0)
        feats = g.get("features")
        if isinstance(feats, dict):
            row.features_total = count(feats.get("total")) or 0
            row.features_accepted = num(feats.get("score"), 0.0, 1.0)
            row.features_failed = strings(feats.get("failed"), 80, 100)
        f2p = g.get("fail_to_pass")
        if isinstance(f2p, dict) and count(f2p.get("total")) is not None:
            unmatched = f2p.get("unmatched_selectors")
            total = count(f2p.get("total")) or 0
            total += len(unmatched) if isinstance(unmatched, list) else 0
            row.f2p = (count(f2p.get("passed")) or 0, total)
        oc = g.get("overclaim")
        # Unscored trials have no overclaim value (§9); records before M3's review wrote false.
        row.overclaim = oc if isinstance(oc, bool) and row.scored else None
    cause = rec.get("collect_cause")
    row.collect_cause = cause if cause in ("agent", "harness") else ""
    row.window_mode = dig(rec, "watchdog", "limits", "window_budget") is not None
    stop = dig(rec, "watchdog", "quota_stop")
    row.quota_stop = stop if stop in ("start", "during") else ""
    claim = rec.get("claim")
    row.claim = claim if claim in ("complete", "incomplete", "missing") else "missing"
    usage = rec.get("usage") if isinstance(rec.get("usage"), dict) else {}
    version = text(usage.get("pricing"), 20) or ""
    row.pricing = version
    row.usd = num(usage.get("usd_equiv"))
    for vendor, key in (("anthropic", "claude"), ("openai", "codex")):
        toks = tokens(dig(usage, key, "tokens"), vendor)
        if not toks:
            continue
        row.tokens[vendor] = toks
        v = num(dig(usage, key, "usd"))
        row.usd_vendor[vendor] = v if v is not None else (usd(version, vendor, toks) or 0.0)
        for model, bands in toks.items():
            row.usd_model[(vendor, model)] = usd(version, vendor, {model: bands}) or 0.0
    roles = dig(usage, "claude", "by_role")
    for role in ("main", "subagents"):
        toks = tokens(dig(roles, role), "anthropic")
        row.role_tokens[role] = token_sum(toks)
        row.role_usd[role] = usd(version, "anthropic", toks) or 0.0
    row.role_tokens["codex"] = token_sum(row.tokens.get("openai", {}))
    row.role_usd["codex"] = row.usd_vendor.get("openai", 0.0)
    row.wall_s = num(rec.get("wall_seconds"), 0.0, 1e8)
    row.agent_s = num(rec.get("agent_seconds"), 0.0, 1e8)
    row.lint, row.suppressions = _lint(rec)
    row.tamper_flags = strings(rec.get("tamper_flags"), 200, 50)
    pa = rec.get("protected_additions")
    row.protected_additions = len(pa) if isinstance(pa, list) else 0
    row.probe = _probe(rec)
    readings = dig(rec, "watchdog", "usage_windows") or dig(rec, "watchdog", "quota")
    agent = rec.get("agent") if isinstance(rec.get("agent"), dict) else {}
    first_doc = agent.get("usage_windows_first", agent.get("rate_limit_first"))
    last_doc = agent.get("usage_windows", agent.get("rate_limit"))
    for window in WINDOWS:
        peak = num(dig(readings, "peak", window), 0.0, 1.0)
        if peak is not None:
            row.window_peak[window] = peak
        first = num(dig(first_doc, "utilization", window), 0.0, 1.0)
        last = num(dig(last_doc, "utilization", window), 0.0, 1.0)
        same_window = dig(first_doc, "resets_at", window) == dig(last_doc, "resets_at", window)
        if first is not None and last is not None and same_window:
            row.window_moved[window] = last - first
        if row.window_mode:
            # The window mode counts the share from its window probe's reading, which the
            # agent can't write, as the window budget did (§5.2).
            moved = num(dig(readings, "moved", window), 0.0, 2.0)
            if moved is not None:
                row.window_moved[window] = moved
            else:
                row.window_moved.pop(window, None)
    row.final_message = text(dig(rec, "agent", "final_message"), 2000) or ""
    row.error = text(rec.get("error"), 500) or ""
    row.kill_detail = text(dig(rec, "watchdog", "kill_detail"), 200) or ""
    row.setup = _setup(rec, row)
    row.limits = _limits(dig(rec, "watchdog", "limits"))
    row.bench_dirty = dig(rec, "versions", "bench", "dirty") is True
    return row


# ---- finding and loading -----------------------------------------------------------------------


def _real_dir(p: Path) -> bool:
    try:
        return stat.S_ISDIR(p.lstat().st_mode)
    except OSError:
        return False


def real_path(base: Path, *parts: str, final: str = "dir") -> Path | None:
    """base/parts when no component below base is a link and the last one is a real directory
    (final="dir") or regular file (final="file"); else None. Trial directories hold agent-written
    files, so nothing under them is followed (DESIGN §13.5)."""
    p = base
    for i, part in enumerate(parts):
        p = p / part
        try:
            mode = p.lstat().st_mode
        except OSError:
            return None
        last = i == len(parts) - 1
        want_file = last and final == "file"
        if not (stat.S_ISREG(mode) if want_file else stat.S_ISDIR(mode)):
            return None
    return p


def find_runs(root: Path, names: list[str]) -> list[Path]:
    """Run directories under root: the ones named, or every run but self-tests and validations."""
    if not _real_dir(root):
        raise ReportError(f"no results directory at {root}")
    if names:
        out = []
        for name in names:
            if not RUN_RE.fullmatch(name) or not _real_dir(root / name):
                raise ReportError(f"no run {name!r} under {root}")
            out.append(root / name)
        return out
    return sorted(
        root / e
        for e in os.listdir(root)
        if RUN_RE.fullmatch(e) and not e.startswith(SKIP_PREFIXES) and _real_dir(root / e)
    )


def read_file(path: Path, limit: int) -> bytes | None:
    """A small regular file's bytes, opened without following a link."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
            return None
        return f.read(limit)


def read_json(path: Path, limit: int = MAX_RECORD) -> object:
    data = read_file(path, limit)
    if data is None:
        return None
    try:
        return json.loads(data)
    except (ValueError, RecursionError):
        return None


def load_trials(root: Path, runs: list[Path]) -> tuple[list[TrialRow], list[str]]:
    """Every trial in the runs, once each. Returns (trials, problems)."""
    trials: dict[tuple[str, str], TrialRow] = {}
    problems: list[str] = []
    for run in runs:
        for name in sorted(os.listdir(run)):
            d = run / name
            if not _real_dir(d):
                continue
            rec = read_json(d / "record.json")
            if not isinstance(rec, dict):
                problems.append(f"{run.name}/{clean(name, 120)}: no readable record.json")
                continue
            missing = [k for k in ("arm", "task", "exit_reason") if text(rec.get(k)) is None]
            if missing:
                problems.append(f"{run.name}/{clean(name, 120)}: no {', '.join(missing)}")
                continue
            row = parse_record(rec, d, f"{run.name}/{name}")
            if row.scored and not row.graded:
                # Every scored exit is graded (§6); only a run without grading lacks one.
                problems.append(
                    f"{run.name}/{clean(name, 120)}: exit {row.exit_reason} but no grade"
                )
                continue
            if row.key in trials:
                problems.append(f"{run.name}/{clean(name, 120)}: trial {row.trial_id} seen before")
                continue
            if len(trials) >= MAX_TRIALS:
                raise ReportError(f"more than {MAX_TRIALS} trials")
            trials[row.key] = row
    return sorted(trials.values(), key=lambda t: (t.arm, t.task, t.repetition, t.run_id)), problems


def reference_bars(validation: Path) -> dict[str, dict[str, int]]:
    """New ruff and mypy findings the task's reference patch adds, from the newest
    `bench task validate` report per task (DESIGN §13.4: compare arms with these, not zero)."""
    newest: dict[str, tuple[str, dict[str, int]]] = {}
    if not _real_dir(validation):
        return {}
    for name in sorted(os.listdir(validation))[:5000]:
        if not name.endswith(".json"):
            continue
        doc = read_json(validation / name, 16 << 20)
        task = text(dig(doc, "task"), 120)
        # Validation reports from before the glossary call the reference solution `oracle`.
        tries = dig(doc, "reference") or dig(doc, "oracle")
        if task is None or not isinstance(tries, list) or not tries:
            continue
        bars = {}
        for tool in LINT_TOOLS:
            lint = dig(tries[0], "lint", tool)
            if dig(lint, "status") == "ok" and count(dig(lint, "new_total")) is not None:
                bars[tool] = dig(lint, "new_total")
        when = text(dig(doc, "started_at"), 40) or ""
        if bars and (task not in newest or when >= newest[task][0]):
            newest[task] = (when, bars)
    return {t: b for t, (_, b) in newest.items()}
