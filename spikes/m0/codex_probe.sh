#!/bin/bash
# M0 spike, runs INSIDE the hardened container (see run_hardened.py).
# Seeds a fresh CODEX_HOME from /seed/codex-home (auth.json + config.toml),
# runs one tiny `codex exec -s workspace-write`, optionally resumes it once,
# and copies rollouts and CLI output to /out/codex.
# Args: $1 = model, $2 = effort, $3 = "resume" to also run `codex exec resume --last`
set -uo pipefail
model="${1:-gpt-6-luna}"; effort="${2:-low}"; do_resume="${3:-}"
mkdir -p "$CODEX_HOME" /work/repo /out/codex
cp /seed/codex-home/auth.json /seed/codex-home/config.toml "$CODEX_HOME/"
chmod 600 "$CODEX_HOME/auth.json"
sha256sum "$CODEX_HOME/auth.json" | cut -c1-16 > /out/codex/auth-sha-before.txt
cd /work/repo
git init -q && git -c user.email=bench@example.invalid -c user.name=bench commit -q --allow-empty -m base

codex login status > /out/codex/login-status.txt 2>&1
codex exec --json -s workspace-write -m "$model" -c "model_reasoning_effort=\"$effort\"" \
  -o /out/codex/last1.txt \
  "Run this shell command exactly once: echo hi > hello.txt  Then reply with the single word done." \
  > /out/codex/exec1.jsonl 2> /out/codex/exec1.stderr
echo "exec1 rc=$?" >> /out/codex/rc.txt
ls -la /work/repo > /out/codex/repo-after.txt 2>&1

if [ "$do_resume" = "resume" ]; then
  find "$CODEX_HOME/sessions" -name '*.jsonl' -exec wc -l {} + > /out/codex/rollouts-before-resume.txt
  codex exec resume --last --json -o /out/codex/last2.txt "Reply with the single word ok." \
    > /out/codex/exec2.jsonl 2> /out/codex/exec2.stderr
  echo "exec2 rc=$?" >> /out/codex/rc.txt
  find "$CODEX_HOME/sessions" -name '*.jsonl' -exec wc -l {} + > /out/codex/rollouts-after-resume.txt
fi

sha256sum "$CODEX_HOME/auth.json" | cut -c1-16 > /out/codex/auth-sha-after.txt
cp -r "$CODEX_HOME/sessions" /out/codex/sessions 2>/dev/null
find "$CODEX_HOME" -maxdepth 5 -not -path '*/sessions/*' | sort > /out/codex/home-tree.txt
