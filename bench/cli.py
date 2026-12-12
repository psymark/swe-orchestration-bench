"""Command line: python3 -m bench <command>. M1 ships image build, task check, run and selftest."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from bench import images, sandbox
from bench.arm import find_arm, load_arm
from bench.errors import BenchError
from bench.task import find_task, load_task


def cmd_image_build(args: argparse.Namespace) -> int:
    print(f"building {images.base_tag()} from images/base/Dockerfile …", flush=True)
    print(images.build_base())
    return 0


def cmd_task_check(args: argparse.Namespace) -> int:
    t = load_task(find_task(args.task))
    print(f"repo/ hash: {t.base_sha256}")
    print(
        f"ok: {t.ref} tier {t.tier}, image {t.image}, {len(t.grade.fail_to_pass)} fail-to-pass "
        f"selector(s)"
    )
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    from bench.trial import Trial, TrialOptions, new_run_id

    arm = load_arm(find_arm(args.arm))
    task = load_task(find_task(args.task))
    if arm.uses_codex and (why := sandbox.codex_host_problem()):
        print(f"error: arm {arm.id} uses Codex. {why}", file=sys.stderr)
        return 2
    run_id = new_run_id()
    print(
        f"run {run_id}: arm {arm.id} ({arm.runner}) on {task.ref}, {args.reps} rep(s)", flush=True
    )
    failures = 0
    for rep in range(1, args.reps + 1):
        opts = TrialOptions(
            keep_raw=args.keep_raw,
            claude_token_file=args.claude_token_file,
            codex_master=args.codex_home / "auth.json" if args.codex_home else None,
        )
        rec = Trial(arm, task, run_id=run_id, rep=rep, opts=opts).run()
        g = rec.get("grade") or {}
        print(
            json.dumps(
                {k: rec.get(k) for k in ("trial_id", "exit_reason", "wall_seconds")}
                | {
                    "resolved": g.get("resolved"),
                    "partial": g.get("partial"),
                    "tamper_flags": rec.get("tamper_flags"),
                    "audit": (rec.get("agent") or {}).get("audit"),
                    "usd_equiv": (rec.get("usage") or {}).get("usd_equiv"),
                    "watchdog": (rec.get("watchdog") or {}).get("kill_detail") or None,
                    "error": rec.get("error"),
                    "results": rec.get("results_dir"),
                }
            ),
            flush=True,
        )
        failures += rec.get("exit_reason") in (
            "setup_error",
            "harness_error",
            "audit_failed",
            "collect_error",
            "watchdog_error",
        )
    return 1 if failures else 0


def cmd_selftest(args: argparse.Namespace) -> int:
    from bench.selftest import run_selftest

    return run_selftest(args.only)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="bench", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    img = sub.add_parser("image", help="build the base image")
    img_sub = img.add_subparsers(dest="image_cmd", required=True)
    img_sub.add_parser("build").set_defaults(fn=cmd_image_build)
    task = sub.add_parser("task", help="task utilities")
    task_sub = task.add_subparsers(dest="task_cmd", required=True)
    tc = task_sub.add_parser("check", help="validate a task directory and print its repo hash")
    tc.add_argument("task")
    tc.set_defaults(fn=cmd_task_check)
    run = sub.add_parser("run", help="run trials of one arm on one task")
    run.add_argument("--arm", required=True, help="arm id or path")
    run.add_argument("--task", required=True, help="<suite>/<id> or a task directory")
    run.add_argument("--reps", type=int, default=1)
    run.add_argument(
        "--claude-token-file",
        type=Path,
        help="Claude setup-token file (default: local/secrets/claude-oauth-token)",
    )
    run.add_argument(
        "--codex-home",
        type=Path,
        help="the Codex bench login's directory (default: local/secrets/codex-home)",
    )
    run.add_argument(
        "--keep-raw",
        action="store_true",
        help="keep unredacted outputs in local/trials/ (they may contain secrets)",
    )
    run.set_defaults(fn=cmd_run)
    st = sub.add_parser("selftest", help="prove the sandbox holds (no credentials, no model calls)")
    st.add_argument(
        "--only", choices=["attacks", "preflight", "harness", "lint", "watchdog", "codex"]
    )
    st.set_defaults(fn=cmd_selftest)
    args = ap.parse_args(argv)
    try:
        return args.fn(args)
    except BenchError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
