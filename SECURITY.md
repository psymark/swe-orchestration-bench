# Security

This bench runs AI agents with full permissions, code from third-party datasets, and code the agents write, all on your own computer. It's built so that none of that can reach your files, your other credentials, your network or your money. The full threat model is in [docs/DESIGN.md §5](docs/DESIGN.md#5-security).

> **Status: M2.** The guarantees below are enforced by the harness, and `python3 -m bench selftest` checks them: it needs no credentials and makes no model calls.

## What the bench will never do

- Mount your home directory into a container, or give a container any writable host folder. Agents' outputs come back as a size-limited stream that the harness checks before writing.
- Mount the Docker socket, or run a container with `--privileged` or host networking.
- Put an API key into a container. Runs use your Claude and ChatGPT subscriptions through the official CLIs only.
- Let a container reach anything except the model providers' hosts: not your machine's own services and not your LAN. Grading has no network at all.
- Let a tunnel to an allowed host carry a TLS session for another name. The proxy closes it unless the TLS server name is the allowed host, and refuses every form of encrypted server name and plain HTTP.
- Let a trial change your Codex bench login. Each trial gets a copy, and nothing from it comes back: the bench records only whether the copy was changed or deleted. Codex can't refresh the login inside a trial, so you renew it yourself when it expires.
- Put the trial token in a command line or echo a rejected request into proxy logs. Before publishing, the harness redacts known credentials in file contents and drops files and directories with credential-bearing names.
- Pass Docker client proxy credentials to a trial. The profile overrides all ten proxy variables and the self-test checks the actual environment.
- Run code from a dataset (Dockerfiles, test scripts, solutions) anywhere but inside a container.
- Send telemetry, or download anything that isn't pinned by version and checksum.
- Run git in your skill repositories. Their commit and dirty state are read from files and from a private git directory, so a repository's own config, filters and hooks never run.
- Give a `command` arm a credential for a CLI it doesn't declare. An arm that declares none gets no token and no network.

## The one relaxation: Codex arms

Codex runs every command inside its own sandbox (bubblewrap), which needs a Linux user namespace. Docker's default seccomp filter blocks that for an unprivileged container, so without a change every Codex command fails. Arms that use Codex therefore run with Docker's default seccomp profile **plus one rule** allowing `clone`, `unshare`, `mount`, `umount2` and `pivot_root`. Removing any one of them breaks the sandbox.

- **What it costs:** code in those containers can create user namespaces. That exposes more of the kernel to an attacker, since namespace bugs are a recurring source of local privilege escalation. Inside its own namespace, code is uid 0 and can mount tmpfs, overlay and bind filesystems, for example over `/etc`. None of that is visible outside the namespace.
- **What stays:**
  - no capabilities and `no-new-privileges`;
  - a read-only root and the resource limits;
  - the egress allowlist and no home or Docker-socket mounts.
- **Where it applies:** the whole container of a Codex arm, including the Claude orchestrator in `super-team-claude-codex`, not just Codex itself.
- **Where it doesn't apply:** every other arm, and every grading container, keeps Docker's default profile.
- **How it's checked:** the self-tests run every escape attempt in a Codex container too, including from inside a new user namespace, and count only effects visible outside it. Before every Codex trial, the outer container must connect to its proxy and the inner sandbox must fail to reach that same numeric address. If the outer connection fails, or the sandbox isn't confined, the trial stops before scoring.
- **Hosts with AppArmor or SELinux:** Docker Desktop on WSL2 ran the full suite. Ubuntu 24.04 CI denied bubblewrap’s mount propagation step. When AppArmor is active and bubblewrap reports a namespace or mount permission denial before the probe can run, the self-test verifies that the trial stopped without scoring and reports the Codex attacks as unsupported. Run the full suite on a compatible host to verify that profile. The harness never relaxes AppArmor: `bench run` refuses an arm that uses Codex on a host where Docker reports AppArmor, before starting anything.

The details and reasons are in [docs/DESIGN.md §5.0.1](docs/DESIGN.md#501-container-hardening).

## Remaining limits

- Redaction checks literal credentials and known token patterns. An agent can encode or split secrets, so keep raw artifacts private and review results before sharing.
- The work volume has no size limit of its own. A watchdog stops the agent when `/work` passes its size or file-count limit, when anything under it can't be measured, or when Docker storage falls under a 5 GiB or 500,000-inode reserve. It checks every few seconds, so a fast writer can overshoot by what it writes in one interval.
- Token counts come from files the agent can write. It can inflate its own count, and it can hide usage it deletes before the watchdog reads it. Nothing it does lowers a count already read, and an unknown model name is charged at the highest price.
- The proxy checks the CONNECT host, the destination address and the TLS server name. It can't see the HTTP `Host` header inside the encrypted session, so a front end that routes by that header rather than by server name could still be reached through an allowed tunnel. Only the providers' own API hosts are allowed.
- Submitted code runs in the test process. Grade tamper flags are heuristics. Keep results private because failure output can include hidden test excerpts.
- SIGKILL can leave containers running. Starting another trial in the same checkout reaps resources from abandoned trials.

## How to verify

1. **Audit before you run.** Ask your own coding agent to review the repository; there's a ready-made prompt in the [README](README.md#0-dont-trust-us-audit-us). The codebase is kept small, with few dependencies, so that review is practical.
2. **Run the self-tests.** `bench selftest` needs no credentials or model calls. A scripted agent tries to break out in every way the threat model covers: reading a canary file in your home directory, reaching the Docker socket, writing outside its workspace, connecting to hosts that aren't allowed, escalating privileges and leaking its token. The bench passes only if every attempt fails.
3. **Check CI.** Every push runs the self-tests, `ruff` security rules, `pip-audit` and a secret scan.

## Reporting a vulnerability

Please report security issues privately through GitHub's **Report a vulnerability** button on this repository's Security tab, not in a public issue. Include the steps to reproduce and what an attacker would gain.
