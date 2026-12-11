"""Start the agent CLI for one trial (DESIGN §6 step 2). stdout and stderr go to the harness.

Usage: agent_entry.py <runner>. Reads the prompt from /work/.bench/prompt.md on stdin.
"""

import os
import sys

PROMPT = "/work/.bench/prompt.md"


def main() -> None:
    runner = sys.argv[1]
    os.chdir("/work/repo")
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
            "AskUserQuestion",
            "--model",
            os.environ["BENCH_MODEL"],
        ]
        if os.environ.get("BENCH_EFFORT"):
            argv += ["--effort", os.environ["BENCH_EFFORT"]]
    elif runner == "fake":
        argv = ["python3", "-I", "/bench/fake_agent.py", "/work/.bench/fake.json"]
    else:
        sys.exit(f"unknown runner {runner}")
    fd = os.open(PROMPT, os.O_RDONLY)
    os.dup2(fd, 0)
    os.close(fd)
    os.execvp(argv[0], argv)  # noqa: S606 - fixed argv chosen above


if __name__ == "__main__":
    main()
