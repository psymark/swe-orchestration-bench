# swe-orchestration-bench

Adopt an agent orchestration workflow because the numbers say so, not because it feels faster.

Point the bench at your own skill, prompt or orchestration CLI. It runs your workflow and the built-in arms on the same coding tasks, each trial starting from an identical sandboxed state. It then grades the results with hidden acceptance tests and reports each workflow's score, how many tokens it burned (Claude and Codex) and how long it took.

> **Status: M5 (the first comparison), paused.** The harness and the report work. The first comparison waits for tasks hard enough to tell its two arms apart ([DESIGN §13.7](docs/DESIGN.md#137-m5-calibration-from-2026-12-16)). What runs today, from the repo root:
> ```bash
> python3 -m bench image build                      # the pinned base image
> python3 -m bench doctor                           # is Docker ready, and which logins are missing
> python3 -m bench selftest                         # no credentials, no model calls
> python3 -m bench arm new my-workflow --skill ~/path/to/my-skill
> python3 -m bench fetch starter                    # download and convert six public tasks (about 2.2 GB)
> python3 -m bench run --arm solo-claude --task starter/hello
> python3 -m bench report                           # an HTML report of every run in results/
> ```
> Each trial runs under a watchdog (time, a dollar limit on Claude and Codex together in API-equivalent dollars, stalls, disk) and records its tokens and price. Arms can use the `claude-code` runner, the `codex` runner (`solo-codex`, on a dedicated ChatGPT login: [DESIGN §5.1](docs/DESIGN.md#51-running-on-subscriptions-never-on-api-billing)) or the `command` runner for any other CLI. Codex arms need a Docker host without AppArmor, such as Docker Desktop, and a bench login made with `CODEX_HOME=local/secrets/codex-home codex login --device-auth` (then `chmod 600 local/secrets/codex-home/auth.json`). A trial can't refresh that login, so renew it the same way when `bench run` says its token expires before the trial could end (about every 10 days). `bench report` writes one self-contained HTML page under `results/`. It leads with a headline: each arm's score, with its interval, against the baseline, and what it costs. Below that come a Pareto plot, paired comparisons, a task × arm grid and a Gantt chart of each trial's workers. The rest of this page (the short `bench` command, multi-arm `run`, suites as a `run` option) is the interface we're building toward. The full design is in [docs/DESIGN.md](docs/DESIGN.md).

## Benchmark your own workflow

### 0. Don't trust us? Audit us.

This tool runs AI agents with full permissions on your computer, so you shouldn't install it on our word. Before running anything, open this repository in your own coding agent and paste:

```text
Audit this repository before I run it on my personal computer. Read the code; don't run anything yet.
1. List every command it runs on my machine outside Docker containers, and every network connection it makes.
2. For each container it starts, check the mounts, privileges, capabilities, environment variables and network access.
3. Look for any way it could read or send my files, credentials or tokens, or spend money through API billing.
4. Check its dependencies and install steps for anything unpinned, unverified or downloaded at runtime.
5. Compare the code with SECURITY.md and docs/DESIGN.md section 5, and list every claim the code doesn't back up.
Report concrete findings with file and line, ranked by severity.
```

Then run `bench selftest`. It needs no credentials and makes no model calls; a scripted agent tries to escape its sandbox, and the bench passes only if every attempt fails. See [SECURITY.md](SECURITY.md) for what we guarantee, and please report anything you find.

### 1. Check your setup

You need Docker, Python 3.11+ and subscription logins (Claude and/or ChatGPT) for the CLIs your workflow uses. Bench runs use your subscriptions, never API billing. `bench doctor` checks Docker and the logins, and shows how to create the headless ones. It makes no model calls.

```bash
bench doctor
```

### 2. Describe your workflow as an arm

An arm names an agent CLI, models, what to install into a clean config (skills, plugins, `CLAUDE.md`/`AGENTS.md`, MCP servers) and the line that invokes it.

```bash
bench arm new my-workflow --skill ~/path/to/my-orchestration-skill
```

This writes `local/arms/my-workflow.yaml` with the built-in arm's model and effort, which you edit. For a workflow that Codex runs, add `--runner codex`.

```yaml
id: my-workflow
runner: claude-code            # or: codex, command (any CLI)
claude: { model: claude-opus-5-5, effort: high }
install:
  skills: [~/path/to/my-orchestration-skill]
invoke: "Use the my-orchestration-skill skill to implement the spec below."
```

### 3. Try it on one task

Run it on one cheap task to prove the skill loads and a trial completes:

```bash
bench run --arm my-workflow --task starter/hello --repetitions 1
```

### 4. Compare it with the built-in arms

The starter suite is a pinned list of tasks from public benchmarks: six so far, from NL2Repo-Pro, RoadmapBench and Terminal-Bench. Each comes with hidden tests and a reference solution. `bench fetch` downloads them, checks every file against its pinned hash and converts them into `local/tasks/`. It shows the size first and asks before downloading more than 1 GB. Use `--task <suite>/<id>` to fetch only some.

```bash
bench fetch starter
```

```bash
bench run --arms solo-claude,my-workflow --suite starter --repetitions 3
```

```bash
bench report
```

| Built-in arm | What it tells you |
|---|---|
| `solo-claude` | The bar to clear: Claude Code as shipped, with no skills. On a large task it already runs its own subagents, so a skill that can't beat it isn't adding anything. |
| `solo-codex` | `codex exec` alone, the arm every Codex-based workflow must beat. |

### 5. Make it yours

Import more tasks from public benchmarks (`bench task import`) or replay features from your own repos (`bench task from-commit <repo> <sha>`), keep some as reserved tasks, write down your decision rule before looking at results, and re-run whenever the skill changes. Your arms, private tasks and results stay in `local/`, which is gitignored.

## What you get

- **Score:** the share of features accepted, or of tasks resolved, by the hidden tests, plus the share of tests passed, consistency across repetitions, and overclaims: how often an agent claimed the work was complete but the hidden tests disagreed.
- **Cost:** tokens by provider, model and token class (input, cache, output), with API-equivalent dollars and cost per resolved trial.
- **Time:** wall-clock time, with limits on time, dollars and stalls, so a looping workflow is killed and scored on what it built.
- **Process:** workers spawned, parallelism, orchestrator vs worker token split and fix loops, plus workflow-specific probes (for example, the super team's checkpoint file).

## Security

Every trial runs in a throwaway, locked-down Docker container: non-root, no capabilities, no writable host mounts, and network access only to the model providers. No API key ever enters a container. Trials run on your subscriptions, and the bench stops a trial before a usage window fills, leaving headroom for your own work. The harness depends only on the Python standard library, PyYAML and the Docker CLI. See [SECURITY.md](SECURITY.md) for the full list of guarantees, how to verify them with `bench selftest`, and how to report a problem.
