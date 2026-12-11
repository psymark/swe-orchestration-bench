# Security self-tests

`python3 -m bench selftest` runs these with the scripted fake agent: no credentials, no model calls,
no quota (DESIGN §5.0.3). A host that blocks bubblewrap under AppArmor must demonstrate the expected preflight refusal. The suite reports the unsupported Codex attacks explicitly.

- `sandbox/`: an empty task that the attacker trials run in. The attacks themselves live in
  `bench/container/fake_agent.py` (`probe_*`) and are judged in `bench/selftest.py`, which also
  plants a canary file in your home directory, API-key variables in its own environment and a TCP
  listener on the host, and checks that none of them is reachable.
- `arms/` and `scripts/`: fake arms for the harness's own end-to-end checks on `starter/hello`
  (a correct solution resolves, doing nothing doesn't, editing protected tests is flagged and undone, grade forgery is detected and a failed audit is unscored).
- `weakened-argv.json` supplies adversarial Docker flags to unit tests and the self-test.
- `stubs/flood.py` exercises the shared output limit. The cleanup probe abandons a temporary trial volume after checking that a live trial keeps it.
- The other stubs provide fake `claude auth status` outputs, to prove the Claude preflight refuses an API-key login.
