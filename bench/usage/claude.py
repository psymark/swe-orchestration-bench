"""Claude Code transcript usage (DESIGN §8), live or after the fact.

Reads `<config>/projects/**/*.jsonl`: main sessions and `<session>/subagents/agent-*.jsonl`. Every
assistant entry carries `message.usage`. One API response can span several lines with the same
`requestId` and message id, so each response counts once, keeping the largest value seen for each
field: forged duplicates can confirm a count but never lower it. Cache writes are split into the
5-minute and 1-hour kinds, which are priced differently (§13.2).
"""

from __future__ import annotations

import hashlib
import json
import os

from . import _jsonl

CLASSES = ("input", "output", "cache_read", "cache_write_5m", "cache_write_1h")
MAX_RESPONSES = 500_000
MAX_FILES = 10_000


def response_usage(usage: dict) -> list[int]:
    """The five token classes of one response's `message.usage`."""
    created = _jsonl.count(usage.get("cache_creation_input_tokens"))
    split = usage.get("cache_creation")
    w1h = 0
    if isinstance(split, dict):
        w1h = min(created, _jsonl.count(split.get("ephemeral_1h_input_tokens")))
    return [
        _jsonl.count(usage.get("input_tokens")),
        _jsonl.count(usage.get("output_tokens")),
        _jsonl.count(usage.get("cache_read_input_tokens")),
        created - w1h,
        w1h,
    ]


def stream_usage(model_usage: dict) -> dict[str, dict[str, dict[str, int]]]:
    """`result.modelUsage` (cumulative for the process) in the same shape as Transcripts.totals.
    It has no per-request sizes, so everything lands in the base price band."""
    out = {}
    for model, c in model_usage.items():
        if not isinstance(c, dict):
            continue
        created = _jsonl.count(c.get("cacheCreationInputTokens"))
        w1h = min(created, _jsonl.count(c.get("cacheCreationEphemeral1hInputTokens")))
        out[_jsonl.model_name(model)] = {
            "base": {
                "input": _jsonl.count(c.get("inputTokens")),
                "output": _jsonl.count(c.get("outputTokens")),
                "cache_read": _jsonl.count(c.get("cacheReadInputTokens")),
                "cache_write_5m": created - w1h,
                "cache_write_1h": w1h,
            }
        }
    return out


class Transcripts:
    def __init__(self, max_responses: int = MAX_RESPONSES) -> None:
        self.max_responses = max_responses
        # key -> (role, model, band, values)
        self.responses: dict[str, tuple[str, str, str, list[int]]] = {}
        self.overflow = False  # once full, new responses are summed without deduplication
        # Running totals, so a live report costs nothing per known response.
        self.all = _jsonl.Totals(CLASSES)
        self.roles = {"main": _jsonl.Totals(CLASSES), "subagent": _jsonl.Totals(CLASSES)}
        self.tails: dict[str, _jsonl.Tail] = {}
        self.repeats = _jsonl.Repeats()
        self.recent_tools: dict[str, list[str]] = {}
        self.malformed = 0
        self.files_over_limit = False

    # -- reading -------------------------------------------------------------------------------

    def scan(self, projects: str, to_eof: bool = False) -> None:
        """Read whatever is new under a `projects/` directory: up to a byte limit per file per pass
        (the live monitor), or every byte (the host's final accounting, `to_eof`)."""
        paths, over = _jsonl.jsonl_files(projects, MAX_FILES)
        self.files_over_limit |= over
        for path in paths:
            role = "subagent" if f"{os.sep}subagents{os.sep}" in path else "main"
            tail = self.tails.setdefault(path, _jsonl.Tail())
            while True:
                lines, dropped = tail.lines(path)
                self.malformed += dropped
                for line in lines:
                    self.feed(line, path=path, role=role, line_no=tail.line_no)
                if not to_eof or tail.at_eof:
                    break

    def feed(self, line: bytes, *, path: str, role: str, line_no: int = 0) -> None:
        ev = _jsonl.parse(line)
        if ev is None:
            self.malformed += 1
            return
        if ev.get("type") != "assistant":
            return
        msg = ev.get("message")
        if not isinstance(msg, dict):
            return
        self._tools(msg, path)
        usage = msg.get("usage")
        if not isinstance(usage, dict):
            return
        values = response_usage(usage)
        model = _jsonl.model_name(msg.get("model"))
        if model == "invalid-model" and msg.get("model") == "<synthetic>" and not any(values):
            return  # Claude Code's own placeholder messages carry no usage
        prompt = values[0] + values[2] + values[3] + values[4]
        key = ev.get("requestId") or msg.get("id")
        if not isinstance(key, str) or not key or len(key) > 200:
            key = f"{path}:{line_no}"
        prev = self.responses.get(key)
        if prev is not None:
            merged = [max(a, b) for a, b in zip(prev[3], values, strict=True)]
            prompt = merged[0] + merged[2] + merged[3] + merged[4]
            new = (prev[0], prev[1], _jsonl.band(prompt), merged)
            if new != prev:
                self._account(*prev[:3], [-v for v in prev[3]])
                self._account(*new)
                self.responses[key] = new
            return
        if len(self.responses) < self.max_responses:
            self.responses[key] = (role, model, _jsonl.band(prompt), values)
        else:
            self.overflow = True
        self._account(role, model, _jsonl.band(prompt), values)

    def _account(self, role: str, model: str, band: str, values: list[int]) -> None:
        self.all.add(model, band, values)
        self.roles[role].add(model, band, values)

    def _tools(self, msg: dict, path: str) -> None:
        content = msg.get("content")
        if not isinstance(content, list):
            return
        recent = self.recent_tools.setdefault(path, [])
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            ident = block.get("id")
            if isinstance(ident, str) and ident in recent:
                continue  # the same block written twice
            if isinstance(ident, str):
                recent.append(ident)
                del recent[:-256]
            try:
                body = json.dumps([block.get("name"), block.get("input")], sort_keys=True)
            except (TypeError, ValueError, RecursionError):
                body = repr(block.get("name"))
            self.repeats.see(path, hashlib.sha256(body.encode()).hexdigest())

    # -- results -------------------------------------------------------------------------------

    def totals(self, role: str | None = None) -> dict[str, dict[str, dict[str, int]]]:
        return (self.all if role is None else self.roles[role]).as_dict()

    def summary(self) -> dict:
        return {
            "tokens": self.totals(),
            "by_role": {"main": self.totals("main"), "subagents": self.totals("subagent")},
            "responses": len(self.responses),
            "dedup_overflow": self.overflow,
            "malformed_lines": self.malformed,
            "files_over_limit": self.files_over_limit,
            "max_repeated_tool_call": self.repeats.max,
        }
