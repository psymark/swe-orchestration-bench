# M0 spikes

Throwaway scripts that answered the M0 questions in [DESIGN §13.1](../../docs/DESIGN.md#131-m0-results-2026-12-10). They are kept so the results can be reproduced. They are **not** harness code: M1 replaces `run_hardened.py` with `bench/security/profile.py`, and `egress_proxy.py` with the real egress proxy.

Python scripts use the standard library only and run with `python3 -I`.

| File | What it does | Model calls |
|---|---|---|
| `run_hardened.py` | Runs one command in `swe-bench-base:m0` with the DESIGN §5.0.1 flags. The environment comes from an allowlist through a mode-0600 env file, kept outside the mounted `out/`. `--relax` adds a flag and prints it. | — |
| `egress_proxy.py` | HTTPS CONNECT proxy for the internal network. `--log-only` logs every destination; `--allow a,b` denies everything else. | — |
| `claude_probe.sh` | In the container: seeds a fresh `CLAUDE_CONFIG_DIR` with `fixtures/skills/m0-probe`, runs one `claude -p` that uses the skill and one subagent, and copies the transcripts and stream to `/out`. | 1 small run |
| `claude_usage.py` | Sums transcript usage (deduplicated, subagents included) and compares it with the last `result.modelUsage`. | — |
| `codex_probe.sh` | In the container: seeds a fresh `CODEX_HOME`, runs one `codex exec -s workspace-write` (and optionally `exec resume --last`), and copies the rollouts to `/out`. | 1–2 small runs |
| `codex_sandbox_probe.sh` | In the container: probes Codex's bubblewrap sandbox with `codex sandbox -P :workspace` / `:read-only` and the legacy Landlock flag. | — |
| `codex_apikey_probe.sh` | In the container, **behind a deny-all proxy**: shows how `forced_login_method = "chatgpt"` treats fake API keys. | — |
| `seccomp_codex.py` | Writes Docker's default seccomp profile plus one rule allowing the syscalls bubblewrap needs. | — |

## Reproduce

Prerequisites: Docker, a Claude token in `local/secrets/claude-oauth-token` (mode 600, from `claude setup-token`), and a dedicated Codex login in `local/secrets/codex-home/` (from `codex login --device-auth`). Paths below are relative to the repo root; `$T` is any scratch directory.

```bash
docker build -t swe-bench-base:m0 images/base
docker network create --internal bench-egress-m0
docker run -d --name bench-proxy-m0 --user 1000:1000 --read-only --cap-drop ALL \
  --security-opt no-new-privileges --network bridge \
  --mount type=bind,src=$PWD/spikes/m0/egress_proxy.py,dst=/p.py,readonly \
  swe-bench-base:m0 python3 -I /p.py --log-only
docker network connect bench-egress-m0 bench-proxy-m0
```

Codex seed: a directory holding a copy of the bench login's `auth.json`, plus a `config.toml` with `forced_login_method = "chatgpt"`, `sandbox_mode = "workspace-write"` and `approval_policy = "never"`.

```bash
# Hardened profile + Claude login, skill, subagent and token check (1 real run)
python3 -I spikes/m0/run_hardened.py --trial c1 --out $T/c1/out \
  --claude-token-file local/secrets/claude-oauth-token --proxy http://bench-proxy-m0:3128 \
  --seed spikes/m0/fixtures/skills:/seed/skills --seed spikes/m0/claude_probe.sh:/seed/p.sh \
  -- bash /seed/p.sh claude-haiku-5-5
python3 -I spikes/m0/claude_usage.py $T/c1/out/claude/projects $T/c1/out/claude/stream.jsonl

# Codex sandbox, no model call: fails under the floor, works with the seccomp addition
curl -sSo $T/default.json https://raw.githubusercontent.com/moby/moby/docker-v29.10.1/vendor/github.com/moby/profiles/seccomp/default.json
python3 -I spikes/m0/seccomp_codex.py $T/default.json $T/codex-bwrap.json
python3 -I spikes/m0/run_hardened.py --trial s1 --out $T/s1/out --network none \
  --seed $T/codex-seed:/seed/codex-home --seed spikes/m0/codex_sandbox_probe.sh:/seed/p.sh \
  [--relax=--security-opt=seccomp=$T/codex-bwrap.json] -- bash /seed/p.sh
```

Match the seccomp source to your engine version (`docker version`). The profile lives in the engine's vendored `github.com/moby/profiles`.
