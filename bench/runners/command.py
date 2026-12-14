"""The `command` runner: any CLI (DESIGN §2). The escape hatch for orchestrators that aren't
Claude Code or Codex.

The arm's argument list runs in /work/repo with the prompt on stdin. It gets credentials only for
the tools the arm declares: `claude:` adds the Claude token, its preflight and `api.anthropic.com`
to the egress allowlist, and `codex:` the Codex bench login and `chatgpt.com`
(bench/runners/codex.py). An arm that declares nothing gets a deny-all proxy. Tokens are counted
from the transcripts and rollouts the CLIs write under /work/home, so they are measured the same
way as for every other runner. The command's stdout is its own format: any Claude stream events
in it are audited, but nothing there is required.
"""

from __future__ import annotations

from pathlib import Path
from typing import BinaryIO

from bench.arm import Arm
from bench.runners import claude_code, codex
from bench.runners.base import RunnerSpec


def spec(arm: Arm, token_file: Path | None = None, codex_master: Path | None = None) -> RunnerSpec:
    env = {"BENCH_RUNNER": "command"}
    secrets: list[str] = []
    allow: list[str] = []
    preflight = ["env"]
    if arm.claude is not None:
        tok = claude_code.read_token(token_file or claude_code.TOKEN_FILE)
        env |= {"CLAUDE_CODE_OAUTH_TOKEN": tok, "BENCH_MODEL": arm.claude.model}
        if arm.claude.effort:
            env["BENCH_EFFORT"] = arm.claude.effort
        secrets.append(tok)
        allow += claude_code.ALLOWLIST
        preflight.append("claude")
    s = RunnerSpec(
        allowlist=allow,
        env=env,
        secrets=secrets,
        preflight=preflight,
        seed_claude=dict(arm.install.items()),
        command=arm.command,
    )
    if arm.uses_codex:
        codex.add_login(s, codex_master)
    return s


def summarize(stdout: bytes | BinaryIO) -> dict:
    summary = claude_code.summarize(stdout, strict=False)
    summary["audit"]["stream"] = "optional (command runner)"
    # Say so when the §5.1 checks had nothing to read, rather than passing silently.
    summary["audit"]["overage_checked"] = summary["usage_windows"] is not None
    summary["audit"]["api_key_source_checked"] = summary["num_init"] > 0
    return summary
