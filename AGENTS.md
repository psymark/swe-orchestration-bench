# swe-orchestration-bench

A harness that benchmarks agent orchestration workflows (skills, prompts, CLIs) on coding tasks with hidden tests, measuring success, tokens and time. It runs untrusted agents and untrusted dataset code on users' personal machines, so **security is a feature, not a chore**.

## Design is the spec

[docs/DESIGN.md](docs/DESIGN.md) is the source of truth. Before you build or change any behaviour, read the section that covers it. When the code has to diverge from the design, update the design in the same change and say why. Build in milestone order (§13), and name the milestone in every PR.

Facts marked "to verify" or "M0" in the design are unconfirmed. Confirm each one against the real CLI or Docker before code depends on it, and record what you found in the design.

## Security rules

Treat everything from a dataset, a task repo or an agent's output as **untrusted**.

- Docker run flags are built in exactly one place, `bench/security/profile.py`, and the hardening profile in DESIGN §5.0.1 is the floor. Any relaxation needs the user's explicit approval and a recorded reason.
- Run external commands with `subprocess` argument lists. Load data with `json`, `yaml.safe_load` or parquet readers.
- Resolve every path from task data and check it stays inside its task directory before use.
- Container environments are built from an allowlist. Secrets travel only by a mode-0600 env file and pass through `bench/security/redact.py` before anything reaches `results/`.
- Dataset Dockerfiles, test scripts and solutions run only inside containers.
- Every new security claim gets an adversarial self-test in `tasks/security/` that `bench selftest` runs.
- Dependencies are the Python standard library plus PyYAML, pinned with hashes. Adding one needs the user's approval.

## Testing and quota

Test the harness with the scripted fake runner (`bench/runners/fake.py`). Real `claude` or `codex` runs spend the user's subscription quota, so run them only when the user asks, and keep them as small as the check allows.

## Personal data

Personal arms, private tasks, secrets and results live in `local/`, which is gitignored. Committed files use generic paths and examples only.
