"""The window mode's start reading (DESIGN §5.2), made before the agent starts.

Usage: window_probe.py claude | window_probe.py fake '<json list of events>'

It runs on the bench base image with no trial volume, so nothing of the task or the arm is here,
and no agent has run yet. `claude` makes one request through the trial's egress proxy, with no
tools, no settings or MCP servers and an empty config, and writes the CLI's stream-json to
stdout. The harness takes the usage reading from it. `fake` (the fake runner's self-tests)
prints the given events instead, one per line.
"""

import json
import os
import sys

MODEL = "claude-haiku-5-5"  # the cheapest model: the request only has to return a reading
PROMPT = "Reply with OK.\n"
BASE = "/tmp/window-probe"  # the container's tmpfs; HOME and CLAUDE_CONFIG_DIR point here


def main() -> None:
    mode = sys.argv[1]
    if mode == "fake":
        for event in json.loads(sys.argv[2]):
            sys.stdout.write(json.dumps(event) + "\n")
        return
    if mode != "claude":
        sys.exit(f"unknown mode {mode}")
    for d in ("home", "config", "cwd"):
        os.makedirs(f"{BASE}/{d}", mode=0o700, exist_ok=True)
    os.environ["HOME"] = f"{BASE}/home"
    os.environ["CLAUDE_CONFIG_DIR"] = f"{BASE}/config"
    os.chdir(f"{BASE}/cwd")
    with open(f"{BASE}/prompt", "w") as f:
        f.write(PROMPT)
    fd = os.open(f"{BASE}/prompt", os.O_RDONLY)
    os.dup2(fd, 0)
    os.close(fd)
    argv = [
        "claude",
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--model",
        MODEL,
        "--tools",
        "",
        "--max-turns",
        "1",
        "--setting-sources",
        "",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--no-session-persistence",
    ]
    os.execvp(argv[0], argv)  # noqa: S606 - the pinned CLI, with no tools


if __name__ == "__main__":
    main()
