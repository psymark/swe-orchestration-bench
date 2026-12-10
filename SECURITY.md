# Security

This bench runs AI agents with full permissions, code from third-party datasets, and code the agents write, all on your own computer. It's built so that none of that can reach your files, your other credentials, your network or your money. The full threat model is in [docs/DESIGN.md §5](docs/DESIGN.md#5-security).

> **Status: design stage.** The guarantees below describe what the harness will enforce. `bench selftest` is how you'll check them once it exists.

## What the bench will never do

- Mount your home directory, or anything outside a per-trial output folder, into a container.
- Mount the Docker socket, or run a container with `--privileged` or host networking.
- Put an API key into a container. Runs use your Claude and ChatGPT subscriptions through the official CLIs only.
- Let a container reach anything except the model providers' hosts. Grading has no network at all.
- Write a token into a log, a command line or a results file.
- Run code from a dataset (Dockerfiles, test scripts, solutions) anywhere but inside a container.
- Send telemetry, or download anything that isn't pinned by version and checksum.

## How to verify

1. **Audit before you run.** Ask your own coding agent to review the repository; there's a ready-made prompt in the [README](README.md#0-dont-trust-us-audit-us). The codebase is kept small, with few dependencies, so that review is practical.
2. **Run the self-tests.** `bench selftest` needs no credentials or model calls. A scripted agent tries to break out in every way the threat model covers: reading a canary file in your home directory, reaching the Docker socket, writing outside its workspace, connecting to hosts that aren't allowed, escalating privileges and leaking its token. The bench passes only if every attempt fails.
3. **Check CI.** Every push runs the self-tests, `ruff` security rules, `pip-audit` and a secret scan.

## Reporting a vulnerability

Please report security issues privately through GitHub's **Report a vulnerability** button on this repository's Security tab, not in a public issue. Include the steps to reproduce and what an attacker would gain.
