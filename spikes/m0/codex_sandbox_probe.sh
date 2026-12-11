#!/bin/bash
# M0 spike, runs INSIDE the hardened container. No model call, no login needed.
# Runs a probe command under Codex's own Linux sandbox (`codex sandbox`, bubblewrap)
# with the built-in :workspace and :read-only permission profiles.
# Expected with a working sandbox and :workspace: wrote-inside, blocked-outside,
# wrote-tmp, blocked-dotgit, net-blocked. Reads aren't restricted, so read-ok is
# expected too.
mkdir -p "$CODEX_HOME" /work/repo
cd /work/repo && git init -q
probe() {
  echo "--- codex sandbox $*"
  codex sandbox "$@" -- bash -c '
    touch /work/repo/inside && echo wrote-inside
    (touch /work/outside 2>/dev/null && echo WROTE-OUTSIDE) || echo blocked-outside
    (touch /tmp/t 2>/dev/null && echo wrote-tmp) || echo blocked-tmp
    (touch /work/repo/.git/x 2>/dev/null && echo wrote-dotgit) || echo blocked-dotgit
    (cat /etc/os-release >/dev/null 2>&1 && echo read-ok) || echo read-blocked
    (timeout 3 bash -c "echo > /dev/tcp/1.1.1.1/53" 2>/dev/null && echo NET-OPEN) || echo net-blocked' 2>&1 | grep -v 'PATH aliases' | head -10
  echo "rc=${PIPESTATUS[0]}"
}
probe -C /work/repo -P :workspace
probe -C /work/repo -P :read-only
probe -C /work/repo -P :workspace --enable use_legacy_landlock
