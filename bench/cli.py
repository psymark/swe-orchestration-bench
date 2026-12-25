"""Command line: python3 -m bench <command>: doctor, arm new, fetch, image build, task tools, run,
report and selftest."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from bench import images, sandbox, watchdog
from bench.arm import find_arm, load_arm
from bench.data import load_json
from bench.errors import BenchError
from bench.task import find_task, load_task


def cmd_doctor(args: argparse.Namespace) -> int:
    from bench import doctor

    return doctor.run()


def cmd_arm_new(args: argparse.Namespace) -> int:
    from bench import arm_new

    arm = arm_new.create(args.id, args.skill, args.runner)
    print(f"wrote {arm.source}")
    print(f"invoke line: {arm.invoke}")
    print(f"try it: python3 -m bench run --arm {arm.id} --task starter/hello")
    return 0


def cmd_fetch(args: argparse.Namespace) -> int:
    from bench import fetch

    return fetch.run(args.suite, only=args.task or (), yes=args.yes)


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


def cmd_validate_task(args: argparse.Namespace) -> int:
    from bench.validate import validate

    report = validate(load_task(find_task(args.task)), tries=args.tries, keep_raw=args.keep_raw)
    print(json.dumps(report["results"]))
    print(f"report: {report['path']}")
    return 0 if all(report["results"].values()) else 1


def cmd_import_nl2repo(args: argparse.Namespace) -> int:
    from bench.importers import nl2repo_pro

    dest = nl2repo_pro.convert(
        Path(args.src),
        suite=args.suite,
        plugins=args.plugins.split(","),
        grade_timeout_s=args.grade_timeout,
        wall_minutes=args.wall_minutes,
        site_packages=args.site_packages,
        exclude=tuple(load_json(Path(args.exclude))) if args.exclude else (),
        exclude_reason=args.exclude_reason or "",
        usd_equiv=args.usd_equiv,
    )
    t = load_task(dest)
    print(f"converted {t.ref} into {dest}: {len(t.grade.fail_to_pass)} graded tests, "
          f"{len(t.grade.features)} features")  # fmt: skip
    return 0


def cmd_import_terminal_bench(args: argparse.Namespace) -> int:
    from bench.importers import terminal_bench

    dest = terminal_bench.convert(
        Path(args.src),
        suite=args.suite,
        grade_timeout_s=args.grade_timeout,
        wall_minutes=args.wall_minutes,
    )
    t = load_task(dest)
    print(f"converted {t.ref} into {dest}: {len(t.grade.fail_to_pass)} tests")
    return 0


def cmd_import_roadmap(args: argparse.Namespace) -> int:
    from bench.importers import roadmapbench

    dest = roadmapbench.convert(
        Path(args.src),
        image=args.image,
        package=args.package,
        suite=args.suite,
        grade_timeout_s=args.grade_timeout,
        file_timeout_s=args.file_timeout,
        wall_minutes=args.wall_minutes,
    )
    t = load_task(dest)
    print(f"converted {t.ref} into {dest}: {len(t.grade.features)} targets")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    from bench.trial import Trial, TrialOptions, new_run_id

    arm = load_arm(find_arm(args.arm))
    task = load_task(find_task(args.task))
    if arm.uses_codex and (why := sandbox.codex_host_problem()):
        print(f"error: arm {arm.id} uses Codex. {why}", file=sys.stderr)
        return 2
    limits: dict = {"quota_stop": args.quota_stop / 100 if args.quota_stop < 100 else None}
    if args.window_budget is not None:
        login = arm.runner == "fake" or arm.claude is not None
        if why := window_mode_problem(arm.runner, args, claude_login=login):
            print(f"error: {why}", file=sys.stderr)
            return 2
        limits |= {
            "window_budget": args.window_budget / 100,
            "window_fresh": args.window_fresh / 100,
        }
    run_id = new_run_id()
    print(
        f"run {run_id}: arm {arm.id} ({arm.runner}) on {task.ref}, {args.repetitions} "
        "repetition(s)",
        flush=True,
    )
    failures = 0
    for repetition in range(1, args.repetitions + 1):
        opts = TrialOptions(
            keep_raw=args.keep_raw,
            claude_token_file=args.claude_token_file,
            codex_master=args.codex_home / "auth.json" if args.codex_home else None,
            limits=limits,
        )
        rec = Trial(arm, task, run_id=run_id, repetition=repetition, opts=opts).run()
        g = rec.get("grade") or {}
        print(
            json.dumps(
                {k: rec.get(k) for k in ("trial_id", "exit_reason", "wall_seconds")}
                | {
                    "resolved": g.get("resolved"),
                    "tests_passed": g.get("tests_passed"),
                    "tamper_flags": rec.get("tamper_flags"),
                    "audit": (rec.get("agent") or {}).get("audit"),
                    "usd_equiv": (rec.get("usage") or {}).get("usd_equiv"),
                    "watchdog": (rec.get("watchdog") or {}).get("kill_detail") or None,
                    "error": rec.get("error"),
                    "collect_cause": rec.get("collect_cause"),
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


def window_mode_problem(
    runner: str, args: argparse.Namespace, *, claude_login: bool = True
) -> str | None:
    """Why `bench run` can't use the window mode (DESIGN §5.2) as asked, or None. Its start
    reading is a request made with the arm's Claude login, so the arm needs one."""
    if runner == "codex":
        return "the window mode reads Claude's usage windows, and a `codex` arm reports none"
    if not claude_login:
        return (
            "the window mode reads Claude's usage windows with the arm's Claude login, and this "
            "arm has none: give the `command` arm a `claude:` block"
        )
    if args.repetitions != 1:
        return (
            "the window mode runs one trial per five-hour window: use --repetitions 1 and start "
            "each run after the window resets"
        )
    if args.quota_stop < 100 and args.window_fresh + args.window_budget >= args.quota_stop:
        return (
            f"a trial that starts at a window share of {args.window_fresh}% and uses a window "
            f"budget of {args.window_budget}% meets the {args.quota_stop}% quota stop first: "
            "lower --window-budget or --window-fresh"
        )
    room = args.quota_stop - round(watchdog.SEVEN_DAY_START_MAX * 100)
    if room < 10:
        return (
            "the window mode lets a trial start with the seven-day usage window "
            f"{watchdog.SEVEN_DAY_START_MAX:.0%} used, which leaves {max(room, 0)}% of it before "
            f"the {args.quota_stop}% quota stop: keep --quota-stop at 90 or above"
        )
    return None


def cmd_report(args: argparse.Namespace) -> int:
    from bench import report
    from bench.report.summary import Options

    built = report.build(
        args.runs,
        results_root=args.results or report.RESULTS_DIR,
        validation=args.validation or report.VALIDATION_DIR,
        out=args.out,
        opts=Options(draws=args.bootstrap, seed=args.seed, baseline=args.baseline),
        timelines=not args.no_timelines,
    )
    for problem in built.problems:
        print(f"skipped: {problem}", file=sys.stderr)
    for a in built.summary["arms"]:
        print(
            f"{a['arm']}: {a['scored']}/{a['trials']} scored, resolved {a['resolved']}, "
            f"quota stops {a['quota_stops']}, spend ${a['spend']:.2f}"
        )
    if built.redactions:
        print(f"redacted {built.redactions} secret-shaped string(s) from the page")
    print(f"report: {built.path}")
    return 0


def cmd_selftest(args: argparse.Namespace) -> int:
    from bench.selftest import run_selftest

    return run_selftest(args.only)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="bench", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    doc = sub.add_parser(
        "doctor", help="check Docker and the logins, and say how to fix what's missing"
    )
    doc.set_defaults(fn=cmd_doctor)
    arm = sub.add_parser("arm", help="arm utilities")
    arm_sub = arm.add_subparsers(dest="arm_cmd", required=True)
    an = arm_sub.add_parser("new", help="write local/arms/<id>.yaml for a skill, for you to edit")
    an.add_argument("id", help="the new arm's id")
    an.add_argument("--skill", type=Path, required=True, help="the skill's directory")
    an.add_argument(
        "--runner",
        choices=["claude-code", "codex"],
        default="claude-code",
        help="the CLI that runs the workflow (default claude-code)",
    )
    an.set_defaults(fn=cmd_arm_new)
    ft = sub.add_parser(
        "fetch", help="download a suite's pinned tasks and convert them into local/tasks/"
    )
    ft.add_argument("suite", help="a manifest in tasks/, such as starter")
    ft.add_argument(
        "--task", action="append", metavar="SUITE/ID", help="only this task (can be repeated)"
    )
    ft.add_argument("--yes", action="store_true", help="don't ask before a large download")
    ft.set_defaults(fn=cmd_fetch)
    img = sub.add_parser("image", help="build the base image")
    img_sub = img.add_subparsers(dest="image_cmd", required=True)
    img_sub.add_parser("build").set_defaults(fn=cmd_image_build)
    task = sub.add_parser("task", help="task utilities")
    task_sub = task.add_subparsers(dest="task_cmd", required=True)
    tc = task_sub.add_parser("check", help="validate a task directory and print its repo hash")
    tc.add_argument("task")
    tc.set_defaults(fn=cmd_task_check)
    tv = task_sub.add_parser(
        "validate",
        help="validation with Docker (no model calls): the reference solution passes, the "
        "untouched repository fails, and results don't change between tries",
    )
    tv.add_argument("task")
    tv.add_argument(
        "--tries", type=int, default=2, help="how many times to grade the reference solution"
    )
    tv.add_argument("--keep-raw", action="store_true")
    tv.set_defaults(fn=cmd_validate_task)
    ti = task_sub.add_parser("import-nl2repo", help="hand-convert one extracted NL2Repo-Pro task")
    ti.add_argument("src", help="the extracted task directory (holds task.toml)")
    ti.add_argument("--suite", default="nl2repo")
    ti.add_argument("--plugins", required=True, help="pytest plugin modules the image ships")
    ti.add_argument("--grade-timeout", type=int, default=3600)
    ti.add_argument("--wall-minutes", type=int, default=240)
    ti.add_argument(
        "--site-packages",
        default="lib/python3.13/site-packages",
        help="the image venv's site-packages, relative to its prefix",
    )
    ti.add_argument("--exclude", help="a JSON list of graded test ids not to run or grade")
    ti.add_argument("--exclude-reason", help="why: recorded in task.yaml")
    ti.add_argument(
        "--usd-equiv", type=float, help="the task's dollar limit (default: the watchdog's)"
    )
    ti.set_defaults(fn=cmd_import_nl2repo)
    tr = task_sub.add_parser("import-roadmap", help="hand-convert one RoadmapBench task")
    tr.add_argument("src", help="the task directory (holds task.toml)")
    tr.add_argument("--image", required=True, help="the task's image, pinned by digest")
    tr.add_argument("--package", help="for a Python task: the top-level package the tests import")
    tr.add_argument("--suite", default="roadmap")
    tr.add_argument("--grade-timeout", type=int, default=1800)
    tr.add_argument("--file-timeout", type=int, default=600)
    tr.add_argument("--wall-minutes", type=int, default=240)
    tr.set_defaults(fn=cmd_import_roadmap)
    tt = task_sub.add_parser(
        "import-terminal-bench", help="hand-convert one small Terminal-Bench 2.1 Python task"
    )
    tt.add_argument("src", help="the task directory (holds task.toml)")
    tt.add_argument("--suite", default="terminal-bench")
    tt.add_argument("--grade-timeout", type=int, default=300)
    tt.add_argument("--wall-minutes", type=int, default=30)
    tt.set_defaults(fn=cmd_import_terminal_bench)
    run = sub.add_parser("run", help="run trials of one arm on one task")
    run.add_argument("--arm", required=True, help="arm id or path")
    run.add_argument("--task", required=True, help="<suite>/<id> or a task directory")
    run.add_argument(
        "--repetitions", type=int, default=1, help="trials of the arm on the task (default 1)"
    )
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
    run.add_argument(
        "--quota-stop",
        type=int,
        choices=range(1, 101),
        default=90,
        metavar="PERCENT",
        help="stop a trial, unscored, when a Claude usage window reaches this percent "
        "(default 90; 100 turns the stop off)",
    )
    run.add_argument(
        "--window-budget",
        type=int,
        choices=range(1, 100),
        metavar="PERCENT",
        help="the window mode's window budget: kill the trial (exit reason `window_budget`), "
        "scored, once it has used this percent of the five-hour usage window (for example 70; "
        "default off)",
    )
    run.add_argument(
        "--window-fresh",
        type=int,
        choices=range(0, 100),
        default=10,
        metavar="PERCENT",
        help="in the window mode, quota-stop the trial at once, unscored, if the five-hour "
        "usage window is more than this percent used at its first reading (default 10; the "
        f"seven-day window may be at most {watchdog.SEVEN_DAY_START_MAX:.0%}% used)",
    )
    run.set_defaults(fn=cmd_run)
    rp = sub.add_parser("report", help="write an HTML report from trial records (no Docker)")
    rp.add_argument(
        "runs", nargs="*", help="run ids (default: every run but selftest-*, validate-*)"
    )
    rp.add_argument("--results", type=Path, help="the results directory (default: results/)")
    rp.add_argument(
        "--validation",
        type=Path,
        help="validation reports, for the reference solution's lint bars "
        "(default: local/validation/)",
    )
    rp.add_argument(
        "--out", type=Path, help="the report file (default: results/report-<time>.html)"
    )
    rp.add_argument(
        "--baseline",
        help="the arm the headline compares the others with (default: a built-in arm that "
        "ran, else the cheapest arm on the frontier)",
    )
    rp.add_argument("--bootstrap", type=int, default=2000, help="bootstrap draws (default 2000)")
    rp.add_argument("--seed", type=int, default=20261213, help="bootstrap seed")
    rp.add_argument(
        "--no-timelines", action="store_true", help="skip reading transcripts for Gantt charts"
    )
    rp.set_defaults(fn=cmd_report)
    st = sub.add_parser("selftest", help="prove the sandbox holds (no credentials, no model calls)")
    st.add_argument(
        "--only",
        choices=[
            "attacks",
            "preflight",
            "harness",
            "python",
            "go",
            "lint",
            "images",
            "watchdog",
            "codex",
            "report",
        ],
    )
    st.set_defaults(fn=cmd_selftest)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except BenchError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
