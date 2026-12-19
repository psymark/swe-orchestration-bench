"""Start the agent CLI for one trial (DESIGN §6 step 2). stdout and stderr go to the harness.

Usage: agent_entry.py <runner>. Reads the prompt from /work/.bench/prompt.md on stdin.
The `command` runner runs the arm's argv from /work/.bench/command.json, also with the prompt on
stdin and its path in BENCH_PROMPT_FILE.
"""

import json
import os
import sys

PROMPT = "/work/.bench/prompt.md"
COMMAND = "/work/.bench/command.json"
# Claude Code tools no Claude arm gets (DESIGN §2). A trial is headless: nobody answers a
# question, and a timer or schedule longer than the stall limit leaves the CLI idle, which the
# watchdog can't tell from a hang. A 25-minute ScheduleWakeup did that in M5's first calibration
# trial, and the trial was killed as a stall (§13.7). bench/runners/claude_code.py keeps a copy.
CLAUDE_DISALLOWED_TOOLS = (
    "AskUserQuestion",
    "ScheduleWakeup",
    "CronCreate",
    "CronDelete",
    "CronList",
    "RemoteTrigger",
)
# Claude Code's environment for every arm (DESIGN §2). By default the CLI stops a background
# subagent that is still working 10 minutes after the main agent's last turn and exits 0, so the
# trial ends `completed` with that work lost (§13.7). 0 turns the cutoff off: the CLI waits for
# its subagents, and the watchdog's limits still bound the trial (§7).
CLAUDE_ENV = {"CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS": "0"}


def command_argv() -> list[str]:
    with open(COMMAND, "rb") as f:
        argv = json.loads(f.read(1 << 16))
    if not argv or not all(isinstance(a, str) and a and "\0" not in a for a in argv):
        sys.exit("command.json must be a non-empty list of strings")
    return argv


def main() -> None:
    runner = sys.argv[1]
    os.chdir("/work/repo")
    # Every runner, so the Claude Code a `command` arm starts inherits it too.
    os.environ.update(CLAUDE_ENV)
    if runner == "claude-code":
        argv = [
            "claude",
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--permission-mode",
            "bypassPermissions",
            "--disallowedTools",
            ",".join(CLAUDE_DISALLOWED_TOOLS),
            "--model",
            os.environ["BENCH_MODEL"],
        ]
        if os.environ.get("BENCH_EFFORT"):
            argv += ["--effort", os.environ["BENCH_EFFORT"]]
    elif runner == "fake":
        argv = ["python3", "-I", "/bench/fake_agent.py", "/work/.bench/fake.json"]
    elif runner == "codex":
        argv = ["codex", "exec", "--json", "-s", "workspace-write"]
        argv += ["-m", os.environ["BENCH_CODEX_MODEL"]]
        if os.environ.get("BENCH_CODEX_EFFORT"):
            argv += ["-c", f'model_reasoning_effort="{os.environ["BENCH_CODEX_EFFORT"]}"']
        argv.append("-")  # the prompt, from stdin
    elif runner == "command":
        argv = command_argv()
        os.environ["BENCH_PROMPT_FILE"] = PROMPT
    else:
        sys.exit(f"unknown runner {runner}")
    fd = os.open(PROMPT, os.O_RDONLY)
    os.dup2(fd, 0)
    os.close(fd)
    os.execvp(argv[0], argv)  # noqa: S606 - the runner's argv, run as the agent


if __name__ == "__main__":
    main()
