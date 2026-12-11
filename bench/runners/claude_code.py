"""The `claude-code` runner: `claude -p` headless on a subscription token (DESIGN §2, §5.1)."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

from bench.arm import Arm
from bench.errors import BenchError
from bench.paths import REPO_ROOT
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


def spec(arm: Arm, token_file: Path | None = None) -> RunnerSpec:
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
    return RunnerSpec(
        allowlist=list(ALLOWLIST),
        env=env,
        secrets=[tok],
        preflight=["env", "claude", "codex-sandbox"] if arm.uses_codex else ["env", "claude"],
        seed_claude=dict(arm.install.items()),
    )


def summarize(stdout: bytes) -> dict:
    """Audit the stream (§5.1) and take the CLI's own token totals (§8).

    The run ends when the process exits; the final answer is the last `result` event (§6)."""
    inits, results, overage, problems = 0, [], [], []
    init_info: dict = {}
    for line in stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        t = ev.get("type")
        if t == "system" and ev.get("subtype") == "init":
            inits += 1
            if not init_info:
                # What the fresh config dir actually loaded (DESIGN §4 "Agent config").
                init_info = {
                    "claude_code_version": ev.get("claude_code_version"),
                    "model": ev.get("model"),
                    "permissionMode": ev.get("permissionMode"),
                    "skills": ev.get("skills"),
                    "agents": ev.get("agents"),
                    "plugins": [
                        p.get("name") for p in ev.get("plugins") or [] if isinstance(p, dict)
                    ],
                    "mcp_servers": ev.get("mcp_servers"),
                }
            if ev.get("apiKeySource") != "none":
                problems.append(f"init event with apiKeySource={ev.get('apiKeySource')!r}")
        elif t == "rate_limit_event":
            info = ev.get("rate_limit_info") or ev
            using = info.get("isUsingOverage")
            windows = {
                k: (w or {}).get("utilization")
                for k, w in (info.get("unifiedWindows") or {}).items()
            }
            overage.append(
                {
                    "isUsingOverage": using,
                    "overageStatus": info.get("overageStatus"),
                    "overageDisabledReason": info.get("overageDisabledReason"),
                    "utilization": windows,
                }
            )
            if using is not False:
                problems.append(f"rate_limit_event with isUsingOverage={using!r}")
        elif t == "result":
            results.append(ev)
    if inits == 0:
        problems.append("no init event")
    last = results[-1] if results else {}
    tokens = None
    mu = last.get("modelUsage")
    if isinstance(mu, dict):
        tokens = {"by_model": {}, "source": "result.modelUsage"}
        for model, u in mu.items():
            if isinstance(u, dict):
                tokens["by_model"][model] = {
                    k: u.get(k)
                    for k in (
                        "inputTokens",
                        "outputTokens",
                        "cacheReadInputTokens",
                        "cacheCreationInputTokens",
                        "cacheCreationEphemeral5mInputTokens",
                        "cacheCreationEphemeral1hInputTokens",
                        "costUSD",
                    )
                }
    return {
        "final_message": last.get("result"),
        "is_error": last.get("is_error"),
        "num_results": len(results),
        "num_init": inits,
        "duration_ms": last.get("duration_ms"),
        "total_cost_usd_equiv": last.get("total_cost_usd"),
        "tokens": tokens,
        "rate_limit": overage[-1] if overage else None,
        "init": init_info,
        "audit": {"ok": not problems, "problems": problems},
    }
