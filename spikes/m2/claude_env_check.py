"""M2 environment check (DESIGN §13.3): which of the init event's skills, plugins and agents ship
with the CLI, and which come from the account.

Runs the image's real `claude -p` through the `command` runner with a fake OAuth token, behind the
deny-all proxy a command arm gets when it declares no CLI. No account data can arrive and no
model call can succeed, so it spends no quota. With the trials.jsonl of a real run as argument,
prints what that run had beyond this one.

Usage, from the repo root: python3 spikes/m2/claude_env_check.py [results/<run>/trials.jsonl]
"""

import json
import secrets
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from bench.arm import Arm  # noqa: E402
from bench.task import load_task  # noqa: E402
from bench.trial import Trial, TrialOptions, new_run_id  # noqa: E402

FAKE = "sk-ant-oat01-" + secrets.token_urlsafe(48)  # well-formed, unknown to any server


def main() -> None:
    root = Path(__file__).resolve().parents[2]
    arm = Arm(
        id="m2-env-check",
        runner="command",
        source=Path(__file__),
        command=(
            "env",
            f"CLAUDE_CODE_OAUTH_TOKEN={FAKE}",
            "claude",
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--model",
            "claude-haiku-5-5",
            "--permission-mode",
            "bypassPermissions",
        ),
    )
    task = load_task(root / "tasks" / "starter" / "hello")
    opts = TrialOptions(
        keep_raw=True,
        run_grade=False,
        extra_secrets=[FAKE],
        limits={"wall_s": 300.0, "stall_s": 240.0},
    )
    t = Trial(arm, task, run_id="m2-env-check-" + new_run_id(), opts=opts)
    rec = t.run()
    try:
        init = (rec.get("agent") or {}).get("init") or {}
        out = {
            "exit_reason": rec.get("exit_reason"),
            "claude_code_version": init.get("claude_code_version"),
            "skills": sorted(init.get("skills") or []),
            "plugins": sorted(init.get("plugins") or []),
            "agents": sorted(init.get("agents") or []),
            "mcp_servers": init.get("mcp_servers"),
            "fetched_settings": (rec.get("collect") or {}).get("claude_fetched_settings_sha256"),
            "egress_denied": sorted({d["host"] for d in rec.get("egress", {}).get("denied", [])}),
            "egress_allowed": rec.get("egress", {}).get("allowed"),
            "usd_equiv": (rec.get("usage") or {}).get("usd_equiv"),
            "results": rec.get("results_dir"),
        }
        print(json.dumps(out, indent=1))
        if len(sys.argv) > 1:
            real = {}
            for line in Path(sys.argv[1]).read_text().splitlines():
                real = (json.loads(line).get("agent") or {}).get("init") or real
            for key in ("skills", "plugins", "agents"):
                have = set(out[key])
                theirs = set(real.get(key) or [])
                print(
                    f"{key}: {len(have & theirs)} in both; "
                    f"{len(theirs - have)} only with the account; {len(have - theirs)} only here"
                )
                print(f"  only with the account: {sorted(theirs - have)}")
    finally:
        shutil.rmtree(t.raw, ignore_errors=True)


if __name__ == "__main__":
    main()
