"""The `codex` runner (DESIGN §2, §5.1): `codex exec` alone, on the user's ChatGPT subscription.

`add_login` gives any arm that uses Codex (this runner, or a `codex:` block on another runner)
the bench login: a copy of the dedicated `auth.json`, a `config.toml` that forces ChatGPT login,
`chatgpt.com` and only that on the allowlist, and the login and sandbox preflights. Tokens are
counted from the rollouts (bench/usage/codex.py), never from `exec --json`, whose usage is
thread-cumulative.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import BinaryIO

from bench import codex_auth
from bench.arm import Arm
from bench.errors import BenchError
from bench.runners.base import RunnerSpec

ALLOWLIST = ["chatgpt.com"]
MAX_EVENT_BYTES = 4 << 20


def add_login(spec: RunnerSpec, master: Path | None = None) -> None:
    master = master or codex_auth.MASTER
    raw, doc = codex_auth.load_master(master)
    spec.codex_files = {"auth.json": raw, "config.toml": codex_auth.CONFIG_TOML.encode()}
    spec.codex_master = master
    spec.secrets += codex_auth.secrets(doc)
    spec.allowlist += [h for h in ALLOWLIST if h not in spec.allowlist]
    for check in ("codex", "codex-sandbox"):
        if check not in spec.preflight:
            spec.preflight.append(check)


def spec(arm: Arm, master: Path | None = None) -> RunnerSpec:
    if arm.codex is None:
        raise BenchError(f"arm {arm.id} has no codex model")
    env = {"BENCH_RUNNER": "codex", "BENCH_CODEX_MODEL": arm.codex.model}
    if arm.codex.effort:
        env["BENCH_CODEX_EFFORT"] = arm.codex.effort
    s = RunnerSpec(allowlist=[], env=env, preflight=["env"], seed_codex=dict(arm.install.items()))
    add_login(s, master)
    return s


def summarize(stdout: bytes | BinaryIO) -> dict:
    """The `codex exec --json` stream: the final message, the thread's last reported usage and
    any errors. Billing evidence comes from the rollouts, so a malformed line is recorded, not
    fatal."""
    stream = io.BytesIO(stdout) if isinstance(stdout, bytes) else stdout
    final, usage, errors, malformed, threads = None, None, 0, 0, set()
    while line := stream.readline(MAX_EVENT_BYTES + 1):
        if len(line) > MAX_EVENT_BYTES:
            malformed += 1
            while line and not line.endswith(b"\n"):
                line = stream.readline(MAX_EVENT_BYTES)
            continue
        try:
            ev = json.loads(line)
        except (ValueError, RecursionError):
            malformed += 1
            continue
        if not isinstance(ev, dict):
            malformed += 1
            continue
        kind = ev.get("type")
        if kind == "thread.started" and isinstance(ev.get("thread_id"), str):
            threads.add(ev["thread_id"][:80])
        elif kind == "item.completed" and isinstance(ev.get("item"), dict):
            item = ev["item"]
            if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                final = item["text"][:20000]
        elif kind == "turn.completed" and isinstance(ev.get("usage"), dict):
            usage = {
                k: v
                for k, v in ev["usage"].items()
                if isinstance(k, str) and type(v) is int and v >= 0
            }
        elif kind in ("turn.failed", "error"):
            errors += 1
    return {
        "final_message": final,
        "thread_usage": usage,  # thread-cumulative, for reference only (DESIGN §8)
        "tokens": None,  # counted from the rollouts
        "threads": len(threads),
        "errors": errors,
        "audit": {"ok": True, "problems": [], "unparseable_lines": malformed},
    }
