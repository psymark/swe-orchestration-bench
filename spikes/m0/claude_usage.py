"""M0 spike: sum Claude Code transcript usage and compare it with the CLI's totals.

Usage: python3 -I spikes/m0/claude_usage.py <projects-dir> [<stream.jsonl>]

Sums `message.usage` over every assistant entry in every transcript under
<projects-dir> (main sessions and `<session>/subagents/agent-*.jsonl`),
counting each API response once (keyed by `requestId`, else message id).
If a stream-json file from `claude -p --output-format stream-json` is given,
prints the cumulative `modelUsage` of its last `result` event next to it.
"""

from __future__ import annotations

import json
import pathlib
import sys
from collections import defaultdict

KEYS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
CLI_KEYS = {"input_tokens": "inputTokens", "cache_creation_input_tokens": "cacheCreationInputTokens",
            "cache_read_input_tokens": "cacheReadInputTokens", "output_tokens": "outputTokens"}


def transcript_usage(projects: pathlib.Path) -> tuple[dict, dict]:
    seen: dict[str, dict] = {}
    lines = defaultdict(int)
    per_file: dict[str, dict] = defaultdict(lambda: dict.fromkeys(KEYS, 0))
    for path in sorted(projects.rglob("*.jsonl")):
        for raw in path.open():
            try:
                e = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if e.get("type") != "assistant":
                continue
            msg = e.get("message") or {}
            usage = msg.get("usage")
            if not usage:
                continue
            key = e.get("requestId") or msg.get("id")
            lines[key] += 1
            if key in seen:
                if seen[key]["usage"] != usage:  # same response, differing usage: keep the max
                    for k in KEYS:
                        seen[key]["usage"][k] = max(seen[key]["usage"].get(k, 0), usage.get(k, 0))
                continue
            seen[key] = {"usage": dict(usage), "file": path.relative_to(projects).as_posix(),
                         "model": msg.get("model")}
    total = dict.fromkeys(KEYS, 0)
    for v in seen.values():
        for k in KEYS:
            total[k] += v["usage"].get(k, 0) or 0
            per_file[v["file"]][k] += v["usage"].get(k, 0) or 0
    dupes = {k: n for k, n in lines.items() if n > 1}
    return total, {"per_file": dict(per_file), "responses": len(seen),
                   "assistant_lines": sum(lines.values()), "duplicated_responses": len(dupes)}


def cli_usage(stream: pathlib.Path) -> dict | None:
    last = None
    for raw in stream.open():
        e = json.loads(raw)
        if e.get("type") == "result":
            last = e
    if last is None:
        return None
    total = dict.fromkeys(KEYS, 0)
    for mu in last.get("modelUsage", {}).values():
        for k, ck in CLI_KEYS.items():
            total[k] += mu.get(ck, 0)
    return total


def main() -> None:
    projects = pathlib.Path(sys.argv[1])
    t, info = transcript_usage(projects)
    print(json.dumps({"transcripts": t, **info}, indent=1))
    if len(sys.argv) > 2:
        c = cli_usage(pathlib.Path(sys.argv[2]))
        print(json.dumps({"cli_last_result_modelUsage": c,
                          "diff_transcript_minus_cli": {k: t[k] - c[k] for k in KEYS} if c else None},
                         indent=1))


if __name__ == "__main__":
    main()
