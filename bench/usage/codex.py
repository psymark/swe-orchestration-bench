"""Codex rollout usage and subscription audit (DESIGN §8, §5.1), live or after the fact.

Every `codex exec` writes `$CODEX_HOME/sessions/YYYY/MM/DD/rollout-*.jsonl`. Each response is a
`token_usage_record` with `model`, `response_id` and its own `usage`; `event_msg/token_count`
carries the thread's cumulative `total_token_usage` and the account's `rate_limits`. A resume
appends to the same file, so per-response records counted once by `response_id` cover every
thread exactly once. `input_tokens` includes cached input; the uncached part is what remains.
Records and totals are both kept: if a file's last total exceeds what its records explain (a
record lost or deleted), the difference is charged to an unattributed bucket.
"""

from __future__ import annotations

import hashlib
import json
import os

from . import _jsonl

CLASSES = ("input", "output", "cache_read", "cache_write")
MAX_RESPONSES = 500_000
MAX_FILES = 10_000


def _usage(u: dict) -> tuple[list[int], int]:
    """(classes, prompt size) of one usage object."""
    total_in = _jsonl.count(u.get("input_tokens"))
    cached = _jsonl.count(u.get("cached_input_tokens"))
    write = _jsonl.count(u.get("cache_write_input_tokens"))
    # M2: no cache writes were seen on a subscription, so whether input_tokens includes them is
    # unverified. Treat them as part of the input, so nothing is counted twice.
    uncached = max(0, total_in - cached - write)
    return [uncached, _jsonl.count(u.get("output_tokens")), cached, write], total_in


class Rollouts:
    def __init__(self, max_responses: int = MAX_RESPONSES) -> None:
        self.max_responses = max_responses
        self.responses: dict[str, tuple[str, str, str, list[int]]] = {}  # id -> (file, model, …)
        self.overflow = False
        self.all = _jsonl.Totals(CLASSES)  # running totals over records
        self.per_file: dict[str, list[int]] = {}  # record sums per file, to compare with totals
        self.file_totals: dict[str, list[int]] = {}
        self.file_models: dict[str, str] = {}  # the latest turn_context model per file
        self.tails: dict[str, _jsonl.Tail] = {}
        self.repeats = _jsonl.Repeats()
        self.malformed = 0
        self.files_over_limit = False
        self.models: set[str] = set()
        self.plan_types: set[str] = set()
        self.credit_events = 0
        self.credits_on = 0
        self.rate_events = 0
        self.usage_windows: dict | None = None
        self.window_time: float | None = None
        self.cli_versions: set[str] = set()

    def scan(self, sessions: str, to_eof: bool = False) -> None:
        """Read whatever is new: up to a byte limit per file per pass (the live monitor), or every
        byte (the host's final accounting, `to_eof`)."""
        paths, over = _jsonl.jsonl_files(sessions, MAX_FILES)
        self.files_over_limit |= over
        for path in paths:
            tail = self.tails.setdefault(path, _jsonl.Tail())
            while True:
                lines, dropped = tail.lines(path)
                self.malformed += dropped
                for line in lines:
                    self.feed(line, path=path)
                if not to_eof or tail.at_eof:
                    break

    def feed(self, line: bytes, *, path: str) -> None:
        ev = _jsonl.parse(line)
        if ev is None:
            self.malformed += 1
            return
        kind, payload = ev.get("type"), ev.get("payload")
        if not isinstance(payload, dict):
            return
        if kind == "token_usage_record":
            self._record(payload, path)
        elif kind == "event_msg" and payload.get("type") == "token_count":
            self._token_count(payload, path, _jsonl.epoch(ev.get("timestamp")))
        elif kind == "turn_context":
            self.file_models[path] = _jsonl.model_name(payload.get("model"))
        elif kind == "session_meta":
            v = payload.get("cli_version")
            if isinstance(v, str) and len(self.cli_versions) < 10:
                self.cli_versions.add(v[:40])
        elif kind == "response_item":
            self._tool(payload, path)

    def _record(self, p: dict, path: str) -> None:
        usage = p.get("usage")
        if not isinstance(usage, dict):
            self.malformed += 1
            return
        values, prompt = _usage(usage)
        model = _jsonl.model_name(p.get("model"))
        if len(self.models) < _jsonl.MAX_MODELS:
            self.models.add(model)
        key = p.get("response_id")
        if not isinstance(key, str) or not key or len(key) > 200:
            key = hashlib.sha256(line_id(p)).hexdigest()
        prev = self.responses.get(key)
        if prev is not None:
            merged = [max(a, b) for a, b in zip(prev[3], values, strict=True)]
            if merged != prev[3]:
                self._account(
                    prev[0], prev[1], prev[2], [b - a for a, b in zip(prev[3], merged, strict=True)]
                )
                self.responses[key] = (prev[0], prev[1], prev[2], merged)
            return
        if len(self.responses) < self.max_responses:
            self.responses[key] = (path, model, _jsonl.band(prompt), values)
        else:
            self.overflow = True
        self._account(path, model, _jsonl.band(prompt), values)

    def _account(self, path: str, model: str, band: str, values: list[int]) -> None:
        self.all.add(model, band, values)
        acc = self.per_file.setdefault(path, [0] * len(CLASSES))
        for i, v in enumerate(values):
            acc[i] += v

    def _token_count(self, p: dict, path: str, timestamp: float | None) -> None:
        info = p.get("info")
        if isinstance(info, dict) and isinstance(info.get("total_token_usage"), dict):
            values, _ = _usage(info["total_token_usage"])
            prev = self.file_totals.get(path, [0] * len(CLASSES))
            self.file_totals[path] = [max(a, b) for a, b in zip(prev, values, strict=True)]
        rl = p.get("rate_limits")
        if not isinstance(rl, dict):
            return
        self.rate_events += 1
        plan = rl.get("plan_type")
        if isinstance(plan, str) and len(self.plan_types) < 10:
            self.plan_types.add(plan[:40])
        credits = rl.get("credits")
        if isinstance(credits, dict):
            self.credit_events += 1
            if credits.get("has_credits") is not False:
                self.credits_on += 1
        # Audit every event above. File order only breaks ties for the displayed snapshot.
        if self.window_time is not None and (timestamp is None or timestamp < self.window_time):
            return
        self.window_time = timestamp
        windows = {}
        for name in ("primary", "secondary"):
            w = rl.get(name)
            if isinstance(w, dict):
                used = w.get("used_percent")
                windows[name] = {
                    "used_percent": used if type(used) in (int, float) else None,
                    "window_minutes": _jsonl.count(w.get("window_minutes")),
                    "resets_at": _jsonl.count(w.get("resets_at")),
                }
        self.usage_windows = {"plan_type": plan if isinstance(plan, str) else None, **windows}

    def _tool(self, p: dict, path: str) -> None:
        kind = p.get("type")
        if kind not in ("function_call", "custom_tool_call", "local_shell_call"):
            return
        try:
            body = json.dumps(
                [kind, p.get("name"), p.get("arguments"), p.get("input"), p.get("action")],
                sort_keys=True,
            )
        except (TypeError, ValueError, RecursionError):
            body = repr(kind)
        self.repeats.see(path, hashlib.sha256(body.encode()).hexdigest())

    # -- results -------------------------------------------------------------------------------

    def totals(self) -> dict[str, dict[str, dict[str, int]]]:
        out = self.all.as_dict()
        missing = [0] * len(CLASSES)
        for path, total in self.file_totals.items():
            seen = self.per_file.get(path, [0] * len(CLASSES))
            for i, (a, b) in enumerate(zip(total, seen, strict=True)):
                missing[i] += max(0, a - b)
        if any(missing):
            # Totals the records don't explain (records lost or deleted), at the ceiling price.
            bucket = out.setdefault("unattributed", {}).setdefault(
                "base", dict.fromkeys(CLASSES, 0)
            )
            for k, v in zip(CLASSES, missing, strict=True):
                bucket[k] += v
        return out

    def audit(self) -> dict:
        """§5.1: every rate-limit reading needs a plan type and credits switched off."""
        problems = []
        if self.responses and not self.rate_events:
            problems.append("no rate_limits in any token_count event")
        if self.rate_events and (not self.plan_types or self.credit_events < self.rate_events):
            problems.append("rate_limits without plan_type or credits")
        if self.credits_on:
            problems.append("credits not reported off (credits.has_credits must be false)")
        if self.files_over_limit:
            problems.append(f"more than {MAX_FILES} rollout files: the rest were not audited")
        return {
            "ok": not problems,
            "problems": problems,
            "plan_types": sorted(self.plan_types),
            "models": sorted(self.models),
        }

    def summary(self) -> dict:
        return {
            "tokens": self.totals(),
            "responses": len(self.responses),
            "files": len(self.tails) or len(self.file_totals),
            "dedup_overflow": self.overflow,
            "malformed_lines": self.malformed,
            "files_over_limit": self.files_over_limit,
            "max_repeated_tool_call": self.repeats.max,
            "audit": self.audit(),
            "usage_windows": self.usage_windows,
            "cli_versions": sorted(self.cli_versions),
        }


def line_id(p: dict) -> bytes:
    try:
        return json.dumps(p, sort_keys=True).encode()
    except (TypeError, ValueError, RecursionError):
        return os.urandom(16)
