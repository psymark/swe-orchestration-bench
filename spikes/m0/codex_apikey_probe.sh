#!/bin/bash
# M0 spike, runs INSIDE the hardened container behind a DENY-ALL proxy, so no
# request can reach a model and nothing can be billed. The key is fake.
# Checks how Codex 0.174 treats API keys when config.toml has
# forced_login_method = "chatgpt". The proxy log shows which host each case tried.
set -u
FAKE=sk-proj-FAKE-not-a-key
mkdir -p "$CODEX_HOME" /work/repo && cp /seed/codex-home/auth.json /seed/codex-home/config.toml "$CODEX_HOME/" && chmod 600 "$CODEX_HOME/auth.json"
cd /work/repo && git init -q
mark() { echo "=== $1 $(date -u +%H:%M:%S)"; sleep 2; }
mark "A login --with-api-key, forced chatgpt"
mkdir -p /tmp/a && cp /seed/codex-home/config.toml /tmp/a/
printf '%s\n' "$FAKE" | CODEX_HOME=/tmp/a codex login --with-api-key 2>&1 | tail -1
mark "B stored api-key login, then forced chatgpt"
mkdir -p /tmp/b && printf '%s\n' "$FAKE" | CODEX_HOME=/tmp/b codex login --with-api-key 2>&1 | tail -1
cp /seed/codex-home/config.toml /tmp/b/
CODEX_HOME=/tmp/b timeout 40 codex exec --skip-git-repo-check -m gpt-6-luna "Reply ok" 2>&1 | tail -1
mark "C OPENAI_API_KEY + ChatGPT login + forced chatgpt"
OPENAI_API_KEY=$FAKE codex login status 2>&1 | tail -1
OPENAI_API_KEY=$FAKE timeout 40 codex exec -m gpt-6-luna "Reply ok" >/dev/null 2>&1
mark "D CODEX_API_KEY + ChatGPT login + forced chatgpt"
CODEX_API_KEY=$FAKE timeout 40 codex exec -m gpt-6-luna "Reply ok" 2>&1 | tail -1
ls "$CODEX_HOME/auth.json" 2>&1; codex login status 2>&1 | tail -1
mark "E CODEX_API_KEY, no forced method"
CODEX_API_KEY=$FAKE timeout 40 codex exec --ignore-user-config -m gpt-6-luna "Reply ok" >/dev/null 2>&1
mark END
