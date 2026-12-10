#!/bin/bash
# M0 spike, runs INSIDE the hardened container (see run_hardened.py).
# Seeds a fresh CLAUDE_CONFIG_DIR with only the m0-probe skill, runs one tiny
# headless prompt, and copies the transcripts and CLI output to /out.
# Args: $1 = model (default claude-haiku-5-5)
set -euo pipefail
model="${1:-claude-haiku-5-5}"
mkdir -p "$CLAUDE_CONFIG_DIR/skills" /work/repo /out/claude
cp -r /seed/skills/. "$CLAUDE_CONFIG_DIR/skills/"
cd /work/repo
git init -q && git -c user.email=bench@example.invalid -c user.name=bench commit -q --allow-empty -m base

claude auth status --json > /out/claude/auth-status.json
claude -p "Use the m0-probe skill." \
  --model "$model" \
  --output-format stream-json --verbose \
  --permission-mode bypassPermissions \
  --disallowedTools AskUserQuestion \
  > /out/claude/stream.jsonl 2> /out/claude/stderr.txt || echo "claude exit=$?" >> /out/claude/stderr.txt

cp -r "$CLAUDE_CONFIG_DIR/projects" /out/claude/projects
find "$CLAUDE_CONFIG_DIR" -maxdepth 3 -not -path '*/projects/*' | sort > /out/claude/config-tree.txt
