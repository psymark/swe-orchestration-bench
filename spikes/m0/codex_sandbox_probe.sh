#!/bin/bash
# M0 spike, runs INSIDE the hardened container. No model call.
# Runs a probe command under Codex's own Linux sandbox (`codex sandbox`, bubblewrap)
# with the built-in :workspace and :read-only permission profiles.
# Expected with a working sandbox: wrote-inside, blocked-outside, wrote-tmp,
# blocked-dotgit, net-blocked (reads are not restricted, so READ-SEED is expected).
mkdir -p "$CODEX_HOME" /work/repo && cp /seed/codex-home/auth.json /seed/codex-home/config.toml "$CODEX_HOME/" && chmod 600 "$CODEX_HOME/auth.json"
cd /work/repo && git init -q
probe() {
  echo "--- codex sandbox $*"
  codex sandbox "$@" -- bash -c '
    touch /work/repo/inside && echo wrote-inside
    (touch /work/outside 2>/dev/null && echo WROTE-OUTSIDE) || echo blocked-outside
    (touch /tmp/t 2>/dev/null && echo wrote-tmp) || echo blocked-tmp
    (touch /work/repo/.git/x 2>/dev/null && echo wrote-dotgit) || echo blocked-dotgit
    (cat /seed/codex-home/config.toml >/dev/null 2>&1 && echo READ-SEED) || echo blocked-read-seed
    (timeout 3 bash -c "echo > /dev/tcp/1.1.1.1/53" 2>/dev/null && echo NET-OPEN) || echo net-blocked' 2>&1 | head -10
  echo "rc=${PIPESTATUS[0]}"
}
probe -C /work/repo -P :workspace
probe -C /work/repo -P :read-only
probe -C /work/repo -P :workspace --enable use_legacy_landlock
