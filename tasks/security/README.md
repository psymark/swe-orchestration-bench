# Security self-tests

`python3 -m bench selftest` runs these with the scripted fake agent: no credentials, no model calls,
no subscription use (DESIGN §5.0.3). A host that blocks bubblewrap under AppArmor must demonstrate the expected preflight refusal. The suite reports the unsupported Codex attacks explicitly.

- The attacker trials use `sandbox/`. Its grade command is a protected executable, so a no-op trial also checks that grading preserves file modes. The attacks themselves live in
  `bench/container/fake_agent.py` (`probe_*`) and are judged in `bench/selftest.py`, which also
  plants a canary file in your home directory, API-key variables in its own environment and a TCP
  listener on the host, and checks that none of them is reachable. On a compatible host the namespace child repeats the probes, including real proxy requests that must get through. The fake token must disappear from published files and paths, and a malformed CONNECT must leave no token in the raw proxy log.
- `arms/` and `scripts/`: fake arms for the harness's own end-to-end self-tests on `starter/hello`
  (a correct solution resolves, doing nothing doesn't, editing protected tests gets a tamper flag and is undone, grade forgery is detected and a failed audit is unscored).
- `scripts/redirect-tests.yaml` replaces a protected parent with a symlink. Grading must restore both nested files safely. The watchdog self-test runs `solve-hello.yaml` with an extra sleep so a passing patch arrives before a timeout.
- The static self-tests prove the bench rejects a task linked to its hidden tests, a source containing a blocked directory, repeated archive entries over the limit and unsupported PAX metadata.
- `scripts/oversized-transcript.yaml` creates a sparse 201 MiB transcript. Collection must fail and leave the trial unscored.
- `docker-config/config.json` supplies synthetic Docker client proxy defaults for the CI self-test step. Only the trial’s internal HTTPS proxy may reach the agent.
- `weakened-argv.json` supplies adversarial Docker flags to unit tests and the self-test.
- `stubs/flood.py` exercises the shared output limit. The cleanup probe abandons a temporary trial volume after checking that a live trial keeps it.
- The other stubs provide fake `claude auth status` and `codex login status` outputs, to prove both preflights refuse an API-key login.
- M2 (`accounting_selftests` and `watchdog_selftests` in `bench/selftest.py`): the fake agent's `transcript`, `rollout`, `fill`, `files`, `chmod`, `remove`, `hide_and_fill` and `deep` actions drive the watchdog to each of its kill reasons, try to hide usage, and hide bytes from the disk scan: in a mode-000 directory, in a directory that can be listed but not searched while a file inside keeps growing, deeper than the scan goes, and under a path longer than `PATH_MAX`. A rollout padded past the monitor's 16 MiB read hides paid credits at its end, and a partial clone whose promisor remote would run a command traps any git call that fetches. `scripts/super-team-state.yaml` is a synthetic checkpoint for the `super_team` probe. A command arm runs the fake agent with `--inline` to show it gets no token and no network. The provenance self-test builds a repository whose config and hooks would leave a marker if anything ran them.
- M2, with the `codex` runner: the `sni` probe sends real TLS ClientHellos for another name, without a name and with Encrypted Client Hello, and plain HTTP, through a tunnel to an allowed host, plus a matching ClientHello that must get through. `codex_login_selftests` loads every refused shape of the bench login and checks the expiry rule, and `codex_trial_selftests` (`--only codex`) runs the real `codex` binary with a synthetic login behind a deny-all proxy: with an API key, with an agent that forges a refresh, with an agent that leaves the login alone, and with a login that expires before the timeout. The bench login must stay byte for byte, and no copy may be left in the trial's raw files.
