"""Worker timelines for the report's Gantt charts and parallelism metrics (DESIGN §9).

Read from a trial's redacted copies in results/: Claude transcripts (the main session and each
subagent under `<session>/subagents/`), Codex rollouts and the super team's `state.yaml`. All of
them are agent-writable, so files are found without following links, lines are bounded, and a
timestamp outside the trial's own start and end (from the harness's record) is dropped.

- A Claude subagent is one bar, from its transcript's first timestamp to its last.
- A Codex rollout is one bar per turn: `codex exec resume` appends to the same file (§8), so a
  new bar starts at each `task_started` event, and the gap between turns isn't counted.
- In a `codex` trial only rollouts marked as spawned threads count as workers.
- A subagent the super team's checkpoint names is labelled from it: a version 1 attempt's
  `agent_id` with the attempt's role and lane, a version 2 work item's agent with its owner and
  id, and a version 2 check's agent with its kind and requirement (`super_team.attempt_agents`).
"""

from __future__ import annotations

import os
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from bench.probes import super_team
from bench.report.records import TrialRow, clean, dig, epoch, read_json, real_path
from bench.usage import _jsonl

MAX_FILES = 2_000
MAX_BYTES = 1 << 30  # read at most this much transcript per trial
MAX_BARS = 200
SLACK_S = 300.0  # timestamps this far outside the trial's own start and end are dropped
EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
REPO = "/work/repo/"
# Product code: the repo and codex-delegate's worktrees beside it (§6), not the super team's own
# checkpoint directory.
PRODUCT = re.compile(r"/work/(repo|wt-[^/]+)/(?!\.super-team(/|$))")


@dataclass
class Bar:
    kind: str  # "main", "subagent" or "codex"
    label: str
    start: float
    end: float
    ref: str  # the file, relative to the results root


@dataclass
class Timeline:
    bars: list[Bar] = field(default_factory=list)
    start: float = 0.0
    end: float = 0.0
    peak: int = 0
    worker_s: float = 0.0
    steps: list[tuple[float, int]] = field(default_factory=list)
    subagent_types: Counter = field(default_factory=Counter)
    workers: int = 0  # every worker found, also when the chart shows fewer (MAX_BARS)
    codex_turns: int = 0
    takeovers: int = 0
    dropped_timestamps: int = 0
    truncated: bool = False

    @property
    def span_s(self) -> float:
        return max(0.0, self.end - self.start)

    @property
    def mean_concurrency(self) -> float | None:
        """Time-weighted mean of running workers over the agent's whole span; None without
        workers."""
        return self.worker_s / self.span_s if self.span_s > 0 and self.workers else None


class _Reader:
    def __init__(self, trial: TrialRow) -> None:
        self.trial = trial
        lo = trial.started - SLACK_S if trial.started is not None else None
        hi = trial.ended + SLACK_S if trial.ended is not None else None
        self.window = (lo, hi)
        self.remaining = MAX_BYTES
        self.dropped = 0
        self.truncated = False

    def events(self, path: str):
        """Parsed JSON objects of one file, with their epoch timestamp or None."""
        tail = _jsonl.Tail()
        while self.remaining > 0:
            before = tail.offset
            lines, _ = tail.lines(path)
            self.remaining -= tail.offset - before
            for line in lines:
                ev = _jsonl.parse(line)
                if ev is None:
                    continue
                yield ev, self.time(ev.get("timestamp"))
            if tail.at_eof:
                return
        self.truncated = True

    def time(self, value: object) -> float | None:
        t = epoch(value)
        if t is None:
            return None
        lo, hi = self.window
        if (lo is not None and t < lo) or (hi is not None and t > hi):
            self.dropped += 1
            return None
        return t


def _rel(results_root: Path, path: str) -> str:
    return Path(os.path.relpath(path, results_root)).as_posix()


def _attempt_labels(collected: Path) -> dict[str, str]:
    """agent id → label from each collected super team checkpoint (`super_team.attempt_agents`)."""
    out: dict[str, str] = {}
    root = real_path(collected, "probes", "super-team")
    if root is None:
        return out
    try:
        runs = sorted(os.listdir(root))[: super_team.MAX_FILES]
    except OSError:
        return out
    for run in runs:
        path = real_path(root, run, "state.yaml", final="file")
        if path is None:
            continue
        doc = super_team.load(path)
        if doc is None:
            continue
        out |= super_team.attempt_agents(doc)
    return out


def _subagent_meta(path: str) -> tuple[str, str]:
    """(agent type, description) from Claude Code's `agent-<id>.meta.json` beside a transcript."""
    meta = read_json(Path(path[: -len(".jsonl")] + ".meta.json"), 64 << 10)
    kind = dig(meta, "agentType")
    desc = dig(meta, "description")
    return (
        clean(kind, 40) if isinstance(kind, str) else "subagent",
        clean(desc, 80) if isinstance(desc, str) else "",
    )


def _takeovers(ev: dict, seen: set[str]) -> int:
    """The main session's own edits to product files (§9's takeover count)."""
    if ev.get("type") != "assistant":
        return 0
    content = dig(ev, "message", "content")
    n = 0
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            continue
        if block.get("name") not in EDIT_TOOLS:
            continue
        ident = block.get("id")
        if isinstance(ident, str):
            if ident in seen:
                continue
            seen.add(ident)
        inp = block.get("input")
        path = None
        if isinstance(inp, dict):
            path = inp.get("file_path") or inp.get("notebook_path")
        if not isinstance(path, str):
            continue
        if not path.startswith("/"):
            path = REPO + path
        if PRODUCT.match(os.path.normpath(path)):
            n += 1
    return n


def build(trial: TrialRow, results_root: Path) -> Timeline | None:
    """The trial's timeline, or None when it left no timestamped transcript or rollout."""
    collected = real_path(trial.dir, "collected")
    if collected is None:
        return None
    reader = _Reader(trial)
    tl = Timeline()
    labels = _attempt_labels(collected)
    seen_tools: set[str] = set()
    projects = real_path(collected, "claude", "projects")
    files, over = _jsonl.jsonl_files(str(projects), MAX_FILES) if projects else ([], False)
    tl.truncated |= over
    for path in files:
        # <project>/<session>/subagents/agent-<id>.jsonl, by its place below projects/ only.
        is_sub = "subagents" in Path(os.path.relpath(path, projects)).parts[:-1]
        first = last = None
        for ev, t in reader.events(path):
            if not is_sub:
                tl.takeovers += _takeovers(ev, seen_tools)
            if t is not None:
                first = t if first is None else min(first, t)
                last = t if last is None else max(last, t)
        if first is None or last is None:
            continue
        name = os.path.basename(path)[: -len(".jsonl")]
        if is_sub:
            kind, desc = _subagent_meta(path)
            tl.subagent_types[kind] += 1
            agent = name.removeprefix("agent-")
            role = labels.get(agent)
            label = " · ".join(x for x in (role, kind, desc) if x)
            tl.bars.append(
                Bar("subagent", clean(label, 120), first, last, _rel(results_root, path))
            )
        else:
            tl.bars.append(Bar("main", "main session", first, last, _rel(results_root, path)))
    sessions = real_path(collected, "codex", "sessions")
    rollouts, over = _jsonl.jsonl_files(str(sessions), MAX_FILES) if sessions else ([], False)
    tl.truncated |= over
    for path in rollouts:
        codex_kind = "main" if trial.runner == "codex" else "codex"
        segments: list[list[float]] = []
        current: list[float] = []
        for ev, t in reader.events(path):
            if ev.get("type") == "session_meta":
                spawn = dig(ev, "payload", "source", "subagent", "thread_spawn")
                if isinstance(spawn, dict):
                    codex_kind = "codex"
                continue  # metadata before the first task_started is not a separate turn
            if (
                ev.get("type") == "event_msg"
                and dig(ev, "payload", "type") == "task_started"
                and current
            ):
                segments.append(current)
                current = []
            if t is not None:
                current = [min(current[0], t), max(current[1], t)] if current else [t, t]
        if current:
            segments.append(current)
        name = clean(os.path.basename(path), 80)
        for i, (first, last) in enumerate(segments):
            label = name if len(segments) == 1 else f"{name} (turn {i + 1})"
            tl.bars.append(Bar(codex_kind, label, first, last, _rel(results_root, path)))
            if codex_kind == "codex":
                tl.codex_turns += 1
    tl.dropped_timestamps = reader.dropped
    tl.truncated |= reader.truncated
    if not tl.bars:
        return None
    tl.bars.sort(key=lambda b: (b.kind != "main", b.start, b.label))
    tl.start = min(b.start for b in tl.bars)
    tl.end = max(b.end for b in tl.bars)
    _concurrency(tl)  # over every bar; only the chart is cut
    if len(tl.bars) > MAX_BARS:
        tl.bars, tl.truncated = tl.bars[:MAX_BARS], True
    return tl


def _concurrency(tl: Timeline) -> None:
    edges: list[tuple[float, int]] = []
    for b in tl.bars:
        if b.kind == "main":
            continue
        tl.workers += 1
        tl.worker_s += b.end - b.start
        edges += [(b.start, 1), (b.end, -1)]
    edges.sort()  # at one instant, ends come first: back-to-back workers don't overlap
    running = 0
    steps = [(tl.start, 0)]
    for t, d in edges:
        running += d
        tl.peak = max(tl.peak, running)
        if steps and steps[-1][0] == t:
            steps[-1] = (t, running)
        else:
            steps.append((t, running))
    steps.append((tl.end, running))
    tl.steps = steps
