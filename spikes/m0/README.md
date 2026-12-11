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

Prerequisites:
- Docker, and a host user with uid 1000 (the container runs as `1000:1000`, and `out/` must be writable by it).
- A Claude token in `local/secrets/claude-oauth-token` (mode 600, from `claude setup-token`).
- A dedicated Codex login in `local/secrets/codex-home/` (from `codex login --device-auth`).

Paths below are relative to the repo root; `$T` is any scratch directory you create with mode 700. Runs marked **real** spend subscription quota.

```bash
docker build -t swe-bench-base:m0 images/base
docker network create --internal bench-egress-m0
# Start a proxy on the bridge network plus bench-egress-m0. Mode: --log-only, --allow chatgpt.com, or --allow '' (deny all).
start_proxy() {
  docker run -d --name "$1" --user 1000:1000 --read-only --cap-drop ALL \
    --security-opt no-new-privileges --network bridge \
    --mount type=bind,src=$PWD/spikes/m0/egress_proxy.py,dst=/p.py,readonly \
    swe-bench-base:m0 python3 -I /p.py "${@:2}"
  docker network connect bench-egress-m0 "$1"
}
start_proxy bench-proxy-log --log-only
start_proxy bench-proxy-deny --allow ''
start_proxy bench-proxy-allow --allow chatgpt.com

# Codex seed: a copy of the bench login plus the config lock (delete it afterwards)
mkdir -m 700 $T/codex-seed && cp local/secrets/codex-home/auth.json $T/codex-seed/
printf 'forced_login_method = "chatgpt"\nsandbox_mode = "workspace-write"\napproval_policy = "never"\n' > $T/codex-seed/config.toml

# Docker's default seccomp profile for your engine version, checked by hash, then the Codex profile
curl -fsSo $T/default.json https://raw.githubusercontent.com/moby/moby/docker-v29.10.1/vendor/github.com/moby/profiles/seccomp/default.json
echo "6416b47770785a41ac59073cdc77d9fe98517df2799dc83ef207e622de3053f6  $T/default.json" | sha256sum -c
python3 -I spikes/m0/seccomp_codex.py $T/default.json $T/codex-bwrap.json
```

```bash
# Hardened profile + Claude login, skill, subagent and token check (real: 1 small run)
python3 -I spikes/m0/run_hardened.py --trial c1 --out $T/c1/out \
  --claude-token-file local/secrets/claude-oauth-token --proxy http://bench-proxy-log:3128 \
  --seed spikes/m0/fixtures/skills:/seed/skills --seed spikes/m0/claude_probe.sh:/seed/p.sh \
  -- bash /seed/p.sh claude-haiku-5-5
python3 -I spikes/m0/claude_usage.py $T/c1/out/claude/projects $T/c1/out/claude/stream.jsonl

# Codex sandbox, no model call, no login: fails under the floor, works with the Codex profile
python3 -I spikes/m0/run_hardened.py --trial s1 --out $T/s1/out --network none \
  --seed spikes/m0/codex_sandbox_probe.sh:/seed/p.sh -- bash /seed/p.sh
python3 -I spikes/m0/run_hardened.py --trial s2 --out $T/s2/out --network none \
  --seed spikes/m0/codex_sandbox_probe.sh:/seed/p.sh \
  --relax=--security-opt=seccomp=$T/codex-bwrap.json -- bash /seed/p.sh

# API keys under forced_login_method, behind the DENY-ALL proxy (no model call can succeed)
python3 -I spikes/m0/run_hardened.py --trial k1 --out $T/k1/out --proxy http://bench-proxy-deny:3128 \
  --seed $T/codex-seed:/seed/codex-home --seed spikes/m0/codex_apikey_probe.sh:/seed/p.sh \
  -- bash /seed/p.sh
docker logs bench-proxy-deny   # which host each case tried

# Codex exec + resume under the floor, logging hosts (real: 2 small runs; add -m to resume if you change the model)
python3 -I spikes/m0/run_hardened.py --trial x1 --out $T/x1/out --proxy http://bench-proxy-log:3128 \
  --seed $T/codex-seed:/seed/codex-home --seed spikes/m0/codex_probe.sh:/seed/p.sh \
  -- bash /seed/p.sh gpt-6-luna low resume

# Codex exec with the Codex profile behind a chatgpt.com-only allowlist (real: 1 small run)
python3 -I spikes/m0/run_hardened.py --trial x2 --out $T/x2/out --proxy http://bench-proxy-allow:3128 \
  --seed $T/codex-seed:/seed/codex-home --seed spikes/m0/codex_probe.sh:/seed/p.sh \
  --relax=--security-opt=seccomp=$T/codex-bwrap.json -- bash /seed/p.sh gpt-6-luna low
```

Clean up afterwards:

```bash
docker rm -f bench-proxy-log bench-proxy-deny bench-proxy-allow
docker network rm bench-egress-m0
rm -rf $T/codex-seed
```

Match the seccomp source and its hash to your engine version (`docker version`). The profile lives in the engine's vendored `github.com/moby/profiles`. `run_hardened.py` only accepts `--network none` or `bench-egress*`, seeds under `/seed/` (never `/` or `$HOME`), and a seccomp profile file as its only relaxation.
