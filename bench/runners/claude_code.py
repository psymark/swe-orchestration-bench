"""The `claude-code` runner: `claude -p` headless on a subscription token (DESIGN §2, §5.1)."""

from __future__ import annotations

import io
import json
import math
import os
import stat
from pathlib import Path
from typing import BinaryIO

from bench.arm import Arm
from bench.errors import BenchError
from bench.paths import REPO_ROOT
from bench.runners import codex
from bench.runners.base import RunnerSpec

TOKEN_FILE = REPO_ROOT / "local" / "secrets" / "claude-oauth-token"
TOKEN_PREFIX = "sk-ant-oat01-"  # noqa: S105 - a public prefix, not a secret
ALLOWLIST = ["api.anthropic.com"]


def read_token(path: Path = TOKEN_FILE) -> str:
    """The `claude setup-token` token. Refused unless mode 0600 and the right prefix (§5.1)."""
    if not path.is_file():
        raise BenchError(
            f"no Claude token at {path}: run `claude setup-token` and save it there (mode 600)"
        )
    st = path.stat()
    if stat.S_IMODE(st.st_mode) != 0o600 or st.st_uid != os.getuid():
        raise BenchError(f"{path} must be owned by you with mode 600 (chmod 600 {path})")
    tok = path.read_text().strip()
    if not tok.startswith(TOKEN_PREFIX) or any(c.isspace() for c in tok):
        raise BenchError(f"{path} does not hold a `claude setup-token` OAuth token")
    return tok


def spec(arm: Arm, token_file: Path | None = None, codex_master: Path | None = None) -> RunnerSpec:
    if arm.claude is None:
        raise BenchError(f"arm {arm.id} has no claude model")
    tok = read_token(token_file or TOKEN_FILE)
    env = {
        "BENCH_RUNNER": "claude-code",
        "CLAUDE_CODE_OAUTH_TOKEN": tok,
        "BENCH_MODEL": arm.claude.model,
    }
    if arm.claude.effort:
        env["BENCH_EFFORT"] = arm.claude.effort
    s = RunnerSpec(
        allowlist=list(ALLOWLIST),
        env=env,
        secrets=[tok],
        preflight=["env", "claude"],
        seed_claude=dict(arm.install.items()),
    )
    if arm.uses_codex:  # an orchestrator that launches Codex workers (DESIGN §2)
        codex.add_login(s, codex_master)
    return s


MAX_EVENT_BYTES = 4 << 20
# The agent can write lines into the CLI's stdout, so every number is untrusted: bounded so
# that no later float conversion or formatting can overflow.
MAX_NUMBER = 1 << 53
TOKEN_FIELDS = (
    "inputTokens",
    "outputTokens",
    "cacheReadInputTokens",
    "cacheCreationInputTokens",
    "cacheCreationEphemeral5mInputTokens",
    "cacheCreationEphemeral1hInputTokens",
)


# The tools bench/container/agent_entry.py disallows for every Claude arm (DESIGN §2). That
# script runs alone in the container, so it keeps its own copy; a unit test keeps them equal.
DISALLOWED_TOOLS = frozenset(
    ("AskUserQuestion", "ScheduleWakeup", "CronCreate", "CronDelete", "CronList", "RemoteTrigger")
)


def _field(obj: dict, key: str, expected: type):
    value = obj.get(key)
    if value is not None and not isinstance(value, expected):
        raise ValueError(key)
    return value


def _number(value, *, integer: bool = False):
    if value is None:
        return None
    if type(value) is int or (not integer and type(value) is float and math.isfinite(value)):
        if 0 <= value < MAX_NUMBER:
            return value
    raise ValueError("invalid usage value")


def _init(ev: dict) -> dict:
    info = {k: _field(ev, k, str) for k in ("claude_code_version", "model", "permissionMode")}
    # `tools` shows which tools the agent was offered, so a disallowed one shows if it slips back.
    for key in ("skills", "agents", "tools"):
        info[key] = _field(ev, key, list)
        if not all(isinstance(v, str) for v in info[key] or []):
            raise ValueError(key)
    plugins = _field(ev, "plugins", list) or []
    if not all(isinstance(p, dict) and isinstance(p.get("name"), str) for p in plugins):
        raise ValueError("plugins")
    info["plugins"] = [p["name"] for p in plugins]
    servers = _field(ev, "mcp_servers", list)
    if servers is not None:
        if not all(isinstance(server, dict) for server in servers):
            raise ValueError("mcp_servers")
        servers = [{k: _field(server, k, str) for k in ("name", "status")} for server in servers]
    info["mcp_servers"] = servers
    return info


def _rate_limit(ev: dict) -> dict:
    info = ev.get("rate_limit_info", ev)
    if not isinstance(info, dict):
        raise ValueError("rate_limit_info")
    windows = _field(info, "unifiedWindows", dict) or {}
    if not all(isinstance(w, dict) for w in windows.values()):
        raise ValueError("unifiedWindows")
    return {
        "isUsingOverage": _field(info, "isUsingOverage", bool),
        "overageStatus": _field(info, "overageStatus", str),
        "overageDisabledReason": _field(info, "overageDisabledReason", str),
        "utilization": {k: _number(w.get("utilization")) for k, w in windows.items()},
        "resets_at": {k: _as_given(w.get("resetsAt")) for k, w in windows.items()},
        "status": {k: _as_given(w.get("status")) for k, w in windows.items()},
    }


def _as_given(value):
    """A window's reset time (epoch seconds in 2.1.340) or status, kept so a reset or warning
    during the trial is visible. An unexpected value is dropped rather than failing the audit."""
    if type(value) in (int, float) and 0 <= value < MAX_NUMBER:  # also rules out nan and inf
        return value
    if isinstance(value, str) and len(value) <= 64 and value.isprintable():
        return value
    return None


def rate_reading(line: bytes) -> dict | None:
    """One stream line's usage reading, if it is a well-formed `rate_limit_event`: what the
    watchdog's quota stop reads live (DESIGN §5.2)."""
    if b'"rate_limit_event"' not in line or len(line) > MAX_EVENT_BYTES:
        return None
    try:
        ev = json.loads(line)
        if isinstance(ev, dict) and ev.get("type") == "rate_limit_event":
            return _rate_limit(ev)
    except (ValueError, RecursionError, ArithmeticError):
        pass
    return None


def final_reply(line: bytes) -> bool:
    """Whether one stream line is a well-formed `result` event, which the CLI writes when a turn
    ends: what the watchdog's finish rule reads live (DESIGN §7). The agent can forge one, so the
    rule gives it nothing it can't already have (§7)."""
    if b'"result"' not in line or len(line) > MAX_EVENT_BYTES:
        return False
    try:
        ev = json.loads(line)
    except (ValueError, RecursionError):
        return False
    return isinstance(ev, dict) and ev.get("type") == "result"


def _result(ev: dict) -> dict:
    usage = _field(ev, "modelUsage", dict)
    tokens = None
    if usage:
        by_model = {}
        for model, counts in usage.items():
            if not isinstance(counts, dict):
                raise ValueError("model usage")
            by_model[model] = {k: _number(counts.get(k), integer=True) for k in TOKEN_FIELDS}
            by_model[model]["costUSD"] = _number(counts.get("costUSD"))
        if any(counts[k] is not None for counts in by_model.values() for k in TOKEN_FIELDS):
            tokens = {"by_model": by_model, "source": "result.modelUsage"}
    return {
        "final_message": _field(ev, "result", str),
        "is_error": _field(ev, "is_error", bool),
        "duration_ms": _number(ev.get("duration_ms"), integer=True),
        "total_cost_usd_equiv": _number(ev.get("total_cost_usd")),
        "tokens": tokens,
    }


def summarize(stdout: bytes | BinaryIO, *, strict: bool = True) -> dict:
    """Audit every event. Retain only the first init, the first and latest rate, and the latest
    result. The first and latest rate readings bracket the trial's window share (DESIGN §5.2).

    Not strict (the command runner): output that isn't a stream event is the command's own and
    is skipped, and no init event is required. Stream events that are present are still audited."""
    stream = io.BytesIO(stdout) if isinstance(stdout, bytes) else stdout
    inits = results = malformed = rates = 0
    init_info: dict = {}
    last = _result({})
    rate = rate_first = None
    problems: set[str] = set()
    while line := stream.readline(MAX_EVENT_BYTES + 1):
        if len(line) > MAX_EVENT_BYTES:
            malformed += strict
            while line and not line.endswith(b"\n"):
                line = stream.readline(MAX_EVENT_BYTES)
            continue
        try:
            try:
                ev = json.loads(line)
            except (ValueError, RecursionError):
                if strict:
                    raise
                continue
            if not isinstance(ev, dict) or not isinstance(ev.get("type"), str):
                if strict:
                    raise ValueError("missing event type")
                continue
            if ev["type"] == "system" and _field(ev, "subtype", str) == "init":
                info = _init(ev)
                if _field(ev, "apiKeySource", str) != "none":
                    problems.add("init event without apiKeySource=none")
                offered = sorted(DISALLOWED_TOOLS.intersection(info["tools"] or ()))
                if offered and strict:
                    # The CLI ignored --disallowedTools, so the trial didn't run the frozen setup.
                    problems.add(f"init event offers disallowed tools: {', '.join(offered)}")
                inits += 1
                if inits == 1:
                    init_info = info
            elif ev["type"] == "rate_limit_event":
                rate = _rate_limit(ev)
                rates += 1
                if rate_first is None:
                    rate_first = rate
                if rate["isUsingOverage"] is not False:
                    problems.add("rate_limit_event without isUsingOverage=false")
            elif ev["type"] == "result":
                result = _result(ev)
                # modelUsage is cumulative. Preserve the last known total when a later
                # message has no usage, and never manufacture a zero for an interrupted run.
                if result["tokens"] is None:
                    result["tokens"] = last["tokens"]
                last = result
                results += 1
        except (ValueError, RecursionError, ArithmeticError):
            malformed += 1
    if inits == 0 and strict:
        problems.add("no init event")
    if malformed:
        problems.add(f"{malformed} malformed stream line(s)")
    return {
        **last,
        "num_results": results,
        "num_init": inits,
        "num_rate_events": rates,
        "usage_windows_first": rate_first,
        "usage_windows": rate,
        "init": init_info,
        "audit": {"ok": not problems, "problems": sorted(problems), "unparseable_lines": malformed},
    }
