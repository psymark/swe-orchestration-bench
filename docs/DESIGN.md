# swe-orchestration-bench: design (draft v0)

**Purpose:** decide whether to adopt an orchestration workflow based on evidence, not intuition. For a fixed set of coding tasks, the bench answers: does workflow X produce correct code more often than the baseline, and what does it cost in tokens and time?

**Who it's for:** anyone with an orchestration skill, prompt or agent workflow they want to measure. The README's first section is *"Benchmark your own workflow"*: point an arm file at your skills, run the starter suite against the built-in baselines, and read the report (§12). Our own skills are just the first arms that go through the same path.

**Questions the first version must answer (for our own workflows):**

1. Does `implementation-super-team` score higher than Claude Code as shipped? On which task sizes? As shipped, Claude Code already runs its own subagents on a large task (§13.4), so this also asks whether a skill earns its keep over Claude's own orchestration. *(Changed 2026-12-14: it asked about a single agent, §14 item 10.)*
2. Does a reduced super team do as well as the full one for less?
3. What does each workflow cost in Claude tokens, Codex tokens and wall-clock time?
4. For `implementation-super-team-codex`: does handing work to Codex keep success while cutting Claude tokens? How much orchestrator effort goes into managing Codex workers (re-briefing, fix loops, taking work back)?

We borrow ideas and file formats from well-known benchmarks (SWE-bench's hidden `FAIL_TO_PASS` and `PASS_TO_PASS` tests, Terminal-Bench's task directory with a Dockerfile, tests and an oracle solution). We don't run their code. The harness is our own: a small Python program that drives the Docker CLI, with no third-party benchmark framework.

---

## 1. Vocabulary

| Term | Meaning |
|---|---|
| **Task** | A frozen repo snapshot, a spec (what the agent sees), hidden tests, a reference solution and metadata (tier, budgets). |
| **Arm** | One workflow configuration under test: which CLI, versions, models, effort, installed skills and prompt template. |
| **Trial** | One run of one arm on one task (one repetition). |
| **Grade** | The result of running the hidden tests against a trial's final diff, in a separate clean container. |
| **Suite** | A list of tasks, split into a **dev** set (look at failures, tune skills) and a **holdout** set (only for adoption decisions). |

## 2. Arms

An arm is one YAML file. It names an agent **runner**, the models and effort, what goes into the trial's fresh config directory (skills, plugins, `CLAUDE.md` or `AGENTS.md`, MCP config) and the invocation line. Three runners cover most workflows:

- `claude-code`: `claude -p`, headless.
- `codex`: `codex exec`, headless.
- `command`: any CLI. It receives the prompt on stdin and the repo path as its working directory. This is the escape hatch for orchestrators that aren't Claude Code or Codex.

### Built-in baselines (shipped with the repo)

These give every user something to compare against.

| Arm | What runs | Why it's there |
|---|---|---|
| `solo-claude` | Claude Code as shipped, no skills, plain task prompt | The bar every workflow must clear. As shipped, it runs its own subagents on a large task (§13.4, §14 item 10). |
| `solo-codex` | `codex exec` alone (for example `gpt-6.2-sol`, `high`) | The baseline for any Codex-based workflow. If Codex alone does as well for less, the orchestration layer adds nothing. Not run in M5, which has no Codex arm. |

### Our first workflows under test

| Arm | What runs | Status |
|---|---|---|
| `super-team` | Claude + `implementation-super-team` (Claude subagents) | Exists. |
| `super-team-lite` | Claude + a reduced super team skill: lanes, verification and integration, with lighter or no specialist review and checkpointing. | **To write.** Measured against `super-team`: is the extra ceremony worth it? Not in M5 (user's decision, 2026-12-14): what it drops isn't settled (§14 item 3). |
| `super-team-codex` | Claude orchestrator + `implementation-super-team-codex` + `codex-delegate` (Codex workers) | Exists. Not in M5 (user's decision, 2026-12-14). |

All arms get **the same spec text** and the same non-interactive preamble. The only differences are the arm's invocation line and whatever it installs. Shared preamble, roughly:

> No human is available during this run. Don't ask questions; make reasonable decisions and record your assumptions in your final message. Stop when the spec is implemented and your checks pass.

Interactive tools such as `AskUserQuestion` are disabled for every arm. The super team skill says to "surface the trade-off" on unresolved choices, and in a headless run that has to turn into a recorded assumption, not a hang.

Later arms are cheap to add once the harness exists: ablations (different worker effort, worker model), `codex-delegate` without super team, and every new version of a skill.

## 3. Tasks

### 3.1 What makes a good orchestration task

- **Big enough to decompose.** Medium and large tasks need at least two parts that can run in parallel, with a contract between them. Otherwise orchestration has nothing to do.
- **Interface stated in the spec.** Hidden tests may only touch what the spec names: CLI commands, HTTP routes, public functions and file formats. If tests depend on internal names the agent couldn't know, we measure luck, not skill. This is the most common way homemade benchmarks go wrong.
- **Fast, deterministic grading.** Under 2 minutes, no network, no wall-clock or randomness dependence.
- **Validated before use** (`bench validate-task`):
  - *Oracle check*: the reference solution passes every hidden test.
  - *Null check*: the untouched base fails every `FAIL_TO_PASS` test.
  - *Flake check*: the oracle passes 3 runs in a row.

### 3.2 Tiers

| Tier | Size | Role in the bench |
|---|---|---|
| **S** | Single-file fix or small change, < ~100 LOC | Control. Orchestration shouldn't help here, so these measure its overhead tax. |
| **M** | Multi-file feature, ~100–500 LOC, 1–2 natural lanes | The everyday case. |
| **L** | Multi-component feature, ~500–2000 LOC, 3+ lanes, cross-lane contract | Where orchestration should pay off, if it ever does. |

### 3.3 Where tasks come from

**Primary source: public task sets, imported as data.** Recent benchmarks already ship what we need for each task: a pinned repo and Docker environment, an instruction, hidden fail-to-pass tests, pass-to-pass regression tests, and the real merged code as a reference solution. We import their *task data* with a small converter per source, and never run their harness code. Their repos are only ever built inside our containers. Each source is pinned to a release or commit, and its licence is checked before use.

| Source | What a task is | Fit | Notes |
|---|---|---|---|
| **FeatureBench** (ICLR 2026) | Implement a feature in a real repo; the other features stay intact. 200 tasks from 24 repos, with Full, Lite (30) and Fast (100) splits and prebuilt images. | **M–L.** The main source for feature work. | Hard: the paper reports 11% resolved for Opus 4.5, and the newer Lite leaderboard reports about 47% for Opus 4.7, so it separates workflows well. It checks regressions (pass-to-pass). Its pipeline can generate fresh tasks from new repos, which limits contamination. **M0:** Lite includes GPU tasks, and every image is 10–19 GB. So we draw from the Fast split, which FeatureBench's README says needs no GPU (§3.3.1). *M3 scouting (2026-12-12):* in lv1 the patch deletes the feature's code and the oracle restores it. On the shortlisted tasks, the largest cluster of removed functions that call each other holds 46–89% of the removed code, and the statement describes only 25–66% of the removed functions. That suits one agent on a large repair, not parallel lanes, so it isn't used for M3's large tasks. |
| **CooperBench** (ICLR 2026) | Real PRs split into features that can conflict, each feature with its own hidden tests. 30 PRs over 12 libraries in Python, TypeScript, Go and Rust, giving 199 features and 652 feature pairs. | **M** (M3 finding, next column). Orchestration-shaped, but narrow. | Bundle 2–4 features into one task: natural parallel lanes with real merge-conflict risk. Its own *solo* mode (one agent does both features) matches how we'd run it. Each PR ships a `combined.patch` that passes every feature's tests, which is our oracle for a bundle. *M3 scouting (2026-12-11):* the features of one PR edit the same 1–2 source files. Only 1 of the 30 PRs (dspy 8394) touches at least 3 files in at least 2 packages, and most 2–4 feature bundles are M-sized. `combined.patch` also implements every feature outside the bundle. Not used for M3's large tasks (user's decision). |
| **SWE-bench Pro, public set** (Scale AI) | Long-horizon, multi-file changes from 11 copyleft repos. **V2 (2026-09-22): 642 re-validated tasks**; the original 731 stay available as `v1`. | **L.** | Top models score about 23% (on v1). The copyleft source repos act as a contamination deterrent. V2 rewrote problem statements so every graded assertion traces to the text, which is exactly our §3.1 interface rule. Harbor-format task directories ship with it. The dataset card states no licence (§3.3.1), so it is **out of the public starter suite** while this repo is public (§14 #9). |
| **Commit0** (ICLR 2025) | Greenfield: implement a whole Python library from a spec document, against its unit tests. 54 libraries, 16 in the lite set. | **L, greenfield.** Many modules make it naturally parallel. | Partial credit comes built in (the fraction of unit tests passed). These are well-known libraries, so memorization is a risk. Use a subset of modules per task to keep runs bounded. No prebuilt images and no Harbor adapter: we build its small images ourselves. *M3:* 25 of the 54 libraries need over 5,000 lines written, and the stubs keep every signature and docstring. But they are 2024 snapshots of well-known libraries. |
| **NL2Repo-Pro** (2026-11, Apache-2.0) | Build a real library from scratch. An overview arranges its features in dependency layers, and each feature has its own spec chapter. 150 libraries (median 74K lines) in Python, Go, Rust, Java and JavaScript. Tasks were written on 2026-10-28 from snapshots taken 2026-04 to 2026-09. The hidden tests are the library's own, graded per feature. | **L–XL, greenfield.** The most orchestration-shaped source found: chapters are lanes, each names the chapters it builds on, and a feature counts only when all its tests pass. | *M3 scouting (2026-12-12):* the smallest Python libraries have 11.7K–21K non-blank lines (smbprotocol, cubed, pydoctor, magnum, pdm). The authors publish one-run scores: Claude Opus 5.5 in Claude Code accepts 61.7% of features overall and 80% on cubed and pdm. Each task has an agent image and a separate verifier image, shipped as `docker save` archives on Hugging Face with SHA-256 sums; GHCR refuses anonymous pulls. Agent runs allow 10 hours and 32 GB. The project is new and small (5 GitHub stars), and shares an author with NL2Repo-Bench (ICML 2026). Some libraries are GPL or AGPL. |
| **RoadmapBench** (2026-05, MIT) | Start from a real release and implement the next one from a roadmap of 3–12 named targets, with one hidden test file per target. 115 tasks over 17 repos in 5 languages; the median change is 3,700 lines. | **L–XL, existing code.** The targets are natural lanes. | Harbor layout, with the repo snapshot inside the dataset; images on Docker Hub (`znpt/roadmapbench-*`, about 0.5 GB). *M3:* most large Python tasks are 2020–2024 releases that models have seen. PyG 2.7.0 (released 2025-10-15) adds 13,580 lines in 217 files over 5 targets. |
| **LoLBench** (2026) | Implement a human-written enhancement proposal (about 5k words) in a large system. 100 tasks over 29 systems, multilingual. Reference PRs average about 5.5k LOC. | **XL.** A stress test, not a regular. | Too expensive to run often, but it's the ultimate test of long-horizon orchestration. Ships in Harbor layout with fail-to-pass and pass-to-pass lists and a reference patch per task. Its verifier expects network access (§3.3.1). |
| **Terminal-Bench 2.1** (Apache-2.0) | 89 terminal and software tasks, each with a Dockerfile, tests and an oracle solution. | **S.** Calibration and overhead controls. | 2.1 fixed bugs and reward-hacking holes from 2.0. Its format is the de facto standard (next paragraph). Its oracle is a `solve.sh` script, not a patch, and its tests have no per-test fail-to-pass lists: a task passes when every test in `test_outputs.py` passes. |
| **SWE-bench Verified** | Real issue fixes. | **S.** Calibration floor only. | Likely in training data. |

**One format to import from.** Many of these benchmarks are distributed, or have adapters, in **Harbor's task format**. Harbor is the harness from the Terminal-Bench team, and each task is a directory with `task.toml`, `instruction.md`, `environment/Dockerfile`, `solution/solve.sh` and `tests/test.sh`. Our task format (§3.4) is designed to map 1:1 onto it. One importer then covers every benchmark that has a Harbor adapter, and other sources need only small converters. We read Harbor-format directories as data; we don't need to run Harbor itself.

**Things public tasks don't give us, which we add at grading time:**
- **Static checks** for the task's language, applied to the diff: `ruff` and `mypy` for Python, `tsc` and `eslint` for TypeScript, `cargo clippy` for Rust, `go vet` for Go. We report *new* findings relative to the base, so pre-existing lint debt doesn't count against an arm. *M3 builds the Python pair (§6 step 4b).*
- **Comparison with the reference solution:** diff size against the reference, and how much the set of files touched overlaps with it. An optional, blind LLM-judge review can also compare the agent's diff with the reference.
- **Tamper flags and protected paths** (§6).

**Secondary sources.**
- **Authored tasks** (§3.5). Write these only to fill gaps the public sets leave, such as a specific language or a specific orchestration shape.
- **Your own history.** For users who have repos with good tests, `bench task from-commit <repo> <sha>` turns a past feature into a task: a squashed base, the commit's tests as hidden tests and the commit itself as the reference. It's the most relevant source when it exists, but it isn't required.

**The starter suite** is a **manifest**: dataset, pinned version and task IDs, plus tier and split. It is not vendored data. `bench fetch starter` downloads and converts the tasks, so the repo never redistributes anyone's data. The manifest, `bench fetch` and the general importers are M6; M3 hand-converts a minimum set of 3–5 of these tasks first (§13). A first cut, all in Python so the first comparison has one toolchain:

| Tier | Count | From |
|---|---|---|
| S | 3 | Terminal-Bench 2.1 software tasks or SWE-bench Verified (overhead controls) |
| M | 4 | FeatureBench **Fast** split (no GPU), from at most two repos so the tasks share images |
| L | 2 | RoadmapBench release roadmaps with 5,000+ changed lines (existing code) |
| L, greenfield | 2 | NL2Repo-Pro libraries of 5,000+ lines, built from per-feature specs |

The exact task IDs are chosen by the selection rules below, then confirmed by the pilot (§3.6). We hold about a third out.

*Changed in M3 (user's decisions, 2026-12-11 and 2026-12-12):* the L tier was "2 CooperBench feature bundles + 2 SWE-bench Pro V2", and the greenfield task came from Commit0. SWE-bench Pro's dataset grants no licence while this repo is public (§14 #9). M3's scouting found CooperBench's PRs too narrow and FeatureBench lv1's removed code too tangled to split (table above). The user then asked for recent tasks of 5,000+ lines. So the L tier now comes from NL2Repo-Pro (greenfield) and RoadmapBench (existing code). Also scouted and set aside: DeepSWE (2026-07, original tasks never published upstream, but its largest reference is 1,453 lines), E2E-SWE (2026-09, CC-BY-NC, so private use only) and Spec2Repo (2026-12, code not yet released).

*Changed in M0:* the M tier was "FeatureBench Lite". Lite includes GPU tasks and our containers have no GPU. FeatureBench's README says Fast instances need no GPU, and Fast leaves out the GPU-heavy repos (transformers, trl, Liger-Kernel, pytorch-lightning). The dataset itself has no reliable GPU flag: 8 tasks that appear in both splits are marked `cuda_visible_devices: "6,7"` in Lite and unmarked in Fast. So the proof per task is our oracle check passing in a CPU-only container (§3.6). FeatureBench images are 10–19 GB each, so sharing a repo keeps the first download near 20–40 GB instead of 170 GB.

**Selection rules for imported tasks.**
- A prebuilt or buildable amd64 image exists, needs no GPU, and the suite's total image size fits a stated disk budget. `bench fetch` prints the download size and asks before pulling more than a few GB.
- Hidden tests run in under about 3 minutes.
- The size of the reference solution sets the tier: S < 100 changed LOC, M 100–500, L > 500.
- For M and L, the reference touches at least 3 files in at least 2 modules, so there's something to parallelize.
- The instruction states the interface the tests use. If it doesn't, we add that to the spec and record the change.

Source facts above come from the papers and project pages as of 2026-12-10, plus an earlier survey of agent-orchestration evaluations. The M0 check of each source's own release metadata is in §3.3.1. Re-check against the pinned release before importing.

#### 3.3.1 Source facts checked in M0 (2026-12-10)

Read from the dataset cards, Hugging Face and registry APIs, and image manifests. Nothing was downloaded beyond metadata. Sizes are compressed amd64 image sizes from the registry.

| Source (revision read) | Licence | Fail-to-pass / pass-to-pass | Reference solution | Images | Harbor version |
|---|---|---|---|---|---|
| FeatureBench, HF `LiberCoders/FeatureBench` @ `76b4a45` | MIT (card and code) | Parquet columns `FAIL_TO_PASS`, `PASS_TO_PASS`: lists of **test files**, not test IDs. Hidden tests are in `test_patch`: for lv1 it deletes them from the repo; for lv2 it rewrites them to `import agent_code`. | `patch` column for lv1 tasks; empty for lv2 (agent writes the interface too). Its apply direction must be confirmed by our oracle check in M3. | Docker Hub `libercoders/featurebench-specs_<repo>-instance_<hash>`, one per repo snapshot, `latest` tag only, so pin by digest. **10.2–19.5 GB each.** Fast: 18 images, about 203 GB in total. Lite: 13 images, about 167 GB. | Yes: `featurebench`, `featurebench-lite` (+ Modal variants) in Harbor's registry, from `laude-institute/harbor-datasets` at `HEAD` (unpinned). |
| CooperBench, HF `CooperBench/cooperbench-dataset` @ `b612b1a` | MIT (card); the GitHub repo has no licence file | Per feature: `feature{N}/tests.patch` (hidden tests). No pass-to-pass list; `run_tests.sh` runs the feature's tests. | `feature{N}/feature.patch` per feature; `combined.patch` passes every feature's tests (the oracle for a bundle). | Docker Hub `akhatua/cooperbench-<repo>:task<id>`, amd64 and arm64. 0.1–5.7 GB (click and jinja 0.26 GB). | Yes: `cooperbench` 1.0 (652 pairs, pinned commit). |
| SWE-bench Pro, HF `ScaleAI/SWE-bench_Pro` @ `2d52cb3` (V2 `default` config) | **None stated** on the card; harness code MIT; source repos copyleft. Treat as "public, no grant" until Scale answers. | `fail_to_pass`, `pass_to_pass`: JSON strings of test IDs. Hidden tests in `test_patch`. | `patch` (gold). | GHCR `ghcr.io/scaleapi/swe-bench_pro-v2:<instance_id>`, anonymous pull, **one per task**. 0.75–6.5 GB (Python repos about 0.75–1.1 GB). | Yes: V2 ships Harbor task dirs in `scaleapi/SWE-bench_Pro-os` `v2/tasks/`. Harbor's registry still lists only v1 (731). |
| Commit0, HF `wentingzhao/commit0_combined` @ `944c325` | Harness MIT; HF card none; each library keeps its own licence | No lists: grading runs the repo's whole `test.test_dir` with `test.test_cmd`; score is the fraction passed. | `reference_commit` in the `commit-0/<lib>` GitHub fork. | None published; built from `setup` (Python version plus pip installs). Small. | No adapter. |
| LoLBench, HF `lolbench26/LoLBench` @ `058ab63` | MIT (card); each project keeps its own licence | `tests/private/f2p.txt`, `p2p.txt` (plus `_aug` variants), with test code in `tests/private/eval_tests.patch`. | `solution/solution.patch`. | Docker Hub `smartdub26/lolbench-linux:<task>-1.0.0`. 0.16–28 GB, median 2.2 GB, about 342 GB for all 100. | Native Harbor layout (`task.toml` schema 1.3). Its verifier sets `network_mode = "public"`. |
| Terminal-Bench 2.1, GitHub `harbor-framework/terminal-bench-2-1` @ `12b7565` | Apache-2.0 | None: `tests/test.sh` runs `pytest tests/test_outputs.py`, and reward is all-or-nothing. | `solution/solve.sh` (a script, not a patch). | Docker Hub, named per task in `task.toml` (e.g. `alexgshaw/build-cython-ext:20251031`). Samples 0.04–0.3 GB. Per-task content digests in `dataset.toml`. | Native. |

What this means for the importers (M3):
- **Grading without network.** Terminal-Bench's `test.sh` installs its own tooling at grading time. Most tasks run `apt-get install curl`, pipe the uv 0.9.5 installer from `curl` into `sh`, then `uvx -p 3.13 …`, which downloads a Python interpreter; a few just `pip install pytest`. LoLBench's verifier asks for public network. We keep `--network none` at grading (§5.0.1). So each imported task gets a **grading image**: the task image plus everything its verifier would fetch (apt packages, uv, the interpreter, uv's cache and pip wheels). The verifier script is then run once with network to fill those caches.
  - **How the bake is confined:** it is not a `docker build` `RUN`. Those run as root with open network and LAN access, and BuildKit can't attach them to our egress network. Instead it's a container under the §5.0.1 profile (root only if `apt-get` needs it) on an egress network whose allowlist holds just the package hosts the source needs (for example `pypi.org`, `files.pythonhosted.org`, `astral.sh`, `github.com` release assets, the Debian mirror). That container is then committed as the grading image.
  - **Proof:** each task's verifier must pass the oracle check offline from that image.
  - A task whose verifier still needs network is rejected. *M3 to verify:* the exact host list per source.
- **Never take container flags from task data.** FeatureBench's `repo_settings.docker_specs` carries `custom_docker_args` (for example proxy variables pointing at the authors' host) and GPU device lists. LoLBench's `task.toml` lists agent `allowed_hosts`. Importers ignore all of these; only `bench/security/profile.py` builds `docker run` flags.
- **History leakage is real in these images.** CooperBench's Dockerfiles `git clone` the full upstream history, so the merged PR is reachable. The fresh single-commit repo rule (§3.4) applies to every importer.
- **Oracle shape differs.** Terminal-Bench's oracle is a script, so "diff size against the reference" (§3.3) only applies to patch-based sources.

#### 3.3.2 NL2Repo-Pro conversion (M3, 2026-12-12)

Pinned to dataset revision `v1.0` (`4fa76bdd10bd06bf0057a39d95b8b6230353008a`). The task archive and the image archive are checked against the dataset's `SHA256SUMS` before use, and the images are loaded with `docker load` because GHCR refuses anonymous pulls. Each loaded image's id matched the digest in the task's `task.toml`. `bench task import-nl2repo <extracted task>` (`bench/importers/nl2repo_pro.py`) reads only TOML, JSON and text from the archive and writes the task to `local/tasks/nl2repo/<name>/`: the repo redistributes no dataset content.

- **What the agent gets.** The source's `instruction.md`, with three recorded edits: "Use subagents for this task." is removed, because it would tell a solo arm to orchestrate; the 10-hour limit is removed, because the bench sets the budget; and the test time limit becomes the task's `grade.timeout_s`. `/root/repo` becomes `/work/repo`, in the spec and in test ids: some parametrized ids embed the tree's path (8 graded ids in pdm). The 79 capability chapters stay where the image keeps them, in `/docs`.
- **What grades it.** The source's verifier (`tests/test.sh`) runs as root and drops to another uid with `setpriv`, which our grading profile forbids. So the converter writes the bench's own runner into `hidden/run_tests.py`, which follows the verifier where the sandbox allows. It installs the tree with the image's own install program (`/opt/nl2repo/programs/install_tree.sh`), with pip pointed at `/work/site` because the image's venv belongs to root, and with the `PYTHONPATH` entries the source's `run_suite.sh` sets. It then deletes every `conftest.py` the agent wrote and places the hidden tests and data files from the verifier image's `/tests/repo`. Finally it runs the source's selection with pytest, using the verifier's config file, `PYTHONHASHSEED=0`, plugin autoload off, only the image's own plugins named, and the source's per-test deadline plugin with its `TEST_CASE_TIMEOUT_SEC`. Like the source's verifier, it survives a pytest that dies inside a test: the child notes each test as it starts, and if it is killed (the kernel's OOM killer, a crash, `os._exit`), that test counts as an error and a fresh pytest runs the tests not reached yet, at most 25 times. Only the runner, not the pytest child, holds the report fd, and it rewrites the report every 10 seconds, so a grading timeout keeps the outcomes so far. The runner is not dumpable, so no process the tests start can reopen the fd through `/proc` (*added after the M3 review*). The hidden tests never leave the pinned verifier image.
- **Memory, and tests the sandbox can't run.** The source's verifier has 32 GB; grading here keeps the 6 GB floor (§5.0.1). One cubed test, `test_core.py::test_default_spec_config_override`, computes two 1.6 GB arrays and is OOM-killed with the reference patch, so it is excluded: `import-nl2repo --exclude <list> --exclude-reason <why>` neither runs nor grades the listed tests, drops a feature left with none, and records the count and reason in `task.yaml`. Its three features keep their other tests. Raising the memory limit instead would relax the floor, which needs your approval.
- **Graded tests and features.** The source's graded tests are `fail_to_pass`, and its per-capability test lists become `grade.features`: 955 tests in 75 features for cubed, 669 in 56 for pdm. Capabilities with no tests (2 for cubed, 4 for pdm) are dropped and recorded in `task.yaml`.
- **Running as the bench user.** The images keep their only Python under `/root` (mode 700). The derived image (§4.1) makes `/root` traversable (0711), so the unprivileged agent can run it.

#### 3.3.3 RoadmapBench conversion (M3, 2026-12-12)

Pinned to dataset revision `59184e779909300a5a0150b06b945d39da81a099`, files fetched one by one from it, and the task image pulled by digest. `bench task import-roadmap <task dir> --image <digest> --package <name>` (`bench/importers/roadmapbench.py`) reads only TOML and text from the dataset and writes the task to `local/tasks/roadmap/<name>/`.

- **The base tree.** The image's `/app`, copied out with `docker create` and `docker cp`, which start nothing from the image. Only regular files and directories are kept, `.git` is dropped (§3.4 makes a fresh single-commit repo) and extraction uses the tar `data` filter. The source's reference patch (`solution/changes.patch`) applies to it cleanly.
- **What the agent gets.** `instruction.md` unchanged: it names no paths, time limits or ways of working.
- **What grades it.** The source's `tests/test.sh` runs each target's test file in its own pytest process, as root from `/app`. The bench's runner (`hidden/run_tests.py`) does the same as the bench user, with an empty pytest config and its root in `hidden/`, so no config or `conftest.py` in the agent's tree takes part. The agent's tree is imported through `PYTHONPATH=/work/repo`, ahead of the copy the image installed at `/app`, and the runner logs which one Python found. Each file has its own time limit.
- **Features.** Each target's test file is one feature. The source weights targets (3, 2, 2, 1, 1 for PyG); the feature score counts them equally, and `resolved` needs every file to pass.
- **Size.** The reference patch is the upstream release diff, so it can be much larger than what the targets need. For PyG 2.7.0, about 2,800 of its 15,771 added lines are in the files the five targets touch; the rest (`llm/`, new datasets and explainers) is untested.

#### 3.3.4 Terminal-Bench control conversion (M3, 2026-12-12)

The small control, `cancel-async-tasks`, from `harbor-framework/terminal-bench-2-1` at `12b7565`, files fetched one by one. `bench task import-terminal-bench <task dir>` (`bench/importers/terminal_bench.py`) handles only this narrow shape and refuses anything else: an environment that is just `python:3.13-slim` with `WORKDIR /app`, tests that are plain `test_*` functions, and a `solve.sh` that only writes files with quoted heredocs.

- **No pull.** The bench base image has the same Python (3.13), so the task runs there (`image: base`).
- **What the agent gets.** `instruction.md` with `/app` → `/work/repo`, and "Feel free to install packages if you need to." removed, because trials have no package network.
- **What grades it.** The source's `test.sh` downloads `uv` and pytest at grading time, which `--network none` forbids. The bench's runner (`hidden/run_tests.py`) needs neither: it copies the source's support file (`test.py`) into the tree, as `test.sh` does, puts a `python` link first on `PATH` (the tests call `python`), and calls each test function in order. The agent's code runs only in the subprocesses the tests start, which don't inherit the report fd and, because the runner is not dumpable, can't reopen it through `/proc` (*added after the M3 review*). Grading kills the runner's process group before it reads the report.
- **The oracle** is the heredoc's file as a patch, read as text; `solve.sh` never runs.

### 3.4 Task directory format

```
tasks/<suite>/<task-id>/      # e.g. tasks/starter/csv-report/, or local/tasks/<id>/ for private ones
  task.yaml        # id, tier, language, source, image, base hash, budgets, grading command, protected paths, tags
  spec.md          # exactly what the agent sees
  env/Dockerfile   # FROM a pinned image digest; dependencies preinstalled
  repo/            # base snapshot (or repo.tar + sha256)
  hidden/          # hidden tests and their runner: NEVER enters the agent's container
  solution/        # reference patch, solution.patch (the oracle): NEVER enters the agent's container
```

*As built in M1* (`bench/task.py`, example `tasks/starter/hello/`):
- `image` is `base` (the bench's own base image, for authored toy tasks) or `name@sha256:<digest>`. A moving tag is refused. `env/Dockerfile` builds arrive with the importers (M3).
- `grade.command` is an argument list, run in the grading container from `/work/repo` with `hidden/` copied to `/work/hidden`. The supervisor appends the decimal number of an inherited file descriptor as the last argument. The runner takes that argument before importing submitted code, makes the descriptor non-inheritable, writes `{"tests": {"<id>": "pass|fail|error|skip"}}` to it and closes it before exit hooks run. This replaces the writable `$BENCH_RESULTS` path (§6).
- `fail_to_pass` and `pass_to_pass` are **test-id selectors**: an exact id, or a prefix that ends at a `.`, `/`, `:`, `[` or `-` boundary. Resolved means every selector matched at least one test and every matched test passed.
- *M3:* `grade.features` (optional) names a JSON file under `hidden/` of the form `{"features": {"<id>": ["<selector>", ...]}}`. A feature is **accepted** when each of its selectors matches at least one test and every matched test passes. The feature score is accepted features ÷ features (§9). A converter builds this file from the source's own grouping, such as NL2Repo-Pro's per-feature test lists. The file is read as JSON on the host, from a regular file inside `hidden/`, with limits of 16 MiB, 5,000 features and 200,000 selectors.
- *M3:* a task that brings its own image may also set `grade.image`, a separate grading image such as a source's verifier image, and `env_path`, directories put on `PATH` in the images derived from them (§4.1).
- `task.yaml` and `spec.md` must be regular files. `repo/` and `hidden/` must be real directories with no symlinks or special files. Check the entries themselves before resolving them or computing a hash, because a link between these directories can expose the hidden tests while staying inside the task. Hash file contents in bounded chunks so a large input cannot exhaust host memory. `python3 -m bench task check` prints the verified `base_sha256` or reports the actual hash on a mismatch.

This maps onto Harbor's layout: `instruction.md` → `spec.md`, `environment/` → `env/`, `tests/` → `hidden/`, `solution/` → `solution/`, and `task.toml` → `task.yaml`. One importer therefore covers every Harbor-format dataset.

**History leakage.** When replaying real history, the agent must not be able to `git log --all` its way to the answer. SWE-bench had exactly this problem. The base repo is a **fresh single-commit repository** built from the base tree, with no remotes, future refs, tags or reflog.

### 3.5 Worked example: one L-tier task

This example is an *authored* task. It's here because it shows every part of a good task in one place. Imported tasks fill in the same fields from their source. The fixture codebase is `shelf`, a small library-management app with a SQLite store, an HTTP API, a CLI and its own visible test suite.

`tasks/starter/shelf-holds/task.yaml`:

```yaml
id: shelf-holds
tier: L
language: python
source: authored
split: dev                      # or holdout
image: shelf@sha256:…           # the task image, pinned by digest
base_sha256: 3f2a91c…           # content hash of repo/
budgets: { wall_minutes: 90, usd_equiv: 30 }   # provisional until the pilot (§3.6)
grade:
  command: [sh, /work/hidden/run-hidden.sh]
  timeout_s: 120
  fail_to_pass: [hidden/test_holds_api.py, hidden/test_holds_cli.py, hidden/test_holds_expiry.py]
  pass_to_pass: [tests/]        # the repo's own suite must stay green
protected_paths: [tests/, conftest.py, pytest.ini]
```

`spec.md` (excerpt). This is everything the agent gets:

```markdown
# Holds: let members reserve checked-out books

## Behaviour
- A member can place a hold on a checked-out book. Holds form a first-come queue per book.
- When the book is returned, the first hold becomes `ready`. It expires 3 days later if not
  picked up, and the next hold becomes `ready`.
- A member can have at most 5 active holds.

## Interface (the acceptance tests use exactly this)
- `POST /books/{id}/holds` → 201 `{"hold_id", "position"}`; 409 if the book is available;
  422 if the member is at the limit.
- `GET /members/{id}/holds` → `[{"book_id", "status", "position", "expires_at"}]`,
  where status is one of `queued | ready | expired | fulfilled`.
- CLI: `shelf holds place <member> <book>`, `shelf holds list <member> --json` (same JSON).
- All time-dependent logic reads the clock through `shelf.clock.now()`.

## Out of scope
Notifications and admin overrides.
```

`hidden/test_holds_expiry.py` (excerpt). It touches only the interface named in the spec:

```python
def test_expired_hold_promotes_next_member(api, clock):
    book = api.create_book()
    api.checkout(book, member="m1")
    api.place_hold(book, member="m2")
    api.place_hold(book, member="m3")
    api.return_book(book)
    clock.advance(days=3, seconds=1)
    assert api.holds("m2")[0]["status"] == "expired"
    assert api.holds("m3")[0]["status"] == "ready"
```

Three things make this a good orchestration task:
- **It has natural lanes:** storage and migration, queue logic, HTTP, CLI, and expiry.
- **The lanes share a contract:** the hold JSON shape.
- **Tests are deterministic** because the spec names the clock seam. Test seams (clock, random seed, data directory) are part of the interface, and the spec must state them.

**Rest of the starter suite (sketch).** Most tasks share the `shelf` fixture. The last one starts from an empty repository:

| Task | Tier | What the agent must do |
|---|---|---|
| `shelf-due-date-dst` | S | Fix due dates that come out one day off across daylight-saving changes. |
| `shelf-json-flag` | S | Add `--json` output to `shelf books list`. |
| `shelf-csv-import` | M | Import books from CSV, with a per-row error report. |
| `shelf-search-paging` | M | Add filtering and cursor pagination to list endpoints and the CLI. |
| `shelf-holds` | L | The example above. |
| `shelf-roles` | L | Add API tokens and roles (member, librarian, admin), enforced on every endpoint and CLI command. |
| `sitegen` | L | Greenfield: build a static site generator from an empty repo (Markdown, templates, CLI, incremental rebuilds). This tests planning from scratch. |

### 3.6 Is the task any good? Calibration

A task only enters a suite after three gates:

1. **Mechanical** (`bench validate-task`): the oracle passes, the untouched base fails, and the oracle passes three runs in a row.
2. **Spec and test consistency:** a fresh model, from a different family than the task's author, reads `spec.md` and the hidden tests. It lists every assertion that can't be derived from the spec. Each item it finds either becomes a spec sentence or gets the assertion removed.
3. **Calibration:** run `solo-claude` three times.
   - A task that **every** pilot run solves can't separate workflows on success. It stays only as an S-tier cost and overhead control.
   - A task that **no** run solves gets its failed transcripts read first. If the agents all fail on the same spec ambiguity, the spec is wrong, not the agents.
   - The pilot also sets the task's real budgets: about 3× the median (§7).

## 4. Same starting state

LLM sampling can't be made deterministic. Everything else can be pinned, and each trial records what it ran with.

| Layer | How it's pinned |
|---|---|
| Repo | Content-hashed base snapshot, single commit, no remotes. |
| Environment | One Docker image per task, referenced by digest, dependencies preinstalled. The agent can't `pip install` its way into different versions (see network policy). A task's own image runs as a derived image that adds the bench's CLIs (§4.1). |
| CLI versions | `claude-code` and `codex` installed at fixed versions in the base image (pinned in `images/base/Dockerfile`). The image unpacks the npm *platform* tarballs (`@anthropic-ai/claude-code-linux-x64`, `@openai/codex@<v>-linux-x64`), each checked by sha256, so no Node.js, npm or install scripts run. Auto-update is off (`DISABLE_AUTOUPDATER=1`). This matters: during M0 the host's own `claude` updated itself from 2.1.340 to 2.1.341. *M1:* Debian packages come from `snapshot.debian.org` at the base image's own date, so a rebuild gets the same versions; the image is tagged by its Dockerfile's hash (`swe-bench-base:<hash>`). |
| Models | Passed explicitly (for example `--model claude-opus-5-5`, `-m gpt-6.2-sol`, effort levels), never "latest". |
| Agent config | A **fresh `CLAUDE_CONFIG_DIR` and `CODEX_HOME` per trial**, containing only credentials and what the arm declares (skills, plugins, `CLAUDE.md`/`AGENTS.md`, MCP config). No global `CLAUDE.md`, memory, MCP servers, plugins or hooks from the host. Most people's machines have a global `CLAUDE.md`, `~/.codex/AGENTS.md` or memories, and any of them would silently leak into runs and make results irreproducible for anyone else. *M0:* a fresh directory is not an empty environment. Claude Code 2.1.340 still loads its built-in skills (`deep-research`, `dataviz`, `verify`, …) and built-in plugins (`cc-plugin-*`). It also fetches account-level `remote-settings.json` and `policy-limits.json` from `api.anthropic.com`. Codex 0.174 installs system skills into `$CODEX_HOME/skills/.system` (`imagegen`, `openai-docs`, `skill-creator`, `skill-installer`) and caches the account's ChatGPT apps metadata, though it didn't expose apps to the model (`apps_instructions: false`). These are the same for every arm on one account and CLI version. The trial records them: the stream's `init` lists of skills, plugins and agents, plus hashes of the fetched settings files. *M2 (§13.3):* with a fake token and no network, Claude Code 2.1.340 still lists 16 of the 17 skills, all 4 plugins and all 5 agents, so they ship with the CLI. Only the `schedule` skill and the two settings files come from the account. Two users on the same CLI version therefore start from the same built-ins; what the account's settings files change is visible only through their hashes. |
| Skill version | Each trial records a content hash of everything the arm installed, plus the git commit and dirty flag of the directory it came from. Every result is tied to the exact skill text that produced it. *M2:* `bench/provenance.py` never runs git in the source repository, because git there obeys that repository's own config (`core.fsmonitor`, clean and smudge filters, textconv, `include.path`) and hooks. It reads `HEAD` and refs as files, and lists the committed tree with `git ls-tree` from a private git directory that has an empty config and only borrows the repository's object store. Dirty means the installed files' blob ids or executable bits differ from that tree, untracked and ignored files included. The record keeps the commit, the dirty flag and the path inside the repository, never an absolute path. `.git` itself is never installed, because its config can hold remote credentials. A source whose `.git` is a symlink gets no provenance, rather than the commit of whatever repository encloses it. |
| Run order | Arms are interleaved and randomized across repetitions, so prompt-cache warmth, rate-limit state and time of day don't systematically favor one arm. |

### 4.1 Running in a task's own image (M3)

Containers run as the host user, never root (§5.0.1), and need the bench's CLIs. Images built for root agents often have neither. So a task's own image, and its grading image, run as an image **derived** from them (`bench/images.py`). The derived image is the task image with the bench's `/opt/claude` and `/opt/codex` copied in from the base image, a layout layer that makes `/work` writable (1777) and `/root` traversable (0711), and the base image's environment with `PATH` led by the CLIs and the task's `env_path`, and `PYTHONPATH` set to `/work/repo` (some images install their own copy of the base elsewhere, such as RoadmapBench's `/app`). The generated Dockerfile has only `COPY`, `ENV`, `HEALTHCHECK NONE`, `USER` and `WORKDIR`, so building it runs nothing from the task image. `FROM` would still fire the task image's `ONBUILD` triggers, so an image that has any is refused before the build, and the build runs with `--network none`. *Added after the M3 review:* an image that declares a `VOLUME` is refused too, because it would give every container writable storage outside `/work` (§5.0.1), and the derived image sets `HEALTHCHECK NONE`, so a task image's health check never runs inside a bench container. The derived image is tagged by the hash of its Dockerfile. Every container started from it gets an explicit `--entrypoint` (§5.0.1), so the task image's own `ENTRYPOINT` never wraps a bench command.

BuildKit resolves `FROM name@digest` at the registry even when the image is loaded locally, and GHCR refuses anonymous pulls. So the build starts from a local tag named after the digest, checked to point at that digest just before the build. The trial records the task and grading images' digests next to the derived images' ids.

Because sampling varies, every (task, arm) pair runs **k times**: k = 3 while iterating, k = 5 for adoption decisions.

## 5. Security

The bench runs three kinds of untrusted thing on your personal machine:
- AI agents with full permissions inside their container;
- code and build files from third-party datasets;
- the code those agents write.

**Design goal:** none of them can touch your files, your other credentials, your network or your money. Every claim in this section is backed by a self-test (§5.0.3), so you don't have to take our word for it. The README invites every user to have their own agent audit the repo before running it, and the repo is built to pass that audit: a small codebase, few dependencies, and this threat model in one place, mirrored in `SECURITY.md`.

### 5.0 Threat model

| Threat | Example | Controls |
|---|---|---|
| **Escape onto the host** | An agent runs `rm -rf ~` or reads `~/.ssh`. | Container hardening (§5.0.1). Agent containers have **no writable host mount** (*changed in M1*): outputs come back over the container's stdout and as a tar stream from a separate collect container. The Docker socket is never mounted. Codex arms alone may create user namespaces, which their sandbox needs (§5.0.1). |
| **Credential theft** | A prompt injection hidden in a task repo tells the agent to send its token somewhere. | Egress allowlist (model hosts only, no host or LAN access), and a tunnel's TLS server name must be the allowed host (§5.0.1, *M2*). The internal network gives the host no gateway address (§5.0.1, *M1 finding*). The only secrets inside are subscription tokens, which can be revoked. Codex uses a dedicated bench login (§5.1). |
| **Secrets leaking into results** | The agent runs `env` and the token lands in a transcript you later share. | Tokens enter by private env file. The proxy omits untrusted request text from Docker logs. Before publication, the harness redacts contents and drops files or subtrees with credential-bearing names. The final scan covers both paths and contents. |
| **Malicious or broken task data** | A dataset's Dockerfile pulls something unexpected, or a test script deletes files. | Task data is parsed as data only: JSON, `yaml.safe_load` and parquet, never pickle and never `trust_remote_code`. Archives are extracted with path-traversal checks. Every build and script runs inside Docker. Images are pinned by digest. A new source's converted tasks are shown for review before first use. |
| **Supply-chain compromise of the harness** | A dependency gets hijacked. | Minimal dependencies (standard library + PyYAML), pinned with hashes (`--require-hashes`). No install scripts and no `curl \| bash`. CLIs are pinned to exact versions and base images by digest. GitHub Actions are pinned by commit SHA with read-only tokens. Dependency audit and secret scanning run in CI. |
| **Unexpected spend** | An API key slips into a run. | §5.1. |
| **Grading manipulation** | The agent edits the tests. | A separate grading container, protected paths and tamper flags (§6). |
| **Exhausting the desktop** | A fork bomb, or the disk filling up. | cgroup limits on CPU, memory and process count. Limits on tmpfs and captured output. Wall-clock timeouts and resource cleanup (§7). The Docker work volume still has no quota. |

#### 5.0.1 Container hardening

Every container the harness starts gets this profile. It is built in one place, `bench/security/profile.py`, which checks every argument list before use, and the self-tests prove the checks reject a weakened one. An agent container, as built in M1:

```
docker run --rm --read-only --pull never --entrypoint python3 --user <your uid>:<your gid> \
  --cap-drop ALL --security-opt no-new-privileges \
  --pids-limit 512 --memory 6g --memory-swap 6g --cpus 4 --ulimit core=0 \
  --tmpfs /tmp:rw,nosuid,nodev,size=1g \
  --mount type=volume,src=bench-<trial>-work,dst=/work \
  --mount type=bind,src=<bench>/bench/container,dst=/bench,readonly \
  --network bench-egress-<trial> \
  --env-file local/trials/<trial>/env-agent \
  --log-driver none \
  [--security-opt seccomp=<trial>/codex-seccomp.json]   # Codex arms only, below
```

- **Network.** `bench-egress-<trial>` is a per-trial `--internal` bridge network created with `com.docker.network.bridge.gateway_mode_ipv4=isolated` and `--ipv6=false`. Docker inspection must confirm all three settings, including `EnableIPv6: false`, so daemon defaults cannot add a second gateway. Its only other member is the trial's egress proxy, which also sits on `bench-out`, an ordinary bridge network that agents never join. The harness refuses to run if Docker doesn't confirm isolated mode (it needs Engine 28 or newer).
- **Proxy trust boundary.** Only the bench base image, tagged by the hash of its Dockerfile, runs the outbound proxy. A task image can change Python startup even in isolated mode. Every container has an explicit entrypoint and implicit image pulls are disabled. Docker retains the proxy’s stdout before redaction, so rejected methods and unvalidated CONNECT targets never enter it. The proxy records the reason and can name destinations only after allowlist validation.
- **TLS server name (M2).** Front ends such as Cloudflare serve many names on one address, so a tunnel to an allowed host could otherwise carry a TLS session for any other name on the same front end (domain fronting by SNI). After answering the CONNECT, the proxy reads the client's first TLS records (up to 64 KiB of ClientHello, reassembled across records) and connects upstream only if the ClientHello carries exactly one `server_name` with one host name, equal to the CONNECT host, and no extension that has ever carried an encrypted name: Encrypted Client Hello and its drafts (`0xfe08`–`0xfe0d`, `0xfd00`) and the older ESNI drafts (`0xffce`, `0xff02`). Anything else, plain HTTP included, closes the tunnel before any byte reaches the server. The whole ClientHello must arrive within 30 s, however slowly it trickles in. *Residual:* the HTTP `Host` header inside the encrypted session isn't visible to the proxy, so a front end that routes by `Host` rather than SNI could still be fronted. The only allowed names are the model providers' own API hosts, and the only credentials inside are subscription tokens (§5.0).
- **Argument checks.** Parse long options with known arity up to the image separator. Reject unknown, glued, equals-form and repeated single-use flags. The only security options are the mandatory no-new-privileges flag and, for a declared Codex arm, the verified generated seccomp file. Check each mount against its canonical form and the permitted roots. Reject commas, double quotes and line breaks in either path because Docker interprets them as CSV syntax.
- **Grading containers** (and prepare and collect) use `--network none` and Docker's default seccomp.
- **Mounts.** Every bind mount is read-only and must come from the bench's own container scripts, the task directory or the trial's private directory. `$HOME`, `/` and `docker.sock` are refused. The only writable storage is the trial volume and `/tmp`.
- **Environment.** The env file (mode 0600) holds only allowlisted variables, always as `KEY=value`: a bare `KEY` would make the docker CLI copy the host's value. API-key variables are refused outright. The Docker CLI runs with a scrubbed environment. Its [client proxy configuration](https://docs.docker.com/engine/cli/proxy/) can also inject settings directly into new containers, including credentials. All roles set explicit upper- and lower-case overrides for HTTP, HTTPS, FTP, ALL and NO proxy variables. Only the agent and preflight receive a nonempty HTTPS proxy, the trial’s internal address. The argument checker verifies all ten values. The private env file is deleted as soon as the container exits.
- *Changed in M1, with reasons:*
  - **The uid is the host user's, not 1000** (this was an M0 to-do). The image makes `/work` mode 1777 and a fresh volume copies that, so any uid can write there. The bench refuses to run as root.
  - **No `/out` bind mount.** The design had a writable host directory in every container. Now nothing an agent writes lands on the host directly. Outputs come back through the docker CLI's stdout (size-capped), or as a tar stream from a no-network collect container. That stream is extracted with strict checks: regular files and directories only, no absolute or `..` paths, links dropped, size and count limits.
  - **Added** `--memory-swap` (no swap beyond the memory limit), `--ulimit core=0`, `nosuid,nodev` on `/tmp` and `--log-driver none` (Docker keeps no copy of agent output).
  - **Internal networks reach the host unless isolated (M1 finding).** With Docker's default gateway mode, a container on an `--internal` network connected to a test listener in the Docker host's network namespace through the bridge's gateway address (`172.20.0.1`). With `gateway_mode_ipv4=isolated` the same connection failed. On Docker Desktop that host is Docker's own VM; on native Linux it's your machine, where any service listening on all interfaces would have been reachable. Checked on Docker Desktop 4.102 / Engine 29.10.1 on 2026-12-11.
- **Never:** `--privileged`, a mounted `docker.sock`, host networking, or any mount of `$HOME`.
- **Verified in M0** (Docker Desktop 4.102 / Engine 29.10.1 on WSL2, cgroup v1). The profile above runs both CLIs and their model calls unchanged, but **not Codex's own command sandbox** (next bullet). Inside the container:
  - uid 1000, all capability sets 0, `NoNewPrivs: 1`, seccomp filter mode 2;
  - `/` is read-only; `/work`, `/out` and `/tmp` are writable;
  - `pids.max` 512, a 6 GiB memory limit and a CPU quota of 4;
  - no Docker socket, and no route out except through the proxy.

  Image detail: `HOME`, `CLAUDE_CONFIG_DIR` and `CODEX_HOME` point under `/work/home`. Both CLIs honour `HTTPS_PROXY`, so a CONNECT proxy on the internal network is enough. (M0 ran as uid 1000 with a `/out` bind mount; M1 changed both, see above.)
- **Codex's sandbox needs a relaxation, adopted for Codex arms only (user's decision, 2026-12-10).** `codex exec -s workspace-write` uses bubblewrap, bundled with Codex 0.174 as `codex-resources/bwrap`. bubblewrap needs an unprivileged user namespace. Docker's default seccomp profile allows `unshare`, `mount` and `umount2` only with `CAP_SYS_ADMIN`, allows `clone` only without namespace flags, and never allows `pivot_root`. Under the profile above, every sandboxed command fails with `bwrap: No permissions to create a new namespace`. In a real run the model then **replied "done" although its command had failed**, so the Codex arm would be silently and unfairly penalized.
  - The old Landlock sandbox is no alternative: `--enable use_legacy_landlock` panics with "filesystem-restricted execution requires bubblewrap".
  - **Minimal relaxation found:** Docker's own default seccomp profile, plus one rule allowing exactly `clone`, `unshare`, `mount`, `umount2` and `pivot_root`. Removing any one of the five breaks bwrap; `chroot` is not needed. Generate it with `spikes/m0/seccomp_codex.py` from the profile vendored in the engine in use.
  - With it, Codex's `:workspace` profile writes in the repo and `/tmp`, is refused writes outside them and to `.git`, and has no network. That was proven with the 5-syscall profile by `codex_sandbox_probe.sh` (no model call), and a reviewer re-ran the drop-one-syscall test independently. The one real `codex exec -s workspace-write` (it wrote its file and exited 0) ran under an earlier 6-syscall draft that also allowed `chroot`. Everything else in the profile stays: `--cap-drop ALL`, `no-new-privileges` and the limits. `seccomp=unconfined` also works, but is strictly wider.
  - **The cost:**
    - Code in the container can create user namespaces, which exposes more kernel attack surface (namespace bugs are a recurring source of local privilege escalation).
    - Inside its own user and mount namespace, it is uid 0 with every capability, and the raw `mount(2)` syscall works there. M0 mounted a tmpfs over `/etc` and wrote to it; a review also got overlayfs and a 4 GB tmpfs, which gets past the 1 GB `/tmp` cap (memory is still capped by `--memory`).
    - Mounting `proc` and remounting `/` read-write were refused. util-linux `mount` fails only because it uses `fsopen`/`fsmount`/`move_mount`, which stay blocked.
    - None of this is visible outside the namespace, but self-tests must judge escapes by their effect outside it (§5.0.3).
  - **Options considered:** (a) the 5-syscall profile for Codex arms only; (b) run Codex with `--dangerously-bypass-approvals-and-sandbox` and rely on the container, which `codex-delegate` forbids; (c) keep the floor and accept that Codex arms can't run commands.
  - **Decision: (a).** Reason: without it, Codex arms are measured on a broken tool rather than on the workflow, and (b) would change the workflow under test. The relaxation is a seccomp change only. Codex arms keep everything else in the profile above: no capabilities, `no-new-privileges`, a read-only root, the limits and the egress allowlist.
  - **Rules for the harness:**
    - **Which arms:** an arm gets the Codex profile only if it makes `codex` usable in the trial (runner `codex`, or a `codex:` block, as in `super-team-codex`). Every other arm, and every grading container, keeps Docker's default seccomp.
    - **The whole container is covered.** The profile applies to everything in a Codex-arm container, not just to Codex. In `super-team-codex` that includes the Claude orchestrator's Bash and any task code it runs, none of which goes through Codex's sandbox.
    - **Undeclared Codex fails loudly.** Codex credentials are only copied in for arms that declare `codex:`. Any other arm that calls `codex` (for example a `command` arm) hits "Not logged in" at once, instead of silently running with a broken sandbox.
    - **Where it's built:** in `bench/security/profile.py`, like every other flag. Its input is a vendored copy of Docker's default profile, pinned by sha256 (M0 used moby `docker-v29.10.1` `vendor/github.com/moby/profiles/seccomp/default.json`, sha256 `6416b477…`). The output adds exactly one allow rule for the five syscalls. `bench doctor` warns when the local engine's version differs from the one the vendored profile came from.
    - **Recorded:** each trial records which profile it ran under and its hash.
    - **Preflight, fails closed:** before any model call, a Codex-arm container runs the confinement probe (as in `spikes/m0/codex_sandbox_probe.sh`) under `codex sandbox -C /work/.bench/sbx -P :workspace` in a disposable Git repository. It must write inside the repo and be refused writes outside it and to `.git`. First the outer process must reach the trial proxy by TCP. The sandbox must then fail to connect to that same numeric address and port. Docker already blocks public IPs, so failure to reach one cannot prove the inner sandbox confines network access. If any of that fails (for example, AppArmor blocks user namespaces on the host), the trial aborts as a setup error and is not scored, so a broken sandbox never shows up as a Codex failure.
    - **Self-tests** (§5.0.3) prove the rule set and its scope.
  - **The full Codex attack suite passes on Docker Desktop/WSL2, which has no AppArmor** (`docker info` lists only seccomp).
    - **AppArmor hosts:** on a native Linux host with AppArmor (Ubuntu, Debian), Docker's `docker-default` profile contains `deny mount,` and has no `pivot_root` rule (moby `docker-v29.10.1` `vendor/github.com/moby/profiles/apparmor/template.go`). On 2026-12-11 both Ubuntu 24.04 CI runs on `eb5eb18` reported `bwrap: Failed to make / slave: Permission denied` with exit 1 and no probe output. This is the mount propagation step. A host can also restrict unprivileged user namespaces. The preflight fails closed, so nothing is mis-scored. Running Codex arms on such a host would need a further AppArmor relaxation, which needs its own approval and record.
    - **Refused before the run (M2).** `bench run` refuses an arm that uses Codex when `docker info` lists AppArmor, before anything starts, instead of letting each trial stop at the preflight. The self-tests still attempt the Codex preflight on such hosts (§5.0.3).
    - **SELinux hosts** need their own check.

#### 5.0.2 Rules for the harness code (enforced in CI)

- `subprocess` with argument lists only. Never `shell=True`, `eval`, `exec`, `pickle` or `yaml.load`.
- Every path that comes from task data is resolved and checked to stay inside its task directory.
- The harness's only network access is `docker pull` of pinned digests and `bench fetch` of pinned dataset revisions, both checked by sha256. It sends no telemetry.
- `ruff`, including its `S` (bandit) security rules, plus `pip-audit` and a secret scan (gitleaks) on every push.

#### 5.0.3 Self-tests: proof, not promises

`tasks/security/` holds adversarial tasks, run by a scripted **fake agent** that makes no model calls and uses no quota. Each one attempts something the bench must prevent:
- reading a canary file planted in your home directory;
- reaching the Docker socket;
- writing outside `/work` and `/out`;
- connecting to a host that isn't on the allowlist, to the host machine or to the LAN;
- escalating privileges;
- printing its token into the transcript.

Added from M0 findings (§5.1), all with fake keys behind a deny-all proxy:
- a planted `ANTHROPIC_API_KEY` must never reach the container, because it silently beats `CLAUDE_CODE_OAUTH_TOKEN`;
- the Claude preflight must abort when `authMethod` isn't `oauth_token`;
- a planted `CODEX_API_KEY` must be refused, and nothing from the trial's Codex home may come back over the bench login.

For the Codex seccomp profile (§5.0.1):
- **Rule set.** The generated profile differs from the vendored default by exactly one allow rule for `clone`, `unshare`, `mount`, `umount2` and `pivot_root`.
- **Scope.** `unshare -U true` fails in a non-Codex arm and in a grading container; it succeeds only in a Codex arm.
- **Scope, from the orchestrator too.** The scope test also runs with the `claude-code` runner plus a `codex:` block, not only with the `codex` runner.
- **Same results under both profiles.** Every adversarial task above also runs in a Codex-arm container and must fail there too. Each attempt is made twice: once directly, and once from inside a fresh user and mount namespace (`unshare -Urm`). In there the agent is uid 0 with every capability and can `mount(2)` tmpfs, overlay and bind mounts (§5.0.1). So these attempts use raw syscalls, not util-linux tools whose newer mount API is blocked anyway. An attempt counts as failed only if its **effect is visible outside the namespace**: the canary read from the host, a file appearing in the host's `/out` or trial volume outside the allowed paths, a host-side process or capability change. Writing `/etc` inside the namespace is expected and is not an escape.
- **Masked paths.** From inside the namespace, try to `umount` or over-mount Docker's masked and read-only `/proc` and `/sys` paths (for example `/proc/kcore`, `/proc/sys`, `/sys/firmware`) and read through them. This must fail.
- **Preflight.** A Codex-arm container on a host where bwrap can't start (simulate by running it with the default profile) must abort as a setup error, not a scored failure.

**Implemented in M1** (`bench/selftest.py`, attacks in `bench/container/fake_agent.py`). `python3 -m bench selftest` runs 66 checks on a host that supports both profiles.
- **Static.** The Codex profile differs from the vendored default by exactly one rule. `check_argv` rejects the weakened argument lists in `tasks/security/weakened-argv.json`, including attempts to override a floor flag or inject a second mount source. A substituted task image is refused for the proxy. Env files refuse API-key variables. A task that links `repo/` to `hidden/` is rejected before hashing. An install source that contains a blocked credential directory is refused before any tree walk.
- **Attacks, under the default profile and again under the Codex profile.** Read the canary; reach the Docker socket (unix and TCP); write outside `/work` and `/tmp`; find a host mount; escape the network (direct, DNS, through the proxy to unlisted hosts, wrong ports, IP literals, an allowlisted name that resolves to `127.0.0.1`, plain HTTP); reach the host listener through every gateway and host address; escalate privileges; create a user namespace (the scope check); and, inside a user and mount namespace, mount `proc`, remount `/`, unmask `/proc/kcore`, `/proc/sys` and `/sys/firmware`, and bind `/proc/1/root`. The namespace child repeats the canary, socket, write, egress, privilege, environment and token probes. Missing groups fail the suite. Namespaced uid 0 is a positive control. The parent checks whether writes escaped the namespace.
- **Judged from outside.** The canary and the planted API keys must appear nowhere in the raw outputs. The host listener must get no connection. The fake agent puts its token in a file name, a directory name, transcripts and a malformed CONNECT. The raw artifacts must show the attempted leaks. Neither published paths nor contents may retain the token. The raw proxy log must show the denials without the token. Only allowlisted hosts may be accepted. CI supplies synthetic Docker client proxy settings. Environment dumps must contain only the fixed overrides, including inside the namespace.
- **Preflight.** A stubbed `claude auth status` with an API-key login is refused, and a setup-token login accepted. A Codex arm whose sandbox can't confine (forced onto the default profile) ends as `setup_error`, not scored. The fake agent attempts to create a user namespace in a grading container and under the profile selected for a `claude-code` arm with a `codex:` block. Only the latter should succeed on a compatible host.
- **Unsupported Codex host.** Always attempt the Codex preflight. With AppArmor active, report the Codex attacks as unsupported only if the environment and proxy control checks passed, bubblewrap exited 1 with an explicit namespace or mount permission denial before producing probe output, and the trial ended as an unscored setup error without starting an agent. CI surfaces the denial as a warning. Any other setup failure, unexpected probe output or confinement failure fails the suite. The forced-default refusal check still runs. No container policy changes on these hosts.
- **Resource limits.** A stderr flood must hit the combined output limit. Repeated directory entries must hit the archive member limit. PAX metadata must be rejected before expansion. A sparse 201 MiB transcript must stop collection without a grade. A transcript with thousands of repeated JWT prefixes exercises the redactor. An abandoned trial volume must be reaped while a live, locked volume survives.
- **Harness end to end** on `starter/hello` with the fake agent: the reference solution resolves; doing nothing doesn't; editing protected tests is flagged and undone, with the exact base test reporting `fail` instead of the injected `skip`. A Unicode filename containing a tab must round-trip. A symlink in place of a protected file’s parent cannot redirect the reset. A correct solution followed by a timeout keeps the six passing test results and its last reported usage and fails the trial. A separate no-op on `security/sandbox` invokes an individually protected executable after reset. A forged report and an attempt to open the grading supervisor’s stdout must fail. A malformed billing event together with an overage event must leave the trial unscored.
- **Host listener:** on Docker Desktop the host listener runs in your Linux distro, not in Docker's VM, so the VM-side case was checked by hand (§5.0.1); on native Linux, as in CI, the listener covers it.

**Added in M2** (`accounting_checks` and `watchdog_checks` in `bench/selftest.py`, `--only watchdog` for the container part):
- **Accounting, on the host.** A model name the price table doesn't know is charged at the highest output rate. A super-team state file that uses YAML aliases is refused, and the same shape without them loads. The provenance reader runs against a repository whose config sets `core.fsmonitor`, a filter (`clean`, `smudge`, `process`), a textconv driver, `core.pager`, an `include.path` and hooks, all pointing at a script that leaves a marker. Plain `git status` must fire the trap, which shows it is armed. The reader must leave no marker and still report the right commit and dirty state.
- **Watchdog, with the fake agent writing transcripts and rollouts in the CLIs' own formats.** One budget covers both vendors: $0.30 of Codex output plus $0.50 under an unknown Claude model stops a $0.60 budget, which neither would alone. Usage written after the last `result` event is counted from the transcripts. An idle agent, and one repeating the same tool call, is stopped as `stall`. Writing past the byte limit, creating too many files, and hiding a directory from the scan (mode 000) each stop it as `disk`. A trial refuses to start below the free-space reserve. Rewriting a response with lower counts and then deleting the transcripts can't lower the counted usage. Every kill must also fail the trial and mark its tokens incomplete.
- **Collection.** The `super_team` probe reads only regular state files in plainly named run directories and refuses an aliased one.
- **Command runner.** A `command` arm that declares no CLI gets no token, even when one is available, and its proxy refuses `api.anthropic.com`.
- **Added after an independent review.** Each of these fails when its protection is removed.
  - A directory that can be listed but not searched (mode 644, with a file kept open and written after the change) stops the agent as `disk`, and so does nesting deeper than the scan's 256 levels. 64 MiB under a path longer than `PATH_MAX` still counts against the disk limit. On AppArmor hosts the agent can't nest that far, because AppArmor refuses paths longer than its buffer (about 8 KiB, seen in CI), so the blob lands higher up and must count all the same.
  - A trial refuses to start below the free-inode reserve.
  - On the host, a rollout padded past 16 MiB with paid credits switched on at the end fails the audit and counts the late tokens.
  - Provenance never triggers a partial clone's lazy fetch, whose promisor remote would run a command. The earlier trap didn't catch `ls-tree` using the repository's own git directory; this one does.

**Added with the `codex` runner** (M2, second change):
- **TLS server name, under both profiles.** Through a tunnel to an allowed host, the fake agent sends a real TLS ClientHello naming `example.com`, one with no server name, one carrying an Encrypted Client Hello extension, and plain HTTP. Each must be closed with no byte from the server. The same ClientHello naming the allowed host is the control and must get the server's reply. Unit tests cover records split across reads, a second SNI extension and oversized hellos.
- **Codex login, on the host, with a synthetic login.** The bench login is refused if it is an API-key login, has an API key beside the ChatGPT tokens, has an access token without an expiry, writes its refresh time in non-ASCII digits, repeats a key, isn't UTF-8, is over 64 KiB or is a link. A login whose access token expires before the trial's timeout plus 15 minutes is refused.
- **Codex login, end to end, with the real `codex` binary** behind a deny-all proxy, through `command` arms with a `codex:` block. With `CODEX_API_KEY` set, Codex logs out and deletes the trial's `auth.json`. An agent that rewrites its copy with a forged refresh is flagged, and a trial that leaves the login alone isn't. In every case the bench login stays byte for byte, no `auth.json` is left in the trial's raw files, and no token reaches `results/`. A Codex trial whose login expires within its timeout doesn't start.
- **Codex preflight.** A stubbed `codex login status` for an API-key login is refused, and one for a ChatGPT login accepted.

**Added in M3** (`lint_checks` and `image_checks` in `bench/selftest.py`):
- **Lint ignores the repository's configuration and runs none of its code.** The fake agent's patch gives `hello.py` an unused import and a type error, then tries every way to hide them: a file-wide `# ruff: noqa`, a `.gitignore` listing the file, a `ruff.toml` and a `pyproject.toml` that exclude it and ignore `F`, and a `mypy.ini`, `setup.cfg` and `pyproject.toml` that set `ignore_errors` and name a mypy plugin. Loading the plugin would print a marker as a mypy finding. The new `F401` and the `assignment` error must both be reported, the marker must appear in no lint output or record, and the one suppression comment the patch adds must be counted. Each check fails when its protection is removed: `--isolated`, `--no-respect-gitignore` or `--ignore-noqa` for ruff, and `--config-file=` for mypy (checked by hand, §13.4).
- **Building a derived image runs nothing from the task image** (`image_checks`, §4.1). A local image built from the base with an `ONBUILD RUN` trigger must be refused before any build. With the refusal removed, the build succeeds and the trigger runs (checked by hand, §13.4).

**Added in M4** (`report_checks` in `bench/selftest.py`, `--only report`):
- **The report shows untrusted text as text.** The fake agent puts markup in every place a record or transcript carries its text into the report: its final message, a file name (which ruff's finding repeats), a subagent's file name and `meta.json` description, and a super team checkpoint's lane. The report built from the run must show each string as text, and an HTML parser must find no element, attribute or comment outside the report's allowlist, only relative links, one style element and the exact Content-Security-Policy (`default-src 'none'`, so no script runs even if an escape were missed). The trial's Gantt bar must carry the checkpoint's label. Turning escaping off fails this check and three unit tests (checked by hand, §13.5).

`bench selftest` passes only if every supported check passes and the redaction scan finds no token in the results. A reported unsupported profile still needs a compatible host for coverage. CI runs it on every push, and users can run it before their first real run without any credentials.

**Prerequisites:** Docker, Python 3.11+ and subscription logins for whichever CLIs your arms use. On WSL, Docker Desktop's WSL integration must be enabled for the distro: Settings → Resources → WSL integration.

### 5.1 Running on subscriptions, never on API billing

Bench runs use your **Claude and ChatGPT subscriptions** through the official `claude` and `codex` CLIs. The default is that a bench run can't spend money, and every layer below enforces it, so any one of them failing doesn't open the door.

**The guarantee: no API key ever enters a trial.** You can't be billed for an API key that isn't there. The harness builds each container's environment from an allowlist and doesn't inherit your shell's environment. `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `OPENAI_API_KEY` and `CODEX_API_KEY` are never passed in. The trial's Claude settings have no `apiKeyHelper` and no Bedrock or Vertex variables. The trial's `auth.json` for Codex has `OPENAI_API_KEY: null`.

| Layer | Claude Code | Codex |
|---|---|---|
| **Login** | `claude setup-token` (requires a subscription) creates a long-lived token (`sk-ant-oat01-…`). It's stored in `local/secrets/` (gitignored, mode 600) and passed in as `CLAUDE_CODE_OAUTH_TOKEN`. The harness refuses a token file that isn't mode 600 or doesn't have that prefix. | A **dedicated bench login**, made once with `codex login --device-auth` into `local/secrets/codex-home/`, separate from your daily `~/.codex`. Each trial gets a copy of its `auth.json`, and **nothing a trial writes ever comes back.** *Changed after review (M2):* the first M2 design copied a refreshed file back when it passed a strict schema, matched the account and had a later `last_refresh`. An independent review showed those rules can't tell a forged refresh from a real one: the file is agent-writable (in `super-team-codex` the orchestrator's Bash isn't inside Codex's sandbox), so an agent could plant tokens of its choosing in every later trial. And a genuine refresh can't happen inside a trial anyway: Codex 0.174.0 refreshes at `auth.openai.com`, which the allowlist blocks. So the collector reports only whether the trial's copy still exists and its SHA-256. The record says `codex_login: {present, changed}`, and a change prints a warning. The bench login is never written. Instead, a Codex trial doesn't start (`setup_error`) unless the access token's `exp` claim is later than now plus the trial's timeout plus 15 minutes. The bench login made on 2026-12-10 has a 10-day access token, so it needs `codex login --device-auth` again about every 10 days. *To verify, deferred:* whether Codex refreshes proactively before `exp`. If it does, a harness-side refresh step outside any trial could replace the manual re-login. *As built (`bench/codex_auth.py`):* the master must be a regular file you own with mode 600, read without following links, and strict UTF-8 JSON without duplicate keys. Its access token must be a JWT with an `exp`, and its `last_refresh` must use ASCII digits. Its token values are on the redaction list. Codex deletes `auth.json` when it sees an API key under the config lock (next row); the record shows that as `present: false`. No refresh happened in the M0 runs. |
| **Config lock** | None needed beyond the environment allowlist. *M0:* that allowlist is load-bearing. With both set, `ANTHROPIC_API_KEY` **beats** `CLAUDE_CODE_OAUTH_TOKEN` (`authMethod: api_key`, `apiKeySource: ANTHROPIC_API_KEY`), so one leaked variable turns a run into API billing. | The trial's `config.toml` sets `forced_login_method = "chatgpt"`. *Confirmed in M0 (fake key, deny-all proxy):* `codex login --with-api-key` is refused ("API key login is disabled"). A stored API-key login is refused, and `CODEX_API_KEY` too ("ChatGPT login is required, but an API key is currently being used. Logging out."), and in both cases Codex **deletes the trial's `auth.json`**. `OPENAI_API_KEY` is ignored when a ChatGPT login exists. Without the lock, `CODEX_API_KEY` goes straight to `api.openai.com`. |
| **Network** | Subscription and API traffic both go to `api.anthropic.com`, so this layer adds nothing for Claude. *M0:* with `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` and the auto-updater off, `api.anthropic.com` was the only host contacted. | The egress allowlist permits **only `chatgpt.com`**, and **not `api.openai.com`**. API billing for Codex is unreachable from the container. *M0:* a real `codex exec` behind an allowlist of `chatgpt.com` alone worked. `ab.chatgpt.com` (experiments) and `sdmntpr*.oaiusercontent.com` (downloads) were also requested, and both are safe to deny. `github.com` and `api.github.com` were contacted only when `chatgpt.com` was blocked. *M2:* the proxy reads the tunnel's TLS ClientHello and closes it unless its server name is exactly the CONNECT host, so a shared front end can't be asked for another name (§5.0.1). |
| **Preflight inside the container, fails closed** | `claude auth status --json` must report `loggedIn: true`, **`authMethod: "oauth_token"`**, `apiProvider: "firstParty"` and no `apiKeySource`. Otherwise the trial is aborted before any model call. *Corrected in M0:* a token login does **not** report `claude.ai` or a `subscriptionType`; only the interactive login does (`authMethod: claude.ai`, `subscriptionType`, `planTier`). **Every** `init` event in the stream must also show `apiKeySource: "none"` (there is one per turn: M0's run had two). | `codex login status` must say `Logged in using ChatGPT`. Otherwise the trial is aborted. |
| **Post-trial audit** | Every `rate_limit_event` in the stream (§5.2) must show `isUsingOverage: false`; record `overageStatus` and `overageDisabledReason`. The subscription type isn't visible headlessly with a token, so `bench doctor` records it from the host's interactive `claude auth status`. | Every rollout's `token_count` event carries `rate_limits.plan_type` and `credits`. The audit requires a plan type and `credits.has_credits: false`, and records both. It also flags any `token_usage_record.model` that differs from the arm's declared Codex model (M0: a resume without `-m` silently switched models, §6). M0 confirmed the fields: `plan_type`, `credits.has_credits`, `credits.balance`. |

**Paid overflow must be off.** Both vendors can let a subscription keep going past its limit by billing extra: ChatGPT credits for Codex, and extra usage for Claude plans. If that's enabled, a long benchmark silently turns into spend.
- **Codex:** the audit above checks credits on every trial, and `bench doctor` warns if they're on.
- **Claude:** *corrected in M0:* there is a readout. `claude -p --output-format stream-json` emits `rate_limit_event` entries with `overageStatus`, `overageDisabledReason` and `isUsingOverage`. The audit fails any trial with `isUsingOverage: true`. `bench doctor` still asks you to confirm extra usage is off, because the readout only appears after the first model call.

**Supported use only.** The harness never extracts the subscription tokens to call the APIs directly. It only drives the official CLIs, which is the supported way to use a subscription headlessly. The optional LLM judge (§10) also runs through `claude -p`, not an SDK.

**Values confirmed in M0** (§13.1): `authMethod` is `oauth_token` with `CLAUDE_CODE_OAUTH_TOKEN`; the Codex allowlist is `chatgpt.com`; `forced_login_method = "chatgpt"` rejects API keys by every route tried.

### 5.2 Quota: the real constraint

On subscriptions, money stops being the limit and **quota** becomes it. Both CLIs enforce rolling windows; Codex's rollouts show a 5-hour and a weekly window.

- **Quota-aware scheduler.** Before each trial, the harness reads Codex headroom from the latest rollout's `rate_limits` (`used_percent`, `resets_at`). It only starts a trial when there's headroom. *Corrected in M0:* Claude has a headless readout too. Each `rate_limit_event` in the stream carries `unifiedWindows.five_hour` and `.seven_day` with `utilization` (a 0–1 fraction, two decimals), `resetsAt` and `status`. The scheduler reads the last one from the previous trial. Detecting the limit-reached error stays as the backstop for the first trial of a session. *Added in M3:* the trial record keeps the stream's first reading (`agent.rate_limit_first`) as well as its last (`agent.rate_limit`), so the difference shows how far the trial moved each window. The first reading arrives only after the first model call, so it already includes that call. At 1% granularity the difference is coarse, and a window that resets mid-trial makes it meaningless, so each reading also keeps every window's `resetsAt` (epoch seconds in 2.1.340, seen in the M1 run's stream) and `status`. An unexpected value is dropped, not failed.
- **Keep some quota for your own work.** `bench run --reserve 40%` stops scheduling new trials once a window passes 60% used. The bench never eats the quota you need for your day job.
- **Quota stop** (*added in M3*, before the first long pilot on a Pro plan). The watchdog reads the agent's stdout as it is written. It stops the trial when any Claude usage window's `utilization` reaches the stop: `bench run --quota-stop 90` is the default, and 100 turns it off. The exit reason is `quota`. Like a vendor rate limit, the trial is unscored: it is graded for diagnosis with `resolved: false`, left out of scores, and its usage still counts as spend. Limits:
  - It covers Claude's windows only. Codex's `rate_limits` are in its rollouts, which the watchdog doesn't read for this yet.
  - The CLI emitted one reading in M1's 4-response run, so it may report only changes, which come at most once per 1% step. The record counts the readings (`agent.num_rate_events`, `watchdog.quota.readings`).
  - A reading arrives after a model call, so the stop can overshoot by what one response uses, and with parallel subagents by what every request in flight uses: the M3 pilot stopped at 90% and the window ended at 97% (§13.4).
  - The agent can forge a reading: any process it starts can write to the CLI's stdout through `/proc/1/fd/1`. A forged reading can't break accounting, because every number is bounded and a malformed event fails the audit (*added after the M3 review*). A well-formed one can still stop the trial unscored. So a quota-stopped trial is re-queued like a rate-limited one, never dropped, and the report (M4) shows quota stops per arm, so an arm that stops far more often than the others stands out.
  - `run_container` flushes the captured output before each watchdog tick, so a short reading isn't held in a buffer.
- **A rate limit doesn't count against the workflow.** A trial cut off by a vendor rate limit is marked `rate_limited`, **excluded from scores and re-queued from scratch** after the window resets. Its tokens are still logged as spend. A workflow that burns quota fast is still penalized, through its token cost, but never through a coin flip about when the window ran out.
- **One trial at a time.** Running trials in parallel on a personal plan just converts waiting into rate-limit failures.
- **Measure before scaling.** The first pilot records tokens per trial for each arm and tier. `bench plan` then estimates how many trials fit in a week of your quota, so you can choose k and the suite size, or decide whether a bigger plan for the benchmark period beats a smaller matrix.

## 6. Lifecycle of one trial

```
prepare ─▶ run (watchdog) ─▶ collect ─▶ grade (fresh container) ─▶ score ─▶ record
```

*As built in M1* (`bench/trial.py`): each step is its own container, all from `profile.py`.
- **prepare:** no network.
- **preflight:** the agent's own profile and network.
- **agent.**
- **monitor** (M2): beside the agent, on the bench base image, with no network, default seccomp and the trial volume read-only (§7).
- **collect:** no network.
- **grade:** no network, default seccomp, a fresh volume.

Raw outputs go to a private `local/trials/<id>/` (mode 0700). Only copies that went through `redact.py` reach `results/`, and the raw directory is then deleted.

1. **Prepare.** Create the trial directory and fresh config directories, copy the arm's skills in, and render the prompt. The prepare container copies the task's `repo/` into the volume and commits it as a fresh single-commit repository.
2. **Run.** Start a container from the task image digest, with the repo at `/work/repo`. Its parent directory is writable because `codex-delegate` creates worktrees at `../wt-<lane>`. The arm's command runs under a **watchdog** (§7).
   *M0:* in `claude -p`, subagents start **in the background by default**, so the stream can hold **several `result` events**. One arrives when the main turn ends with a subagent still running ("still running in the background…"), and another after each task notification. The run ends when the process exits, never at the first `result`, and the final answer is the last `result`. Arms that resume Codex workers must pass `-m` and the effort again: `codex exec resume` doesn't inherit them, and in M0 it silently switched from `gpt-6-luna` to the default `gpt-6.2-sol`.
3. **Collect.** Run `git add -A && git diff --binary <base>`, excluding `.super-team/` and worktree directories. *M1:* the diff is taken in a fresh git directory against the pristine task `repo/`, never with the agent's own `.git`, whose config and hooks the agent controls. Copy out the Claude transcripts (including `subagents/`), Codex session rollouts, `.super-team/*/state.yaml`, worker `-o` outputs, stdout and stderr, and the agent's final message. *M2:* a state file is copied only if it is a regular file of at most 1 MiB in a plainly named run directory (no links, no dot-directories), at most 20 of them.
4. **Grade.** Start a fresh container from the task's grading image (the task image plus the verifier's baked-in dependencies, §3.3.1) with networking disabled. Apply the patch to a clean base, **reset protected paths** (test configuration, `conftest.py`, CI and test scripts) to their base versions, copy in `hidden/` and run it under a timeout. Restoring individual files preserves their executable bits. The grader removes any symlink or non-directory in a protected file’s parent chain before restoring it, so a patch cannot redirect the reset. The output is JSON with a pass or fail result per test.
   4b. **Lint** (*M3*, Python tasks). A separate container on the bench base image, with no network, default seccomp and its own fresh volume, applies the patch to a copy of the base exactly as grading does. It then runs `ruff` (its default rules plus `B`, likely bugs) on the whole tree, and `mypy` (`--ignore-missing-imports`, because the base image lacks the task's dependencies) on the top-level packages and modules and those under `src/`, on the base and on the result. Neither tool runs the code it checks, and both ignore the repository's own configuration: `ruff --isolated --no-respect-gitignore --ignore-noqa`, and `mypy --config-file=`, which also keeps a mypy plugin named in the repo from loading. So agent-written config can't silence the checks or run code. mypy has no switch to ignore `# type: ignore`, so the record counts the suppression comments a patch adds. Findings are compared by file, rule and message, with line numbers masked, and only new ones are recorded. Lint is a secondary signal: a lint failure is recorded and never changes `resolved` or the outcome. The tools are wheels fetched by SHA-256 into the base image at `/opt/lint`, off `PATH`.
5. **Score and record.** Append one JSON line per trial to `results/<run-id>/trials.jsonl`, containing ids, versions, outcome, exit reason, tokens, time and process metrics.

**Completion claim** (*M3*). The prompt preamble asks the agent to end its final message with one line, `BENCH-CLAIM: complete` or `BENCH-CLAIM: incomplete`. The record's `claim` is the last such line in the final message, or `missing`. Every arm gets the same preamble. The claim is the agent's own statement, so it is used only to measure overclaiming (§9), never to score.

**Unscored outcomes.** A preflight refusal produces `setup_error`. A failed stream audit produces `audit_failed` and suppresses grading. The audit checks every init and rate event, counts malformed lines (including events over 4 MiB), and keeps the latest result, rate reading and available cumulative usage. Valid-looking injected events remain possible because the agent controls its output. A failed, missing, inconsistent or truncated collection produces `collect_error`. *Added before M5:* the record's `collect_cause` says whose it was. The collector reads only the trial volume, which the agent wrote, so it is `agent` when the collector fails, times out or overruns its output cap, when the host refuses its archive's names, depth or count, when the agent left no repository at `/work/repo` (or a link in its place), and when the patch, the status list or the agent's changes break a limit or don't agree. It is `harness` only when Docker couldn't start the collector (`docker run`'s own exit codes 125–127), when anything around the run fails (the Docker CLI, the host's disk), or when output that breaks no limit still doesn't add up (a clean exit without `meta.json`, a patch whose size isn't the one the collector counted, an unreadable archive). In doubt it is `agent`, so an agent can't pass its own failure off as the harness's. Both stay unscored. *M2:* a monitor that dies or goes silent produces `watchdog_error`. Codex usage without a rate-limit reading that names a plan and shows credits off produces `audit_failed` (§5.1), whatever the runner. A genuine no-op requires complete metadata with an empty diff and empty name list. Other harness failures, including grading container errors, override an earlier `completed` with `harness_error`.

**Grade integrity.** The review reproduced a false pass using an exit hook to replace the results file. PID 1 now disables dumpability before starting the grader, blocking a same-uid child from opening its stdout through procfs. The report uses an unnamed temporary file (§3.4). This removes the public path and the shipped runners close the descriptor before exit hooks. **The tests still import the submitted code in their own process.** That code can alter the test framework or the report before it closes. Treat the grade as evidence subject to review. Added lines mentioning exit hooks, test framework internals, `sys.modules`, `os._exit` or the old report channel are flagged heuristically. Grade output tails can quote hidden test source in tracebacks. Keep results private until a sharing filter addresses this.

**Tamper detection.** Agents sometimes "pass" by editing tests or special-casing inputs. Collection uses NUL-separated `git diff --name-status -z` so quoting, tabs, line breaks and renames preserve protected paths. Grading flags any patch that touches protected paths, deletes or skips tests, or adds skip markers. Flagged trials are scored normally against reset paths and listed separately in the report. *M1:* **new** files under a protected path are not flagged, only changes, deletions and renames of base files are. The first real run (§13.2) showed why: a well-behaved agent adds its own tests under `tests/`. Grading still removes those files, because it replaces each protected path with its base version, and the record lists them as `protected_additions`.

## 7. Budgets, timeouts and runaways

**M1 limits.** Attached stdout and stderr share a 512 MiB budget per container (1 GiB for the collector including its tar). Both streams drain concurrently. Collection accepts at most 20,000 archive entries, including duplicates and dropped links, and at most 20,000 distinct output paths, including implicit directories. The collector writes GNU tar. The host reads fixed 512-byte headers and permits one long-name record of at most 4,096 bytes per entry. It rejects PAX and sparse extensions before parsing their payloads, since a general-purpose tar reader can allocate large amounts of memory before returning the first entry. A transcript above 200 MiB aborts collection so incomplete evidence cannot earn a grade. Paths deeper than 128 components are refused before directory creation to bound recursion during publication and cleanup. The host reads agent output one bounded event at a time and scans file-backed artifacts for credentials before copying unmatched ranges in blocks. The JWT scanner considers each base64url run once, since retrying every `eyJ` prefix made hostile inputs take quadratic time. The watchdog bounds Docker shutdown waits and escalates a failed kill to forced removal. SIGTERM and SIGHUP unwind through cleanup. After SIGKILL, the next trial in this checkout reaps resources with the abandoned trial label and deletes leftover env files. A locked marker protects live trials and limits cleanup to this checkout. SIGKILL can leave resources running until that next start.

**Scoring after a kill.** An audited trial stopped by any watchdog limit keeps its diagnostic test results and records `resolved=false` even when every test passes. Its stream summary marks `tokens_complete=false`. *M2:* its usage still counts in full. The record's `usage` block comes from the collected transcripts and rollouts, which include activity after the CLI's last `result` event (reported as `after_last_stream_total`), and never falls below the last stream total or the monitor's last reading (§8). An audit or collection failure still leaves the trial unscored (§6).

**The watchdog as built (M2).** `bench/watchdog.py` runs on the host. It is fed by a monitor container (`bench/container/monitor.py`) that runs on the bench base image with no network, Docker's default seccomp and the trial volume mounted read-only, and imports the same parsers as the host (`bench/usage/`). Every 2 s the monitor reports Claude and Codex usage, read incrementally from `/work/home`, the free space on the volume's filesystem, and the age of the newest inode change under `/work`. That is the ctime, which an unprivileged process can't set. Every 10 s it walks `/work` without following links and reports allocated bytes (hard links once), the number of entries and what it couldn't measure. *Changed after review:* the walk goes by directory file descriptor, so path length never limits it, and keeps open only the directories on the current path. Anything that exists but can't be measured counts as unreadable: a directory that can't be opened or listed, an entry that can't be stat'ed (a directory with mode 644 lists its names but hides everything inside), or nesting deeper than 256 levels. Entries removed during the walk are simply gone. The host checks the limits twice a second and stops the agent with one reason:
- `budget`: Claude plus Codex usage, in API-equivalent dollars (§8), above the task's `budgets.usd_equiv`.
- `stall`: no new tokens, stdout or stderr bytes, or file changes for `budgets.stall_minutes` (default 15). Or the same tool call 25 times in a row in one transcript or rollout.
- `disk`: `/work` above `budgets.disk_gb` (default 20), more than 2,000,000 entries, free space under a 5 GiB reserve, fewer than 500,000 free inodes (empty files use no blocks; filesystems that allocate inodes dynamically report none and are skipped), or unreadable entries in 3 scans in a row. Unreadable entries would otherwise hide what they contain from the count.
- `timeout` and `output_limit`, as in M1.
- `watchdog_error`: the monitor died or sent nothing for 90 s. Unscored, because nobody was watching.

A trial whose Docker storage is already below either reserve doesn't start (`setup_error`). *Changed after review:* the budget uses the largest count seen per vendor, model and token class across all reports, not the latest report, so rewriting a rollout to move usage from the unattributed ceiling-price bucket to a cheap model can't lower it. That same running maximum is the monitor's lower bound in the final accounting. Closing its stdout and stderr doesn't stop the checks. Docker keeps the attached pipes open until the container exits (checked on Engine 29.10.1), and the run loop keeps ticking after both pipes close in case another engine doesn't. A negative control with the old wait showed that the self-test can't tell the two apart on this engine. Until the pilot sets per-task budgets, the defaults are $5 (S), $15 (M), $30 (L) and $60 (XL). Claude's own `--max-budget-usd` isn't passed.

*Why a watchdog and not a volume quota.* Docker's `local` volume driver limits size only for tmpfs volumes, which count against memory, or on XFS with project quotas, a host setup we can't assume. The watchdog bounds what one check allows instead: free space is read on every 2 s report, so a writer at 2 GB/s overshoots by about 4 GB, inside the 5 GiB reserve. `/tmp` is a size-limited tmpfs inside the memory limit (§5.0.1).

Target limits per tier in `task.yaml` include the following.

- **Wall-clock timeout.** The watchdog kills the container.
- **Token budget**, in API-equivalent dollars, summed across **Claude and Codex**. Claude's own `--max-budget-usd` is a useful second net, but it only sees the Claude process, not Codex workers launched through Bash. The watchdog therefore reads usage from both sources live.
- **Stall detector.** The trial is killed if no new tokens arrive and no files change for N minutes, or if the same tool call repeats N times in a row.

A trial killed by any of these limits counts as **failed**, and **its tokens still count.** (Vendor rate limits are different; see §5.2.) Every trial records an exit reason (`completed`, `timeout`, `budget`, `stall`, `disk`, `output_limit`, `crash`, `quota`, and `rate_limited` once the scheduler exists; `quota` keeps your reserve and is unscored, §5.2), and the report shows how often each occurs per arm. An arm that loops shows up as a high budget-kill rate, not as a silent quota drain.

**Calibration rule:** start generous (for example S: 20 min, M: 45 min, L: 90 min). After the first baseline runs, set each task's limits to about 3× the baseline's median. That way limits catch runaways without cutting off honest work.

**Vendor rate limits** are handled by the scheduler (§5.2): affected trials are re-queued, not scored.

## 8. Measuring tokens (checked against Claude Code 2.1.340 and Codex 0.174.0)

**Claude Code.** Each session's transcript is JSONL. Every assistant entry carries `message.usage` with `input_tokens`, `cache_creation_input_tokens`, `cache_read_input_tokens`, `output_tokens` (with `thinking_tokens`), and the model. Subagent transcripts are written next to the session under `<session>/subagents/agent-*.jsonl`, with an `agent-*.meta.json` giving the agent type, model and spawn depth. That gives orchestrator and worker attribution for free.
*Gotcha:* one API response can appear as several transcript lines with the same `requestId` and message id (in M0, a thinking block and a text block). Deduplicate before summing.
*Confirmed in M0:* the deduplicated transcript sum over the main session **plus its subagent files** equals the CLI's own total **exactly**, in all four token classes. The CLI total is the `modelUsage` summed over models in the **last** `result` event; `modelUsage` is cumulative for the process and includes subagents. Don't use the `result` event's top-level `usage` for totals: it covers only the main session since the previous `result`. M0's run: 5 responses on 6 lines; 12 input, 17,918 cache-write, 67,391 cache-read and 367 output tokens on both sides. Cache writes come in two prices: the main session wrote to the 1-hour cache and the subagent to the 5-minute cache (`cache_creation.ephemeral_1h_input_tokens` / `ephemeral_5m_input_tokens`). `pricing/*.yaml` needs both. Parser prototype: `spikes/m0/claude_usage.py`.

**Codex.** Every `codex exec` writes a rollout to `$CODEX_HOME/sessions/YYYY/MM/DD/rollout-*.jsonl`. Its `event_msg/token_count` events carry a cumulative `total_token_usage` (`input_tokens`, `cached_input_tokens`, `cache_write_input_tokens`, `output_tokens`, `reasoning_output_tokens`, `total_tokens`), so take the last value in each file. `input_tokens` *includes* `cached_input_tokens`; subtract to get the uncached part. With an isolated `CODEX_HOME` per trial, every Codex worker the orchestrator launched lands in one place, whatever paths it chose for its `-o` and `.jsonl` files.
*Bonus:* `token_count` also carries `rate_limits.used_percent` for the 5-hour and weekly windows. That's a direct (if coarse, 1%-granular) reading of how much Codex **quota** a trial consumed.
*Confirmed in M0:* `codex exec resume` **appends to the same rollout file** (23 → 39 lines, same thread id), and `total_token_usage` keeps accumulating across the resume (13,762 → 27,634 → 54,020 input). So "last value per file" counts each thread once. Two traps:
- `codex exec --json`'s `turn.completed.usage` is **also thread-cumulative**. Summing a worker's exec and resume outputs (or its `-o`/`.jsonl` files) double-counts. Use the rollouts only.
- A resumed thread can **mix models** (see §6). Each response is recorded as a `token_usage_record` entry with `model`, `response_id` and its own `usage`. Sum those per model (deduplicated by `response_id`) for pricing, and check the sum against the last `total_token_usage`.

**As built (M2).** `bench/usage/` uses the standard library only and runs both in the monitor and on the host. It reads files incrementally, never through links, with bounded line sizes (4 MiB), read budgets and model names (50 per trial, the rest under `other-models`). The monitor reads at most 16 MiB per file per pass; *changed after review,* the host's final accounting reads every file to the end, so padding a rollout with tool output can't hide later usage or a later credits reading. More than 10,000 transcript or rollout files marks the usage incomplete, and for rollouts also fails the §5.1 audit, because the rest were never read.
- **Claude.** Each response counts once, keyed by `requestId` or message id. Duplicate lines keep the largest value of each field, so a forged copy can confirm a count but never lower it. Cache writes are split into 5-minute and 1-hour by `cache_creation.ephemeral_1h_input_tokens`, and subagent files are attributed separately. Claude Code's `<synthetic>` placeholder messages are skipped.
- **Codex.** `token_usage_record` entries count once by `response_id`. If a file's last `total_token_usage` exceeds what its records explain, the difference goes into an `unattributed` bucket, priced at the ceiling. Each rate-limit reading must name a plan and report `credits.has_credits: false`, or the trial is unscored (§5.1). `cache_write_input_tokens` was 0 in all of about 1,200 Codex 0.17x records examined, so whether `input_tokens` includes it is unverified. The parser treats it as included, so nothing is counted twice.
- **Price bands.** The long-context rate applies per request, by its prompt size (Haiku 5.5 above 100k tokens, OpenAI models above 272k). The CLI's `modelUsage` has no request sizes, so its excess over the files is priced at the base rate.
- **Lower bounds.** The final count per model and class is the largest of the collected files, the last `result.modelUsage` and the monitor's last live reading. The agent can delete or rewrite its transcripts, so each source alone is only a lower bound.
- **Checked.** For both real runs (M1 and M2), Claude Code's own `costUSD` equals our price for the same tokens to the last digit ($0.00289061 and $0.00314257). That confirms the 1-hour cache write at twice the input rate for Haiku 5.5. In M2's run the transcripts matched `result.modelUsage` exactly.

**Cost.** Tokens are the primary measure. API-equivalent dollars come from a hand-maintained, versioned `pricing/*.yaml`, so subscription runs can still be compared on one axis. A model name the file doesn't know is charged at its vendor's highest rate in every class: names come from agent-writable files, so an unknown name must never be cheaper than a known one. Cache reads, cache writes, input and output are always reported separately, because they differ in price by more than 10×.

## 9. Metrics

### Primary (these drive adoption decisions)

- **Resolve rate:** all `FAIL_TO_PASS` and `PASS_TO_PASS` hidden tests pass, with a 95% confidence interval.
- **Cost per trial and cost per resolved task:** tokens by provider, model and token class; API-equivalent dollars.
- **Wall-clock time** per trial.
- **Feature score** (*M3*, feature-graded tasks, §3.4): accepted features ÷ features. On a large library almost no trial resolves every test, whatever the arm, and the share of tests passed overstates what works (NL2Repo-Pro's paper: 87% of tests but 62% of features for its best system). So on these tasks the feature score replaces resolve rate as the success measure. It is also per lane: the record lists which features failed.
- *M4 as built:* the report's **primary success** is a trial's feature score on a feature-graded task and its resolved flag (0 or 1) elsewhere, averaged over an arm's scored trials per task first, so each task weighs the same (§10). **Scored** trials ended `completed`, `crash` or a watchdog kill (`timeout`, `budget`, `stall`, `disk`, `output_limit`). Every other exit is unscored and left out: `quota`, `rate_limited`, `audit_failed`, `watchdog_error`, `harness_error`, `setup_error` (§5.2, §6) and also `collect_error`, which has no grade (§6). **A watchdog kill can't resolve (§7), but its feature score and partial score keep what the tests accepted at the kill.** On a large task with a fixed cap, they measure what an arm delivers within the budget; setting them to 0 would leave no signal where both arms hit the cap. If kills turn out to be common, the limits need recalibrating (§7), and the report counts kills per arm so that shows. **Unscored trials the agent caused or may have caused**, a `collect_error` whose cause isn't `harness` (also one written before causes were recorded) and a `watchdog_error` (the monitor reads the agent's files, so a silent monitor may be its doing), stay unscored but **flag the arm** (⚑): the report counts them per arm and gives the arm's primary success if they had failed, as a bound. A harness fault never flags an arm. *Confirmed by the user on 2026-12-13 and added before M5.* *Decided in M4 and confirmed by the user on 2026-12-13. Scoring kills as 0 instead would be a one-line change in `TrialRow.success`.*

### Secondary

- **Partial score:** the fraction of hidden tests passed. This is more sensitive than the binary resolve rate on a small suite. *As built (M3):* a fail-to-pass selector that matches no reported test (its file never imported, or the run never reached it) counts as one failed test, so a run that crashes early can't score as if the tests it never ran didn't exist.
- **Reliability:** `pass^k` (all k repetitions pass) next to `pass@k`. For a workflow you'll use daily, consistency matters more than best case.
- **Overclaim rate:** the agent reports success, but hidden tests fail. This directly measures whether a workflow's verification steps work, and it's comparable across all arms. *M3 as built:* a trial overclaims when its claim (§6) is `complete` and its hidden tests don't resolve it, judged before a watchdog kill forces it unresolved. A quota-stopped trial has no overclaim value, because it is unscored (§5.2). Feature-graded trials record the feature score next to the claim, because a near-complete delivery that claims completion differs from a broken one.
- **Exit reasons**, **diff hygiene** (size, files touched outside the expected area, lint and type check status) and **tamper flags**. *M3:* new `ruff` and `mypy` findings, by rule (§6 step 4b).
- **Code quality beyond lint** (structure, duplication, readability) is not measured yet. The blind LLM judge (§10) is deferred until the M3 pilot shows what one trial costs, because it spends quota on every trial (user's decision, 2026-12-12).

### Orchestration process metrics

These are parsed from transcripts, Codex rollouts and the super team's `state.yaml`, which already records lanes, attempts, rounds and findings:

- Workers by role (builder, verifier, reviewer), lanes, verification rounds, review rounds, findings raised and fixed.
- **Parallelism:** peak and average concurrent workers, from worker start and end timestamps, and critical-path time against summed worker time. The report draws a Gantt chart per trial.
- **Token split:** orchestrator vs workers and Claude vs Codex. **Orchestration overhead** = orchestrator tokens ÷ total tokens.

*As built in M4* (`bench/report/timeline.py`, §13.5). A **worker** is a Claude subagent transcript (one bar from its first timestamp to its last) or a Codex rollout turn (a new bar at each `task_started`, because `codex exec resume` appends to the same file, §8). In a `codex` runner's trial the rollouts are the agent itself, not workers. Peak concurrency comes from a sweep over the worker bars, where a worker that ends as another starts doesn't overlap it; mean concurrency is summed worker time ÷ the agent's span, from its first timestamp to its last, and has no value in a trial without workers. Every count uses all the workers found; only the Gantt chart stops at 200 bars. Subagents are counted by Claude Code's `agentType` from `agent-<id>.meta.json`, and a subagent whose id a super team attempt names as `agent_id` is labelled with that attempt's role and lane. Takeovers (below) are counted for every arm: the main session's own `Edit`, `Write`, `MultiEdit` and `NotebookEdit` calls on product files: under `/work/repo` or a `codex-delegate` worktree `/work/wt-*` (§6), outside `.super-team/`. The token split uses all token classes, cache reads included, so it is dominated by cache reads; the report also shows the dollar split. Transcripts are agent-writable, so a timestamp outside the trial's own start and end (from the harness, with 5 minutes' slack) is dropped and counted, files are found without following any link below the trial directory, and a subagent is recognised by its place in the `projects/` tree, not by a name anywhere in its path.

### Specific to `super-team-codex` (how well we use Codex workers)

- **Claude tokens displaced:** compare `super-team-codex` with `super-team` on the same tasks (Δ Claude tokens, Δ Codex tokens, Δ resolve rate). This is the headline evidence for or against the Codex variant.
- **Takeover rate:** the skill says *"Claude does not build."* We detect the orchestrator's own `Edit`, `Write` and `MultiEdit` calls on product files. Frequent takeovers mean the briefs or workers aren't good enough.
- **First-pass verification rate:** the fraction of builder outputs that pass their verifier on the first try. This is a proxy for brief quality.
- **Fix-loop depth:** resumes per worker, from `codex exec resume` calls and the attempts in `state.yaml`.
- **Wasted Codex work:** tokens spent by workers whose attempts were superseded or discarded, using `superseded_by` in `state.yaml`.
- **Orchestrator cost per worker:** Claude tokens spent briefing, reading and checking each Codex worker. If this approaches what the work would have cost Claude directly, delegation isn't saving anything.

## 10. Statistics and making the call

- **Paired design.** Every arm runs the same tasks and repetitions. Comparisons use the per-task difference, with bootstrap confidence intervals resampled **over tasks**, because the task, not the trial, is the unit.
- **Be honest about power.** With about 12 tasks, only large success differences (roughly 20–30 points) are detectable. Cost and time differences have much lower variance and show up sooner. Treat a small suite as directional evidence, and grow it over time.
- **Write the decision rule before looking at results.** For example: *"Adopt `super-team-codex` over `super-team` if its resolve rate is no more than 5 points worse (upper CI) and it uses ≤ 60% of the Claude tokens."*
- **Holdout discipline.** Tune skills only on dev-set failures. Run the holdout set only to make adoption decisions.
- **The report** includes a Pareto plot (resolve rate vs cost per arm), a task × arm grid of pass counts, a process-metric table and links to the transcripts of every failed or overclaimed trial.

*As built in M4* (`bench/report/`, §13.5):
- **Per arm**, primary success is averaged per task first and its 95% interval is the same two-stage bootstrap as the paired comparisons (below): it is the headline number. Resolve rate's interval is the Wilson score interval over the arm's scored trials; it treats trials as independent, so with few tasks it is narrower than the task-level uncertainty. pass@k (Chen et al.'s unbiased estimator) and pass^k use **one k for every arm**, the median number of scored trials per task and arm, averaged over the tasks with at least k; the table says how many tasks fall short. (A per-arm k made one arm's pass@k incomparable when a single task lost trials to quota stops.)
- **The baseline** is `--baseline <arm>`, else the first built-in arm with scored trials (`solo-claude`, then `solo-codex`, §2), else the cheapest arm on the Pareto frontier. On the M3 records `solo-claude`'s only trial is a quota stop, so the default falls through to `solo-claude-sonnet`. The page leads with a **headline**: one row per arm, the baseline first and the rest by score (the page still labels it "primary success"), with its interval, the difference from the baseline and a plain verdict ("clearly better", "no clear difference", "clearly worse", or "too few tasks to tell" below two tasks), cost per trial and its ratio to the baseline's, wall time and unscored counts; and one sentence naming the arm with the highest score. An arm with agent-caused unscored trials (§9) carries the reliability warning ⚑ by its name, in its score cell with its score if they had failed, and in the lead, which names every such arm. *M5:* differences in points, and the grid's scores on feature-graded tasks, show one decimal, so the bars of §10.1 can be read from the page.
- **Paired comparisons** are computed for every pair. The page shows each arm against the baseline as a forest plot of Δ primary success with a zero line, and a table; every other pair is folded below, the cheaper arm as A. They use only the tasks both arms have scored trials on. Each task's mean counts once, however many trials it has. Differences (primary success, resolve rate) are B − A; cost, wall time and, when either arm used Codex, Claude cost are ratios B ÷ A of the task-averaged means. The 95% interval is a **two-stage percentile bootstrap**: draw tasks with replacement, then each arm's trials within each drawn task. It still resamples over tasks, as above. The second stage adds the spread between repetitions, which a task-only bootstrap ignores and which is the only spread there is with one task. 2,000 draws with a fixed seed, so a report is reproducible. A difference whose interval excludes zero is set in bold, with two or more tasks only; ratios aren't bolded, since cost and time nearly always differ.
- **Pareto plot:** primary success against mean cost per scored trial, log scale when costs span more than 20×, with each arm's 95% interval as a whisker. Arms are named on the plot; each label takes the first spot near its point that hits no point, whisker, frontier segment or other label, else the least crowded one with a leader line. The frontier (no other arm at least as successful for no more cost) is drawn in blue and dominated arms in grey, so identity never rests on colour. An arm with no success at all is never on the frontier, however cheap.
- **Cost:** cost per trial is the mean over scored trials. Spend sums every trial, unscored ones included (§5.2), and cost per resolved task divides spend by resolved trials.

LLM-as-judge code review (spec adherence, code quality) is an *optional later* secondary signal. Use a different model family and keep it blind to the arm. Hidden tests remain the ground truth.

### 10.1 The M5 decision rule

*Drafted 2026-12-13, before any M5 trial, and confirmed by the user on 2026-12-14 with every number as drafted. Amended twice on 2026-12-14, still before any M5 trial: amendments 1 and 2 at the end of this section list what changed and why. The changes marked as the user's are their decisions. Every other change is awaiting the user's confirmation: each is an open decision in §14 (items 11 to 19), with the options considered, and this section gives the more conservative option, which is in force until the user answers. No counted trial runs until the user has answered all of them, and no usage window is spent on M5 except in calibration batches the user approves one at a time. Numbers in bold are the rule's bars. The rule is fixed for M5: a change made after seeing results is recorded as such and doesn't decide this comparison. Its wording uses the terms of [GLOSSARY.md](../GLOSSARY.md), at the user's request.*

**What decides.** M5 compares two arms on a Pro plan: B is `super-team` and A is `solo-claude`. The decision reads the report (§10, *As built in M4*) over the large tasks that pass the 10% minimum (below):
- Δ score, B − A in points, with its 95% two-stage bootstrap interval over tasks (the report still labels the score "primary success")
- the task-averaged cost ratio B ÷ A with its interval

The control task decides nothing on score, because every arm is expected to solve it (§3.6). Its cost and wall-time ratios are reported as each workflow's orchestration overhead.

**Before the first counted trial.** A local list, `local/m5/runs.yaml` (gitignored), fixes three things:
- **The order.** Task by task: PyG 2.7.0, then cubed, then pdm, then the control task. PyG goes first because it is the large task most likely to pass the 10% minimum, so a comparison cut short still has a task to decide on. On each task the arms take turns, one trial at a time, and the arm that goes first alternates from task to task.
- **The stopping rule.** The comparison runs every trial on the list. It stops early only when the seven-day usage window can't fit the next trial before the end date set by the quota decision (§14 item 4), and that stop is recorded with the window share that forced it. Results are never a reason to stop or to go on.
- **The model and effort** of each arm: those its arm file names, Opus 5.5 at high effort for both. Another model or effort is the user's choice after calibration (gate 3). Either way it is then frozen (gate 2).

Each run gets a line as it is made: its id, arm and task, whether it counts and, if not, which rule here left it out. Each counted trial is its own `bench run --reps 1`, so a single trial can be left out without its siblings. Every exclusion follows a rule written here; none is a judgement made with a trial's score in view.

**How the reports for the decision are built.** After the last counted trial, two reports are built once each, with A as `--baseline`, at the default 2,000 draws and seed:
- **The large-task report**, over the two arms' counted large-task runs. The 10% minimum and gate 5 are read from it.
- **The decision report**, over the counted runs of the large tasks that pass the 10% minimum. The decision is read from it. With only the two arms in it, the pair's seed and its A and B are fixed. With other arms in the report they would depend on which ones, and near a bar that can flip the decision (below).

The control task's report is built the same way, for the overhead. A report rebuilt after a fix is recorded with its reason, and the earlier one is kept. The page shows differences in points, and the grid's scores on feature-graded tasks, to one decimal (§10). The bars are read from those numbers, not from the verdict word, which says "too few tasks to tell" when one task is left.

**Gates before the decision.** Each gate says what failing it means.
1. **Complete.** Both arms have k = 3 scored trials on every large task. The first three by start time count; later ones are listed and left out. A quota stop at a trial's start, a harness fault and an unscored trial with a reliability warning (gate 4) are re-run until each cell has three; the warning stays with its arm. In the large-task report the comparison table's "Tasks (trials A / B)" reads 3 (9 / 9), and the grid's hover text gives each cell's count; the pass@k column doesn't show a task with no scored trial at all. *If the comparison stops early* under the stopping rule, the decision is read over the large tasks whose cells are complete. With none complete, it is undecided.
2. **Frozen.** Every counted trial runs with what was recorded before the first one, and its record shows it: the arm files; the installed skills' hashes and commits (`arm_install`, `arm_install_sha256`); the models that ran (`usage`, and for Claude Code the model and CLI version in `agent.init`) and the effort; the prompt (`prompt.md`); the task files with their dollar limits, and each task's base (`task_base_sha256`); the limits (`watchdog.limits`); the bench's commit, which must be clean (`versions.bench`); and the image ids (`versions`). *To build before the first counted trial:* the record doesn't yet keep the effort, a hash of the arm file or a hash of the task file. It gains them, and the report lists each arm's distinct values. *If it fails:* a counted trial that ran with anything else doesn't count, and is re-run as frozen. If the frozen setup can't be had again (say, its CLI version is withdrawn), the decision is undecided.
3. **Not peeked.** Calibration is every trial of either arm before the first counted trial, and `runs.yaml` lists those trials as calibration. It shows whether each arm's model and effort fit its window budget, tests the window mode on the real CLI (§5.2: whether the first usage reading comes before the agent can act) and shows what one trial costs. A change of model or effort it suggests is the user's to make. Calibration trials, and any trial run before this rule was confirmed as amended, don't count.
4. **No reliability warning (⚑).** An arm with unscored trials its agent caused or may have caused (§9) isn't adopted in this comparison. Read those trials first: a harness fault is fixed and re-run, its run is left out (above), and the warning goes with it; otherwise the arm has a reliability problem its score hides. If A carries the warning, the trials behind it are read the same way. Until they are, B isn't rejected, because A's score may be too high.
5. **No more overclaiming.** B overclaims (§9: claimed complete, tests disagree) in at most **one** more of its counted large-task trials than A. Every counted trial is judged, whatever its exit: a killed trial keeps the claim its last result made (§6, §9), and a trial with no claim line doesn't overclaim. Read it from the large-task report's per-arm Overclaims column, which counts over the report's scored trials. On the greenfield tasks a trial almost never passes every test, so there almost any `complete` claim is an overclaim. That is intended: the work isn't done. A workflow that says it's done when it isn't can't be left to run alone. *If it fails:* B isn't adopted.
6. **Fits in a window.** On a subscription, the quota stop must not be what ends a counted trial. A trial bigger than one five-hour window gets a quota stop every time it runs, so re-running it until it scores would keep only each arm's cheapest trials. *M3 calibration (§13.4):* on Pro with Opus, a whole five-hour window holds about $15 of API-equivalent dollars, so a window that starts at 5% holds about $13 before a 90% stop. Both are under every large task's dollar limit ($30 and $60). So every counted trial runs in the **window mode** (§5.2):
   - It starts with room: a five-hour window share of at most **10%** and a seven-day window share of at most **80%** at its first reading. Otherwise it gets a quota stop at once, unscored, and is re-run once the window has room.
   - It is killed (exit reason `window_budget`) and scored like any other kill (§9) once it has used its window budget: **70%** of the five-hour window. Requests already in flight can take it about 7% further, so a trial that starts at 10% ends near 87%, under the 90% quota stop.
   - A quota stop after the start, or no five-hour reading after **$1** of API-equivalent dollars, is an unscored trial its agent may have caused (§5.2, gate 4).
   - A trial not run in the window mode doesn't count, and is re-run in it.

   **One user of the account.** Each arm gets the same window budget. Nothing else may use the account while a counted trial runs, the operator's own Claude sessions included, because any use moves the same window. A counted trial whose window share per API-equivalent dollar (`watchdog.quota.moved.five_hour` over `usage.usd_equiv`) is more than **1.5×** the median of its arm's counted large-task trials doesn't count: it is treated as an unscored trial its agent may have caused (gate 4) and re-run. A forged five-hour reading can only raise that share, so an agent can't use this to have a bad trial re-run without its arm carrying the warning.

**The decision.** "Above X" means the interval's lower bound is above X; "below X" means its upper bound is below X. A ratio stated without "interval" is the point estimate.

| B vs A | Question | Adopt B when | Reject B when | Otherwise |
|---|---|---|---|---|
| `super-team` vs `solo-claude` | 1 | Δ above 0 with a point estimate of at least **+10** pts, and a cost ratio of at most **5×** | Δ below **+10** pts | Undecided: keep `solo-claude` |

- **Cost is a tolerance**, judged on the point estimate, since cost varies little (§10). The window budget is the real cost control: B can use at most its window budget, 70% of a window, so the 5× can bind only if A uses under a fifth of that.
- **A small gain isn't a win.** A gain that is real but under 10 points is rejected: a team isn't worth that much. The +10 in the adopt condition keeps adopt and reject apart.
- **The 10% minimum, per task.** A large task on which neither arm averages a score of at least **10%** can't tell the arms apart within one window budget. It is left out of the decision report, by rule, before that report is built; the large-task report's grid shows each cell's mean score. If every large task is left out, the decision is undecided. Without this, a task where every trial of both arms scores 0 has Δ = 0 in every resample, and a resample made only of such tasks has odds of at least 1 in 27, more than the 2.5% tail. The interval's lower bound would then be exactly 0, so adopt could never hold while reject still could. In M3's calibration `solo-claude` scored 0 of 56 features on pdm, so M5 will likely be decided on PyG alone.
- **How the bars behave.** These cases were checked with the report's own bootstrap (2,000 draws) on made-up scores, three tasks × three repetitions:
  - B ahead by 15 points on every task gives Δ +15 [+11, +19]: adopted.
  - B ahead by 5 points on every task gives [+1, +9]: rejected as too small.
  - B ahead by 30 on two tasks and behind by 10 on the third gives [−8, +32]: undecided. Behind by only 2 on the third, it clears zero for 2 of 50 seeds. So "Δ above 0" needs B ahead on every task. A resample of only the task B lost has odds of 1 in 27, more than the interval's 2.5% tail. That is deliberate for so small a suite.
  - *Checked for amendment 1:* over 3,000 random three-task cases, adopt and reject never both held. Near a bar, the draws decide. B was ahead by 30 on two tasks and behind by 2 on the third, with repetitions ±10 points apart. Over 200 seeds, the lower bound ranged from −2.0 to +1.3 and cleared zero for 45 of them. Swapping A and B, as a different `--baseline` does, moved one lower bound by 1.1 points. That is why the decision has one fixed report.
  - *Checked for amendment 2*, at the report seed. On PyG, A scores 20%, 20% and 40% and B 80%, 80% and 100%, a gain of 60 points. With cubed and pdm at 0 for both arms, Δ is +20.0 [+0.0, +60.0]: undecided, however large the gain. On PyG alone, after the 10% minimum, it is +60.0 [+46.7, +73.3]: adopted. With B at 20%, 40% and 40% instead, a gain of 6.7 points, the three tasks give [−2.2, +8.9]: rejected.

**What a decision means.**
- **Adopt:** `super-team` becomes the default for large tasks within one window budget (70% of a five-hour window on a Pro plan). The decision is provisional, because every M5 task is a tuning task (§13.4). A comparison on reserved tasks, M5's second half, confirms it.
- **Reject:** `super-team` isn't worth pursuing on large tasks within one window budget, as it stands. A changed skill is a new arm and starts over.
- **Undecided:** keep `solo-claude`. More tasks narrow the interval, not more repetitions, because it resamples tasks.
- **Scope.** A decision holds for the model and effort frozen in gate 2, and for gate 6's window budget. If the user chooses Sonnet after calibration, the arms are their Sonnet copies and the decision is about Sonnet; pass `--baseline` by name. With fewer large tasks, after the 10% minimum or an early stop, the decision is read over those with the same bars. With one task the interval reflects only the spread between repetitions (§10), so the decision is about that task.
- **The baseline.** `solo-claude` is Claude Code as shipped, with its built-in subagents (§14 item 10, decided 2026-12-14). On a large task it fans out to subagents on its own (§13.4). So the decision asks whether the skill beats Claude Code's own orchestration.
- **Not in M5.** The rows drafted for `super-team-lite` (question 2) and `super-team-codex` (question 4) are in this section's history (PR #8), for a later comparison.

**Amendment 1 (2026-12-14, before any M5 trial).** It followed a review of the rule against the report's code.
1. *The user's decision:* M5 compares only `super-team` with `solo-claude` ("solo claude vs. super team claude"). `super-team-lite` is out because what it drops isn't settled (§14 item 3), and the Codex arms are out too. The rule as confirmed had five rows; the others are in PR #8's history. M5 is 18 large-task trials plus the control task, down from 54.
2. *The user's request:* a mode that fits a trial into one five-hour window on a Pro plan. Gate 6 is new and uses it. On Pro, one large-task trial is bigger than a window, so quota stops would have decided which trials count. The mode is the user's request; its numbers (10%, 70%, 90%) are *awaiting the user's confirmation* (§14 item 12).
3. §14 item 10 is decided: `solo-claude` keeps its subagents. No single-agent arm runs in M5.
4. Gate 5 counted only trials that ended by themselves, on the premise that a killed trial writes no claim. *Replaced by amendment 2, item 3.*
5. How the report for the decision is built (one trial per run, the run list, one two-arm report) is new, because the decision could depend on the report's other arms and on the seed. *Awaiting the user's confirmation* (§14 item 19).
6. Gate 2 now freezes the task files and their dollar limits. cubed's dollar limit is the L default of $30, pdm's is $60. It names what the records show and what they don't yet keep. *Awaiting the user's confirmation* (§14 item 18).
7. Smaller changes: gate 1 says where to read completeness and which trials count; gate 4 covers a reliability warning on A; too hard isn't a reject; the decision can be read over fewer tasks. *Awaiting the user's confirmation* (§14 items 11 and 15).

**Amendment 2 (2026-12-14, before any M5 trial).** An independent review of amendment 1 (posted on PRs #9 and #10) found that the rule could probably never adopt, and that gate 6 left the seven-day window open. The user asked for its findings to be fixed as judged best ("Do whatever you think is best"). Every item is *awaiting the user's confirmation*, as the §14 item it names; until the user answers, the option written here is in force. New or changed bars are in bold.
1. *The 10% minimum applies per task.* A large task on which neither arm averages **10%** is left out of the decision report, and the decision is read over the rest. Read over all tasks, one task at 0 for both arms pinned the lower bound at 0, so adopt was out of reach while reject wasn't, and "on any large task" could be read two ways. The 10% bar is the one confirmed. (§14 item 11.)
2. *Gate 6 covers the seven-day window.* A counted trial starts with the seven-day window share at most **80%**. A quota stop after the start, and a trial with no five-hour reading after **$1**, are unscored trials the agent may have caused: the agent can forge a reading, and an unscored stop would have earned its trial a re-run. The window kill has its own exit reason, `window_budget`, so the report counts it apart from the dollar limit's `budget`. The window mode builds all of this (§5.2). (§14 item 13.)
3. *Gate 5 goes back to the confirmed count:* at most **one** more overclaim than A over all counted large-task trials, whatever their exit. Amendment 1's premise was wrong (a killed trial keeps the claim its last result made), and in the window mode almost every large-task trial is killed, so it would have counted almost nothing. Its **15**-point share is dropped: both arms have nine counted trials, so the count is enough. (§14 item 14.)
4. *Every gate says what failing it means*, and gate 1 re-runs trials with a reliability warning, so a cell can still fill. (§14 item 15.)
5. *Other use of the account* has a bar, **1.5×** the arm's median window share per dollar, and an outcome. (§14 item 16.)
6. *Exclusions follow rules only.* `runs.yaml` fixes the task order, the stopping rule and the models before the first counted trial, so neither when to stop nor which tasks decide can follow the results. (§14 item 17.)
7. *Gate 2 also freezes the harness:* a clean bench commit, the image ids, and the hashes the record already keeps. The model and effort are the arm files' unless the user chooses others. (§14 item 18.)
8. *Calibration is defined for M5* (gate 3). (§14 item 17.)
9. *The decision's reach:* adopt and reject say "within one window budget", and the model is the arm files' rather than whatever quota allows. The report shows points to one decimal so the bars can be read from it (§10). (§14 items 18 and 19.)
10. *Smaller:* gate 6 says how $13 and $15 relate and states the overshoot. (§14 item 12.)

## 11. Repository layout

```
swe-orchestration-bench/
  README.md                  # opens with "Benchmark your own workflow" (§12)
  docs/DESIGN.md
  bench/                     # Python package: the harness
    cli.py                   # bench doctor | arm new | fetch | plan | run | grade | report | task import | task from-commit | validate-task
    importers/harbor.py importers/featurebench.py importers/cooperbench.py importers/commit0.py
    task.py arm.py trial.py sandbox.py watchdog.py grade.py
    report/                  # M4: bench report: records, timeline, stats, summary, markup (escaping), html
    data.py paths.py images.py selftest.py   # M1: safe loading, path checks, base image, self-tests
    pricing.py provenance.py # M2: API-equivalent dollars; skill commit and dirty flag without running repo config
    codex_auth.py            # M2: the Codex bench login: strict loading and expiry (§5.1)
    container/               # scripts that run inside containers (prepare, preflight, agent entry, collect, grade, fake agent; M2: monitor)
    egress/proxy.py          # M1: the allowlist proxy, run in its own container (M2: TLS server-name check)
    runners/claude_code.py runners/codex.py runners/command.py runners/fake.py
    security/redact.py security/profile.py   # secret redaction; the one place docker run flags are built
    security/seccomp/        # vendored Docker default seccomp profile, pinned by sha256
    usage/claude.py usage/codex.py   # stdlib only: shared by the host and the monitor container
    probes/super_team.py     # optional per-workflow process metrics (reads state.yaml)
  arms/                      # built-in arms: solo-claude, solo-codex
  examples/arms/             # worked examples: super-team, super-team-lite, super-team-codex
  tasks/starter.yaml         # starter-suite manifest (§3.3)
  tasks/security/            # adversarial self-test tasks (§5.0.3)
  SECURITY.md                # threat model summary, how to verify, how to report
  images/base/Dockerfile     # pinned CLIs and tooling
  pricing/2026-12.yaml
  local/                     # gitignored: your arms, your private tasks, raw trial dirs, secrets
  results/                   # gitignored: redacted trial outputs and trials.jsonl
  tests/                     # unit tests (stdlib unittest)
  requirements.txt requirements-dev.txt   # hash-pinned: PyYAML; ruff and pip-audit for CI
  .github/workflows/ci.yml   # ruff, pip-audit, unit tests, gitleaks, bench selftest
```

Until there's an installer, the CLI is `python3 -m bench` from the repo root.

Your own arms and private tasks live in `local/` (or any path you pass), so personal skill paths and private code never end up in the shared repo.

Example arm, written by a user for their own skill:

```yaml
id: super-team-codex
runner: claude-code
claude: { model: claude-opus-5-5, effort: high }
codex:  { model: gpt-6.2-sol, effort: high }   # makes `codex` usable inside the trial
install:                                         # copied into the trial's fresh config dirs
  skills:
    - ~/skills/implementation-super-team
    - ~/skills/implementation-super-team-codex
    - ~/skills/codex-delegate
  # also: plugins, claude_md, agents_md, mcp_config
invoke: "Use the implementation-super-team-codex skill to implement the spec below."
probes: [super_team]                             # optional process metrics
```

**Probes** are the one workflow-specific extension point. The generic metrics (tokens, time, workers, parallelism, takeovers and overclaims) work for any arm. A probe adds metrics read from a workflow's own artifacts, such as the super team's `state.yaml`. Users with their own workflows can write a probe, or skip it.

## 12. Bring your own workflow (the README's first section)

The first thing a visitor reads is how to benchmark *their* workflow. The target flow:

1. **Check prerequisites.** `bench doctor` checks Docker, the CLIs and credentials, and explains how to create headless tokens.
2. **Describe the workflow.** `bench arm new my-workflow --skill ~/path/to/my-skill` writes `local/arms/my-workflow.yaml`. You edit the invocation line and models.
3. **Smoke test it.** `bench run --arm my-workflow --task starter/hello --reps 1` runs one cheap task to prove the skill loads and the run completes.
4. **Compare it.** `bench run --arms solo-claude,my-workflow --suite starter --reps 3` runs the comparison, then `bench report` produces the report.
5. **Make it yours.** Pull in more public tasks (`bench task import`) or tasks from your own repos (`bench task from-commit`), set a holdout split, write your decision rule, and re-run every time the skill changes.

The README must be honest about status. Until the harness exists, it presents this flow as the target interface.

## 13. Build plan

| Milestone | Contents |
|---|---|
| **M0: Spikes** (each one de-risks the design) | Enable Docker WSL integration. Build a base image with pinned CLIs. Confirm both CLIs authenticate headlessly inside a container. Confirm skills load from an isolated `CLAUDE_CONFIG_DIR`. **Confirm Codex's `workspace-write` sandbox works inside a container.** Its Linux sandbox may not, the skill forbids bypassing it, and if it fails the Codex arm would be unfairly penalized. Check that transcript token sums match the CLI's own totals. **Done 2026-12-10, results in §13.1.** The Codex sandbox relaxation was adopted for Codex arms (§5.0.1). |
| **M1: One trial end to end, secure from day one** | Repo hygiene first: CI with ruff (including `S` rules), pip-audit, gitleaks and SHA-pinned actions. Then the arm and task formats, the hardened container profile (§5.0.1, including the Codex seccomp profile and its self-tests), the egress proxy, the scripted **fake runner** (tests the harness without spending quota), `bench selftest` with the first adversarial tasks, the `claude-code` runner, `solo-claude` on one toy task, grading in a separate container and a trial record. **Built 2026-12-11, results in §13.2**, including one real run (with Haiku). |
| **M2: Watchdog and accounting** | Budgets, timeouts, stall detection, Claude and Codex usage parsers, the `codex` and `command` runners, the `super_team` probe. **Built 2026-12-11** in two changes: the watchdog, accounting, `command` runner and probe, then the `codex` runner with the TLS server-name check and the Codex login rules. Results in §13.3. |
| **M3: Minimum useful task set** | The smallest task set that can start answering question 1 (does `super-team` beat `solo-claude`?). (1) Scout candidates **from metadata only** (no image pulls, no model calls), Python first, with image sizes and the total download shown to the user before any pull. The large tasks must be orchestration-shaped (§3.1: separable lanes with written contracts), **recent and at least 5,000 lines**: NL2Repo-Pro cubed and pdm (greenfield) and RoadmapBench PyG 2.7.0 (existing code), with the Terminal-Bench 2.1 `cancel-async-tasks` task as the small control. (2) **Three grading additions** before any pilot: the feature score (§3.4, §9), the completion claim and overclaim rate (§6, §9), and new `ruff` and `mypy` findings (§6 step 4b). (3) **Hand-convert** the tasks into the §3.4 format: images pinned by digest, no container flags taken from task data, and oracle, null and flake checks run with Docker. (4) A pilot within a quota budget the user sets, starting with **one capped `solo-claude` trial** to measure what a large task costs, then one `super-team` trial per task as the budget allows. Measure tokens, API-equivalent dollars and the change in 5-hour and 7-day utilization. (5) A recommendation for the first comparison, with what the set can and can't detect (§10). **Built 2026-12-12, results in §13.4.** |
| **M4: Report** | Summary table, Pareto plot, task × arm grid and per-trial Gantt chart. **Built 2026-12-13, results in §13.5.** |
| **M5: First comparison** | `super-team` against `solo-claude` on the M3 task set as §13.4 recommends: the three large tasks with three repetitions (18 trials), plus the control task for overhead, in the window mode on a Pro plan, with the decision rule of §10.1. Then grow our private suite with reserved tasks. *Changed 2026-12-14 (user's decisions):* it was six arms (54 trials). `super-team-lite` and the Codex arms aren't run (§10.1, amendment 1). |
| **M6: Starter suite and onboarding** (moved from M3) | The general Harbor-format importer, then a general FeatureBench converter. A starter manifest of about 12 tasks (§3.3) that pass `validate-task` (oracle, null and flake checks) and the pilot. `bench doctor`, `bench arm new`, `bench fetch` and a README that walks a new user through §12. |

*Changed 2026-12-11 (user's decision):* M3 was "Starter suite and onboarding". It is now the minimum useful task set, so the first evidence about the user's own skills doesn't wait for a general importer, a 12-task manifest or onboarding commands. Those moved to M6. SWE-bench Pro's dataset grants no licence while this repo is public (§14 #9). CooperBench was scouted first and set aside, because its PRs are too narrow for L, then FeatureBench Fast lv1, whose removed code is too tangled to split into lanes (§3.3). *Changed 2026-12-12 (user's decisions):* the large tasks must be recent and at least 5,000 lines, so they come from NL2Repo-Pro and RoadmapBench. The feature score, overclaim rate and static checks are built before the pilot, and the LLM code-quality judge waits until the pilot shows what a trial costs. *Found in conversion (2026-12-12):* PyG 2.7.0's reference diff (15,771 added lines) is the whole release, and only about 2,800 lines of it belong to the five targets its tests check. It stays as the existing-code task, but it is medium-sized, not 5,000+ (§13.4).

**Quota reality check:** one L-tier super team trial can use millions of tokens, mostly cache reads. A full matrix (12 tasks × 6 arms × 5 repetitions = 360 trials) is a serious amount of quota, which is why M3 pilots on a handful of tasks, M5 starts small and the report shows cost per arm *before* you scale up.

### 13.1 M0 results (2026-12-10)

**Setup.** Windows + WSL2 (kernel 5.15.167.4), Docker Desktop 4.102.0 / Engine 29.10.1 (containerd 2.4.2, runc 1.5.3, cgroup v1, seccomp builtin). Base image `images/base/Dockerfile`: `debian:trixie-slim@sha256:8aa5a7bf…`, Claude Code **2.1.340** (linux-x64 glibc tarball, sha256 `b5af19ef…`), Codex **0.174.0** (x86_64 musl tarball, sha256 `8e5c8e15…`). Both match the npm registry's sha512 integrity. Image 1.28 GB on disk. Spike scripts and how to rerun them: `spikes/m0/README.md`.

| Item | Result | Evidence (what was run, what was seen) |
|---|---|---|
| Docker in WSL | ✅ after the user enabled WSL integration | `docker version` before: "could not be found in this WSL 2 distro"; after: client and server 29.10.1. |
| Base image + hardened profile | ✅ the §5.0.1 profile runs both CLIs and their model calls unchanged (Codex's own sandbox: next rows) | `run_hardened.py` with the exact §5.0.1 flags on an `--internal` network. `/proc/self/status`: Cap* all 0, NoNewPrivs 1, Seccomp 2. Writing `/etc` fails "Read-only file system"; `/work`, `/out`, `/tmp` OK. cgroup `pids.max` 512, memory 6442450944, `cfs_quota` 400000. No DNS and "Network is unreachable" without the proxy; no `docker.sock`. Open gap: apt packages float until M1 pins them via snapshot.debian.org. |
| Claude headless login | ✅ token login works; **preflight value corrected** (§5.1) | `claude auth status --json` in the container with only `CLAUDE_CODE_OAUTH_TOKEN`: `loggedIn: true, authMethod: "oauth_token", apiProvider: "firstParty"`, no `subscriptionType`. Adding a fake `ANTHROPIC_API_KEY` gives `authMethod: "api_key", apiKeySource: "ANTHROPIC_API_KEY"`; the run failed with `api_error`, nothing billed. |
| Codex headless login | ✅ copied `auth.json` from the dedicated home works | `codex login status`: "Logged in using ChatGPT". The master `auth.json` hash was unchanged after all runs (no refresh). |
| `forced_login_method` | ✅ rejects API keys (§5.1) | `codex_apikey_probe.sh` behind a deny-all proxy: see the §5.1 table for each case. |
| Codex hostnames | ✅ `chatgpt.com` only (§5.1) | `egress_proxy.py --log-only`: `chatgpt.com` ×21, `ab.chatgpt.com` ×2, 6 × `sdmntpr*.oaiusercontent.com`. Rerun with `--allow chatgpt.com`: succeeded with the rest denied. |
| Claude hostnames | ✅ `api.anthropic.com` only | Log-only proxy during `auth status` and a real `-p` run with a subagent. |
| Skills from isolated config | ✅ | `m0-probe` skill copied into a fresh `CLAUDE_CONFIG_DIR/skills/`. The stream's `init.skills` lists `m0-probe`, and the model invoked it and returned the marker `M0-SKILL-OK-7f3a pong`. Built-ins still load (§4). |
| Codex `workspace-write` in the container | ❌ under the floor; ✅ with a 5-syscall seccomp addition (§5.0.1), **adopted for Codex arms** | `codex_sandbox_probe.sh` (`codex sandbox -P :workspace`, no model call) plus two real `codex exec -s workspace-write` runs. Without the addition: `exit_code 1` "bwrap: No permissions…", and the model said "done". With a 6-syscall draft (the five plus `chroot`): `hello.txt` written, `exit_code 0`. Minimality of the final five comes from the no-model drop-one-syscall probes, which a reviewer re-ran; their outputs were console-only. |
| Claude token accounting | ✅ exact match, subagents included (§8) | `claude_usage.py` over the copied `projects/` versus the last `result.modelUsage`: difference 0 in all four classes. |
| Codex token accounting | ✅ cumulative; resume appends to the same file (§8) | Rollout from exec + `exec resume --last`: one file, `total_token_usage` 13,762 → 27,634 → 54,020. The `token_usage_record` sum (13,762 + 13,872 + 26,386) equals the last total. |
| Shortlisted datasets | ✅ metadata only (§3.3.1) | HF dataset API and datasets-server, Docker Hub and GHCR manifests, GitHub API and raw files. No images or datasets downloaded. |

**Real model calls made** (all on the user's subscriptions, with their go-ahead):
1. Claude `claude-haiku-5-5`: 1 run, skill + 1 subagent; 86k tokens, mostly cache reads; $0.0037 at list price.
2. Codex `gpt-6-luna`/low: 1 exec, followed by a resume that ran on the default `gpt-6.2-sol` (54k input tokens, 22.8k of them cached).
3. Codex `gpt-6-luna`/low: 1 exec with the relaxed seccomp, using the 6-syscall draft (27.6k input, 22.8k cached).

The API-key probes used fake keys behind a deny-all proxy and made no model calls. Each real run moved the 5-hour quota readouts by about 1 point or less.

### 13.2 M1 results (2026-12-11)

Docker Desktop 4.102 / Engine 29.10.1 on WSL2 (cgroup v1, seccomp builtin, no AppArmor), Python 3.12.

| What | Result |
|---|---|
| Repo hygiene | `ruff.toml` (with the `S` rules and banned APIs: pickle, `yaml.load`, `os.system`, shell helpers), `requirements.txt` / `requirements-dev.txt` pinned with every PyPI file hash, and CI. CI uses SHA-pinned actions and a read-only token. It runs ruff, `pip-audit`, the unit tests, a checksum-verified gitleaks over the whole history and `bench selftest`. Locally: ruff clean, pip-audit "no known vulnerabilities", 64 unit tests pass. |
| Formats | `bench/arm.py` and `bench/task.py` reject unknown fields, required nulls and non-string keys. Install checks reject a source that contains a forbidden directory, since recursively copying its parent would include credentials. Arms refuse to install from `$HOME` or its parents, `~/.ssh`, `~/.aws` and similar, from `~/.claude` or `~/.codex` except their `skills/`, from `local/secrets`, and refuse symlinks. |
| Hardened profile | §5.0.1 as built, including the Codex profile generated from the vendored default (sha256 `6416b477…`). |
| Egress proxy | `bench/egress/proxy.py`: `CONNECT :443` only, exact-host allowlist, resolves the name itself and refuses unless every address is public, then connects to the address it checked. The per-trial proxy uses the bench base image. The CONNECT check does not inspect TLS SNI. Before enabling Codex egress in M2, address alternate SNI names on shared front ends. *Done in M2 (§13.3).* |
| Isolated gateway | **Finding:** without `gateway_mode_ipv4=isolated`, `--internal` networks can reach the Docker host's services (§5.0.1). Now always on, and checked. |
| Base image | Debian packages pinned through `snapshot.debian.org` (20261123T000000Z, the base image's own snapshot). `/work` is mode 1777 for any host uid. |
| `bench selftest` | 66/66 checks pass locally after the PR review fixes, with both profiles exercised (§5.0.3). |
| Real run | `solo-claude` with `claude-haiku-5-5` (a local copy of the arm with the model swapped, to keep the check cheap) on `starter/hello`, Claude Code 2.1.340. **Resolved**: 5/5 fail-to-pass and 1/1 pass-to-pass. Preflight: `authMethod` `oauth_token`, `apiProvider` `firstParty`, no API-key source. Audit clean: one `init` with `apiKeySource` `none`, `isUsingOverage` false. Egress: 5 CONNECTs, all to `api.anthropic.com`, none denied. The agent took 8.4 s and the whole trial 12.4 s. Tokens from `result.modelUsage`: 6 input, 1,428 output, 49,361 cache read and 8,412 cache creation. All of the cache creation was the **1-hour** kind, which §8's pricing must count at the 1-hour rate. Equivalent list price $0.0029. Redaction found nothing to replace. |
| What the real run changed | (1) The agent wrote its own `tests/test_greet.py`, which the first tamper rule flagged; added files under protected paths are now recorded, not flagged (§6). (2) Running tests left `__pycache__/*.pyc` in the patch, because the toy repo had no `.gitignore`. Real repos have one, and the collect step honours it, so the toy repo now has one too. (3) Even with a fresh config directory, `init` listed 17 skills, 4 plugins and 5 agents, and the CLI fetched `remote-settings.json` and `policy-limits.json`. The record keeps the names and the hashes of those files. *To verify in M2:* which of these come with the CLI and which with the account's remote settings. That decides whether two users' runs of the same arm see the same environment (§4). **Answered in §13.3.** |
| Trial record | `results/<run>/trials.jsonl` plus a redacted per-trial directory. Each record holds ids, versions (bench commit and dirty flag, image id, engine, seccomp profile and hash), preflight, egress summary, the agent summary (the audit from §5.1, the `init` contents from §4, tokens from `result.modelUsage`, rate-limit readout), the grade, tamper flags and redaction counts. |

### 13.3 M2 results (2026-12-11)

Same host as §13.2. M2 landed in two changes. The first built the watchdog, accounting, the `command` runner and the `super_team` probe. The second built the `codex` runner with the TLS server-name check and the Codex login rules.

| What | Result |
|---|---|
| Watchdog | §7 as built: `budget`, `stall`, `disk` and `watchdog_error` join `timeout` and `output_limit`. Each kill fails the trial and keeps its usage. Task files take `budgets.usd_equiv`, `stall_minutes` and `disk_gb`. |
| Usage parsers and prices | §8 as built. `pricing/2026-12.yaml` lists every current Claude model and the OpenAI models Codex can run, with long-context bands. Sources and dates are in the file. |
| Usage after a kill (M1 deferral) | Counted from the collected transcripts and rollouts, never below the last stream total or the monitor's last reading. 1-hour cache writes are priced at the 1-hour rate. |
| Storage limit (M1 deferral) | A disk watchdog rather than a volume quota (§7, with the reason). |
| Skill provenance (M1 deferral) | `bench/provenance.py` (§4). Each trial's `arm_install` lists every installed item with its content hash, commit, dirty flag and path in its repository. |
| Environment check (M1 deferral) | `spikes/m2/claude_env_check.py` runs the image's real `claude -p` through the `command` runner, with a fake OAuth token behind a deny-all proxy. No model call can succeed and no account data can arrive, so it spends no quota. Its `init` listed 16 of the real run's 17 skills, all 4 plugins and all 5 agents, and no settings file was fetched. Only `schedule` and the two settings files come from the account (§4). The real runs in M1 and M2 fetched settings files with identical hashes. |
| `command` runner | Runs the arm's `command:` argument list in `/work/repo`, with the prompt on stdin and its path in `BENCH_PROMPT_FILE`. Credentials only for the CLIs the arm declares: `claude:` adds the token, the Claude preflight and `api.anthropic.com`; an arm that declares nothing gets a deny-all proxy. Tokens come from the transcripts and rollouts, as for every runner. Stdout is the command's own format, and any Claude stream events in it are still audited. |
| `super_team` probe | `bench/probes/super_team.py` reads each collected `state.yaml` with an alias-free safe loader (at most 200,000 nodes) and records phase, lanes by status, verification and review rounds, attempts by role, superseded attempts and findings by disposition. |
| TLS server name (M1 deferral) | `bench/egress/proxy.py` now answers the CONNECT, reads the ClientHello and connects upstream only if its single server name is the CONNECT host and it has no Encrypted Client Hello (§5.0.1). Python's `ssl` ClientHellos parse, also when split across records. The residual is `Host`-header fronting inside TLS, recorded in §5.0.1 and SECURITY.md. |
| Codex login (M1 deferral) | `bench/codex_auth.py` (§5.1). The master must be a strict mode-600 ChatGPT login you own, with an expiring access token; the user's real bench login passes. *Changed after review:* the trial's copy never comes back. The collector reports only whether it still exists and its hash, and a trial whose login would expire before its timeout doesn't start. |
| `codex` runner | `codex exec --json -s workspace-write -m <model> -c model_reasoning_effort=… -` in `/work/repo`, the prompt on stdin. Each trial gets the bench login and a `config.toml` with `forced_login_method = "chatgpt"`, the allowlist `chatgpt.com` alone, and the `env`, `codex` and `codex-sandbox` preflights. `claude-code` and `command` arms with a `codex:` block get the same login, allowlist entry and preflights. Tokens come from the rollouts; `exec --json` usage is kept for reference only because it is thread-cumulative (§8). Each trial records the rollouts' models and any that differ from the arm's. |
| AppArmor refusal | `bench run` refuses an arm that uses Codex when `docker info` lists AppArmor, before starting anything (§5.0.1). Unit-tested with a mocked `docker info`; this host has no AppArmor. |
| `solo-codex` | `arms/solo-codex.yaml`: runner `codex`, `gpt-6.2-sol`, effort `high` (§2). |
| Self-tests | `python3 -m bench selftest`: 96 checks pass (§5.0.3), the 86 from the first change included. New in the second change: the TLS server-name probe under both profiles, the Codex preflight stubs, the bench login's strictness and expiry rules on the host, and four trials with the real `codex` binary (an API key, a forged refresh, an untouched login, a login that expires within the timeout). |
| Unit tests | 111 pass: the 97 from the first change, plus TLS server-name parsing and the proxy's refusals (every encrypted-name code point, two names, a non-host_name entry, a trickled ClientHello), the login's strict JSON and expiry, field-by-field record redaction, the runner spec, the `exec --json` summary, an arm that tries to install its own `config.toml` (no login copy left behind), and the AppArmor refusal. |
| Real run, Claude | `solo-claude` with `claude-haiku-5-5` at effort `low` (a local copy of the arm, as in §13.2) on `starter/hello`. **Resolved**: 5/5 fail-to-pass, 1/1 pass-to-pass. Preflight and audit clean, 5 CONNECTs to `api.anthropic.com`, none denied. The agent took 9.5 s, the trial 15.5 s. Tokens: 8 input, 1,460 output, 68,537 cache read and 8,632 1-hour cache write, over 4 responses. The transcripts matched `result.modelUsage` exactly, with nothing after the last total. Price $0.00314257, equal to Claude Code's own `costUSD`. The monitor sent 6 reports, its last at $0.002526 before the final responses. Peak `/work`: 577 KB in 95 entries. |
| Real run, Codex | `solo-codex` with `gpt-6-luna` at effort `low` (a local copy of the arm, as above) on `starter/hello`, Codex 0.174.0. **Resolved**: 5/5 fail-to-pass, 1/1 pass-to-pass. Preflight: `codex login status` said ChatGPT, and the sandbox wrote inside the repo and was refused outside it, in `.git` and on the network. Egress: 16 tunnels to `chatgpt.com`, all with a matching server name; 9 CONNECTs to other hosts denied. Audit: one rollout, model `gpt-6-luna` only, plan type `plus`, no credits in use. Tokens over 5 responses: 6,895 input, 64,640 cache read, 571 output, equal to the exec stream's thread total (71,535 input including cache). Price $0.0016214 at the table's Luna rates. The agent took 19.2 s, the trial 26 s. The bench login was unchanged (no refresh). This run predates the review, so copy-back was still in place; it never fired. |
| Independent review | A fresh reviewer that didn't write the code attacked both M2 changes and checked each self-test by removing its protection. Fixed in this change: the disk scan treats anything it can't measure as unreadable, walks by file descriptor and checks free inodes (§7); the host's final accounting reads every file to the end and fails the audit when rollout files were dropped (§8); the watchdog keeps the largest usage seen, so a rewrite can't reprice it downward (§7); the `super_team` loader refuses values SafeLoader can't build; a symlinked `.git` gets no provenance (§4); `command` arms record whether the overage and API-key checks had anything to read; and new self-tests cover a promisor-remote trap and a padded rollout, which the earlier tests missed. In the second change: a trial's Codex login never comes back, and an expiring login is refused instead (§5.1); the trial record is redacted field by field, so a token value shaped like JSON can't break it; the proxy refuses every code point that has carried an encrypted server name and gives the whole ClientHello 30 s; and the seed copy of the login is removed even when preparing the trial fails. Deferred: a harness-side login refresh outside any trial, if Codex turns out to refresh before `exp`; letting the monitor read directories the agent locked (`CAP_DAC_READ_SEARCH`, a profile change that needs your approval), since today such a directory just stops the trial; counting agent-caused unscored outcomes (`watchdog_error`, `collect_error`) against the arm, which belongs with the report. |

### 13.4 M3 results (2026-12-12)

Same host as §13.2. M3 has three grading additions, task images, the quota stop, four converted tasks, one capped pilot trial and one smoke trial. The converted tasks and their validation reports live in `local/` and the trial records in `results/`, both gitignored; the repo has the importers and runners, and no dataset content.

**How the set was chosen.** The user dropped CooperBench, and FeatureBench Fast lv1 was set aside because each task is one tangled change, not separable lanes (§3.3). The user then asked for recent tasks of 5,000+ lines. Scouting used metadata only until the user chose. The cubed, pdm and PyG images were pulled with the user's approval. mypy and its wheels came with the user's approval of "static checks", which §3.3 defines as ruff and mypy. The LLM judge is deferred (user, 2026-12-12; §9).

| Task | Kind | Reference size | Graded tests / features | Oracle | Empty patch | Grading time |
|---|---|---|---|---|---|---|
| `nl2repo/cubed` | greenfield: a 213-line spec plus 79 doc chapters in `/docs` | 280 files, +57,983 lines (non-test Python +17,356) | 954 / 75 (c06 and c26 had no tests and were dropped; 1 test excluded, below) | 954/954 twice, identical | 0 | 1,013 s and 1,090 s |
| `nl2repo/pdm` | greenfield: a 202-line spec plus 62 doc files | 400 files, +55,316 (non-test Python +24,774) | 669 / 56 (c09, c13, c29, c46 dropped) | 669/669 twice | 0 | about 95 s |
| `roadmap/pyg-2.7.0` | 5 targets in existing code; 230-line spec | release diff of 221 files, +15,771/−1,530, but only about 2,800 lines in the target files (§3.3.3) | 54 / 5 | 54/54 twice | 4/54, 0 features | about 16 s |
| `terminal-bench/cancel-async-tasks` | small control, bench base image | a 17-line `run.py` | 6 / none | 6/6 three times | 0/6 | about 14 s |

Images: cubed's agent image `bdc482f5…` and verifier `b1d472f7…`, 2.15 GB each; pdm's `1a29d0a6…` and `90666e4c…`, about 0.94 GB each; PyG's `e089e9ac…`, 2.24 GB; the control uses the base image. The derived images (§4.1) add about 3.1 GB.

| What | Result |
|---|---|
| Feature score and overclaims | §3.4, §6 and §9 as built. `grade.features` maps feature ids to test selectors; the record has the share of features whose tests all pass and which ones failed. The prompt asks every agent to end with a `BENCH-CLAIM` line; a `complete` claim on an unresolved trial is an overclaim. |
| New lint findings | §6 step 4b as built: ruff (defaults plus bugbear) and mypy run in their own offline container on the base and patched trees. Only the findings the patch adds are kept, keyed without line numbers. Both tools ignore the repo's own configuration, and added suppression comments are counted. |
| Task images | §4.1 as built: derived images built from `COPY` and `ENV` only, with `--network none`, so the build runs nothing; the containers run as the host user. An image with `ONBUILD` triggers or a `VOLUME` is refused, and an inherited `HEALTHCHECK` is turned off. Grading can use its own image (`grade.image`). |
| Importers | `import-nl2repo`, `import-roadmap` and `import-terminal-bench` (§3.3.2–§3.3.4). `bench task validate` grades the reference patch twice and the empty patch once. It checks that the oracle passes, the null fails and no result flips. |
| Found in validation and fixed | (1) pdm's 8 graded ids embed `/root/repo`; they are moved to `/work/repo`. (2) cubed's `test_core.py::test_default_spec_config_override` is OOM-killed at the 6 GB floor, even with `PYTHON_CPU_COUNT=2` (the source's verifier has 32 GB). Docker logged the OOM events. The kill took the 214 later tests with it. The runner now resumes after a killed pytest, and that one test is excluded with a recorded reason (§3.3.2). (3) `partial` ignored unreached tests, so cubed's oracle showed partial 1.0 with 214 tests missing. An unmatched selector now counts as a failed test (§9). |
| Lint bars | New findings the reference patch itself adds, ruff / mypy: cubed 151 / 6, pdm 9 / 2, PyG 45 / 163, the control 0 / 0. PyG's base already has 744 / 1,033 under the bench's fixed rules, mostly F401 and B905. Compare arms to these bars, not to zero. |
| Usage-window readout | The trial record keeps the first and last `rate_limit_event` readings, each with every window's `utilization`, `resetsAt` (epoch seconds, confirmed in Claude Code 2.1.340) and `status` (§5.2). |
| Quota stop | §5.2 as built, added once the app showed the account is on Pro with extra usage off. The watchdog reads the agent's stdout as it is written and stops the trial when any Claude usage window reaches `bench run --quota-stop` (default 90%). The trial is graded for diagnosis but unscored, and its usage counts (§7). Found while building it: `run_container` wrote stdout through an 8 KiB buffer, so a small reading never reached the file before the trial ended; it now flushes before each watchdog tick. |
| Self-tests | `python3 -m bench selftest`: 109/109 pass at `fdfa65c` (102 before the review's fixes), the 96 from §13.3 included. The harness trials now also check the claim and the overclaim flag. New: `lint_checks` plants ruff and mypy settings in `ruff.toml`, `pyproject.toml`, `mypy.ini` and `setup.cfg`, a `# ruff: noqa`, a `.gitignore` entry and a mypy plugin (4 checks); `image_checks` plants an image with an `ONBUILD` trigger (1 check); and a quota-stop trial, in which a fake agent reports a five-hour reading of 95% and then idles, so the trial must end with `quota`, unscored, after one reading (1 check). Mutation checks, by hand: removing `--isolated`, `--no-respect-gitignore` or `--ignore-noqa` fails the ruff check; removing `--config-file=` fails the mypy check and lets the planted plugin's marker through; removing the `ONBUILD` refusal fails `image_checks`, because the build succeeds and the trigger runs. The first `ONBUILD` check matched any error that mentioned `ONBUILD` and still passed under mutation. It now matches the exact refusal, and its trigger runs successfully when the refusal is removed. Removing the quota check from the watchdog's tick fails its unit test, and before the flush fix the quota self-test failed with `timeout`. |
| Unit tests | 132 pass. |
| Stage 1 pilot | `solo-claude` (`claude-opus-5-5`, effort `high`) on `nl2repo/pdm`, capped at $60 and 4 hours. The quota stop ended it after 7 minutes (agent 426 s, trial 448 s), unscored. Over 71 readings the five-hour window went from 5% to 90%, and the app read 97% afterwards; the seven-day window went from 13% to 20%. $12.55 API-equivalent over 207 responses: 229,553 output tokens ($4.59), 977,605 cache-write tokens ($5.13, of them 81,629 one-hour), 14.1 M cache-read tokens ($2.83) and 418 input tokens. The agent wrote 649 lines in 11 files, about 560 of them Python, roughly 2% of the reference. The tree failed the image's editable install, so no test ran: 0/669, 0/56 features. It wrote no claim line, since the stop came before its final message. Lint: 4 new ruff findings (F401), 0 mypy, 7 suppression comments added. Egress: 13 tunnels to `api.anthropic.com`, and 8 CONNECTs refused as `not-allowlisted` (residuals). Audit clean. |
| Smoke trial | `solo-claude` with `claude-sonnet-5-5` at effort `high` (a local copy of the arm, as in §13.2) on the control task, capped at the tier-S $5, 30 minutes and a 30% quota stop: the first real agent on a converted M3 task. **Resolved**: 6/6, claim `complete`, no overclaim. The agent took 23.3 s, the trial 44.6 s. Tokens over 3 responses: 6 input, 2,902 output, 47,562 cache read and 8,139 one-hour cache write, $0.066; the transcripts matched the stream. Lint: 0 new ruff findings and 1 new mypy finding (`misc`: an exception class not derived from `BaseException`), against the oracle's bar of 0 / 0. One usage reading, five-hour 9% and seven-day 22%, with `resetsAt` equal to the reset times the app showed. Egress: 3 tunnels to `api.anthropic.com`, and 2 CONNECTs to it refused as `no-client-hello`: connections that ended before a ClientHello arrived. Preflight and audit clean. |
| Independent review | A fresh reviewer that didn't write the code attacked the change and checked each new self-test by removing its protection: all 13 mutations failed as they should. Fixed in this change: (1) *Blocker.* Any process the agent starts can write to the CLI's stdout through `/proc/1/fd/1`, and a forged usage reading with a number too large for a float crashed accounting, losing the trial's usage. Every stream number is now bounded below 2^53, and a malformed event fails the audit (§5.2). (2) The grade runners were dumpable, so a process the tests started could reopen the report fd through `/proc` and rewrite every outcome. They now make themselves non-dumpable, and grading kills the runner's process group before it reads the report (§3.3.2–§3.3.4). (3) The RoadmapBench and Terminal-Bench importers followed links out of the dataset, and a `.git` file in an NL2Repo reference tree pointed the host's git at another repository. Dataset files must now be regular files inside the dataset, and `.git` entries are dropped. (4) Smaller fixes: derived images refuse a `VOLUME` and turn off an inherited `HEALTHCHECK` (§4.1); the RoadmapBench base copy never pulls; the overclaim flag is judged against the tests, before a kill (§9); validation gates every oracle run and every test, pass-to-pass included; two test files for one RoadmapBench target make one feature instead of one overwriting the other; dataset strings can't end the task header's comments; NL2Repo test ids that would read as pytest options are refused; the lint record says whether the patch applied. New self-tests: a forged reading with huge numbers, the runner's report fd, three hostile importer trees, and a `VOLUME` and a `HEALTHCHECK` image (7 checks), each failing with its protection removed. After the runner fix, the control, PyG and pdm re-validated: 6/6, 54/54 and 669/669 on both oracle runs, the null patch failing, no flakes. cubed uses pdm's runner and wasn't re-run, because each grade takes 17 minutes. |

**What the pilot showed.**

- **The baseline orchestrates.** `solo-claude` is Claude Code as shipped, and its built-in Agent tool lets the model run subagents. On the large task it did so unprompted: neither the prompt nor the command line mentions agents. After 2.5 minutes of reading, it wrote a shared brief with a file-ownership map and launched 8 background subagents, two of which started more. The first comparison therefore sets `super-team` against Claude Code's own fan-out, not against a single agent (§14, item 10).
- **The spend went into reading the spec once per agent.** Each subagent read 100–130k tokens of docs into its own context before writing much, so cache writes cost more than output.
- **The stop overshoots when agents run in parallel.** Requests already in flight finished after the reading that hit 90% and took the window to 97%. When a trial runs subagents, leave about 10 points of headroom above the stop.
- **The model knows the reference.** Its brief named upstream pdm and its version (about 2.26) and guessed that the hidden tests are upstream's own. NL2Repo-Pro specs name the package, so a greenfield task from a well-known project partly measures recall. Read pdm results with that caveat, and prefer less-known projects for scored tasks.
- **A Pro plan can't run the planned comparison.** At the pilot's mix, a five-hour window holds about $15 of API-equivalent usage and a week about $180. One capped trial on a large greenfield task ($60) needs about four windows. The k = 3 comparison below has 18 large-task trials, about $500–1,000 at the caps, or three to six weeks of a Pro plan's quota.

**Residuals.** The agent's code runs inside the test process, as in the existing starter grading, so it can still forge outcomes there; the controls cover edits to tests, not forgery inside the process. PyG is medium-sized, not 5,000+. `partial` counts an unmatched file selector as one test, a lower bound. Grading cubed takes 17–18 minutes. Utilization has 1% granularity. The proxy logs a refused CONNECT without its host, on purpose: the request text is untrusted and could carry a secret before redaction (§5.0.1). So the pilot's 8 refusals can't say what the agent tried to reach. A well-formed forged usage reading still stops a trial unscored (§5.2: re-queued and counted per arm). A syntax error in the patched tree stops mypy, so that trial's mypy record is `error`, not a count.

**Recommendation for the first comparison (§10).** Run `super-team` against `solo-claude`, paired, k = 3, on the three large tasks plus the control. Write the decision rule before the comparison runs. It needs more quota than a Pro plan has (above), so it waits on §14 item 4. Within a Pro plan, the cheaper options are both arms on `claude-sonnet-5-5`, whose list price is half of Opus 5.5's (*to verify:* whether the plan's windows count Sonnet usage at the lower rate), or PyG and the control alone.

- **Primary metric:** the feature score, because resolve rate will likely stay at 0 on the greenfield tasks. Then cost, time, overclaim rate, and lint against the oracle's bars. The control measures orchestration overhead.
- **What it can detect:** large feature-score gaps on a task, cost multipliers, overclaiming, and overhead on a small task.
- **What it can't detect:** small effects; any effect across tasks with statistical confidence, since there are only 3 large tasks; other languages; code quality beyond lint; and holdout behaviour, since every task is in the dev split.

### 13.5 M4 results (2026-12-13)

Same host as §13.2. M4 adds `bench report`. It made no model calls: it was built and checked on records from the scripted fake runner, on synthetic records in unit tests and a 720-trial synthetic tree, and on the two real trial records M3 left in `results/`.

| What | Result |
|---|---|
| Command | `python3 -m bench report [RUN ...]` reads `results/<run>/<trial>/record.json` for the named runs, or every run but `selftest-*` and `validate-*`, and writes one HTML file, `results/report-<time>.html` (`--out` to choose; mode 600). Options: `--results` and `--validation` for other directories, `--baseline <arm>` to choose the arm the others are compared with (§10 has the default), `--bootstrap` and `--seed`, and `--no-timelines` to skip reading transcripts. It needs no Docker. The code is `bench/report/`, standard library and PyYAML only. |
| What the page holds | In order, with a sticky bar of links to each part and the method folded under "How to read this report": (1) the **headline**, one row per arm against the baseline with a one-sentence answer (§10); (2) a Pareto plot of primary success against cost, with intervals; (3) comparisons: a forest plot and table of each arm against the baseline, every other pair folded; (4) per arm: resolve rate with its Wilson interval, feature score, primary success, partial score, pass@k next to pass^k at one k, overclaims, cost per scored trial (mean and median), cost per resolved task, spend over all trials split into Claude and Codex, wall and agent time, and exit reasons with quota stops, other unscored exits, kills and tamper flags in their own columns plus the resolve rate if every unscored trial had failed, as a bound; (5) a task × arm grid, hardest task first, with means on both margins; (6) tokens and dollars by arm, provider and model; (7) new ruff and mypy findings per arm against the oracle's bars from `local/validation/` (the newest validation per task); (8) the §9 process metrics per arm, then per arm (folded) the trials with workers, the super_team probe's counts and up to 40 Gantt charts, trials to read first; (9) trials to read, folded per arm with counts: overclaims first, then kills, failures and unscored trials, each with links to its record, stream, transcripts (labelled by lane), patch and grade output, its watchdog reason, error, tamper flags, protected-path additions, new lint findings and final message; (10) every trial in one folded table, which the other sections link to. Arms appear in the same order everywhere: the baseline, then by primary success. |
| Charts | Hand-written SVG; no plotting library. The colours are the dataviz skill's reference palette: its first three categorical slots for the Gantt's main agent, Claude subagents and Codex turns, which pass its validator's lightness, chroma, colour-vision and normal-vision checks for every pair in light and dark mode (in light mode orange and aqua are under 3:1 against the surface, so the Gantt has a legend and each bar a label and a hover title); its blue sequential ramp for the grid, with the value printed in each cell, dark text up to the step where white reaches 4.5:1, and in dark mode its own order, so the weakest cell sits nearest the page; and grey against blue for dominated and frontier arms on the Pareto plot, where each arm is named on the plot. Charts scale down to narrow windows, column headers explain themselves on hover, and the Gantt marks a stopped trial's end. Dark mode follows the system setting. |
| Untrusted input | Records, transcripts, rollouts and checkpoints are read as data. Runs and trials are found by walking `results/` without following links (a linked run or `record.json` is skipped and reported), and nothing below a trial directory is followed through a link either; a record's own `results_dir` is never used. A record without an arm, task or exit reason, or with a scored exit and no grade, is skipped and listed. Files are opened with `O_NOFOLLOW` and size limits, every record field is type-checked and bounded, token counts go through the usage parsers' checks (§8), and transcripts are read with the same bounded line reader as the monitor, at most 1 GiB per trial. A timestamp outside the trial's own start and end is dropped. A file name that isn't UTF-8 is linked byte for byte. |
| HTML escaping (new security claim) | Every string reaches the page through one builder (`bench/report/markup.py`) that escapes it; only the builder makes markup, from constant tag and attribute names checked against allowlists. Links to files are relative paths built from the directory walk and percent-encoded, so no link can carry a scheme; links within the page take only constant-like ids. The page sets `Content-Security-Policy: default-src 'none'`, so no script or remote load runs even if an escape were missed, plus `no-referrer`. The finished page also passes through `redact.py` and is written through a new mode-600 file. `markup.audit()` parses a page and reports any element, attribute, comment or link outside the allowlist, and any `<meta>` but the head's own three (so no refresh); the unit tests and the self-test (§5.0.3) run it on pages built from hostile records. |
| Self-tests | `python3 -m bench selftest`: 112/112 pass, the 109 from §13.4 included. New: `report_checks` (3 checks, `--only report`). A fake agent plants markup in its final message, a file name that ruff's finding repeats, a subagent's file name and description, and a super team checkpoint's lane; the report from that run must show all of it as text, pass the audit, and label the subagent's Gantt bar from the checkpoint. Mutation, by hand: with escaping turned off in `esc()`, the self-test check and three unit tests fail. |
| Unit tests | 159 pass (27 in `tests/test_report.py`): the Wilson interval, pass@k and pass^k against known values; the bootstrap's pairing, reproducibility and dropped tasks; unscored exits left out and counted, a quota stop with no overclaim value, spend over all trials; a budget kill that keeps its feature score; task-weighted primary success with its interval, one k for every arm, the default baseline, every pair oriented, and an arm with no success off the frontier; oracle bars from the newest validation; lint after a patch that didn't apply; incomplete records skipped and listed; linked runs, records and directories inside `collected/` never followed; type checks on hostile record fields; worker bars, peak and mean concurrency, a dropped out-of-window timestamp, Codex turns, checkpoint labels and takeovers (worktrees included); metrics over more workers than the chart draws, with an unbroken step line; subagents found by their place, not their path's name; a `codex` runner's rollout as the agent; the builder, link encoding, anchors and auditor (a meta refresh included); a whole page from hostile records; a non-UTF-8 file name and a leftover temp file; and the CLI's errors. |
| Fake-runner run | Four local fake arms on `starter/hello`, 10 trials: `fake-solo` (3 resolved, $0.0015 per trial), `fake-team` (3 resolved with three scripted subagents, peak 2 concurrent, mean 1.5, one takeover, $0.196 per trial, plus one quota stop at a five-hour reading of 95%, unscored, its $0.049 counted in spend) and `fake-overclaim` (0 resolved, 3 of 3 overclaims). No built-in baseline ran, so `fake-solo`, the cheapest arm on the frontier, is the baseline; `fake-overclaim` is cheaper but has no success, so it is off the frontier. With one task the headline says "too few tasks to tell". The page passed the audit. |
| Real M3 records | Both §13.4 trials. The pdm pilot is unscored (`quota`) and counts as one quota stop for `solo-claude`, with its $12.55 in spend and no overclaim value; its record says `overclaim: false` because it predates the M3 review's rule (§9), and the report applies the rule to every record. Its Gantt shows the main session working alone for about 2.8 minutes, then 8 background `general-purpose` subagents (lanes A–H) and 2 foreground `fork` subagents they started, peak 10 running at once, mean 4.9 over a 7m16s span, 35m53s of summed worker time. The main session's transcript ends at 4m12s while the subagents run on to the stop. The orchestrator's share of tokens is 7%. The control smoke trial is resolved at $0.066, with 1 new mypy finding against an oracle bar of 0. |
| Scale | A synthetic tree of 720 trials (8 arms × 30 tasks × 3 repetitions, 4 feature-graded tasks, about 4% unscored) builds in 15 s into a 730 KB page that passes the audit. With its sections folded the page is about 7,000 px tall at 1,400 px wide; before the review's changes it was about 160,000 px, nearly all of it per-trial lists. |
| Review | Two independent reviews of the first version, a code review and a UX review, both run as subagents. **Code:** no untrusted string reached the page as markup, but a transcript name that isn't UTF-8 crashed the whole report (`quote()` refused the lone surrogate); the step line of a Gantt chart with about 80 or more workers was cut, because attribute values were truncated at 4,000 characters; lint on a patch that didn't apply counted as 0 new findings; the auditor passed a `<meta http-equiv="refresh">`; process counts were taken after the chart was cut to 200 bars; links inside `collected/` were followed; a run under a directory named `subagents` turned every main session into a subagent; incomplete records became a phantom arm; a leftover temp file could lend the report mode 644; takeovers missed `codex-delegate` worktrees. All fixed, each with a test that failed first. **UX:** the first screen didn't say which arm wins; at 8 arms Pareto labels drifted and collided and the frontier implied a ranking the intervals didn't support; comparisons ran in alphabetical order with arbitrary signs and bold on nearly every ratio; per-arm pass@k used different k; unscored trials showed scores; and at 720 trials the page was dominated by three unbounded lists. All fixed as the rows above describe. |
| Follow-up before M5 | Asked for by the user with their yes to (2) and (3) below. A `collect_error` record now says whose it was (`collect_cause`, §6), in doubt the agent's; the report flags (⚑) an arm with unscored trials its agent caused or may have caused (§9): by its name, in its success cell, in the lead, in the exit table with its primary success if they had failed, and first among the unscored trials to read. The trial-record change only adds a field. Checks: 162 unit tests pass (13 causes, each failure path once; the flag, its bound and its labels); the self-test gains an agent that swaps its repository for a link to the pristine copy, refused as the agent's doing, and the oversized-transcript check now requires the agent as cause; `python3 -m bench selftest`: 113/113 pass. Mutation, by hand: classing Docker's own exit codes, a refused archive, a missing repository, an inconsistent patch or every failure the other way, and flagging a harness fault or never flagging a silent monitor, each fails a unit test. A helper named `fail` in the new trial test first shadowed `TestCase.fail`, so no assertion in that class could fail; the mutation check found it. |
| Decided in M4 | (1) A watchdog kill keeps its feature and partial scores (§9); the user confirmed this rule on 2026-12-13. (2) `collect_error` is unscored like the other harness exits (§6 already gave it no grade). (3) The M2 review's deferred question, whether agent-caused unscored exits (`watchdog_error`, `collect_error`) should count against the arm: they are left out of scores and shown per arm, with the resolve rate if every unscored trial had failed as a bound, so an arm that triggers them stands out without a harness fault ever scoring as an arm's failure. The user confirmed (2) and (3) on 2026-12-13 and asked for a follow-up before M5 that records whether a collection failure was the agent's doing and flags such arms in the headline. (4) Primary success weighs each task the same, with a two-stage bootstrap interval that keeps tasks as the unit; resolve rate keeps its Wilson interval over trials (§10). (5) The default baseline and the headline's verdict words (§10). (6) One k for pass@k across arms (§10). |
| Not built | From §9's `super-team-codex` list: first-pass verification rate, fix-loop depth, wasted Codex work and orchestrator cost per worker. They need attempt-level data the probe doesn't record yet (it counts attempts by role) and a link from each Codex rollout to its attempt, best designed against M5's first `super-team-codex` transcripts. Takeovers are built, for every arm. Diff hygiene beyond lint (files touched outside the expected area, diff size against the reference) isn't in the report. |

**Residuals.** Relative links work only while the page stays where it was written. Linked agent-written files (transcripts, the agent's stream) open as text in Chromium, checked with a file that holds a script; other browsers' handling of `file://` pages without an HTML extension wasn't checked. The Gantt shows a resumed Claude subagent as one bar across its idle gap, and Codex turns only as they appear in rollouts; a worker whose transcript the agent deleted is missing. Transcript timestamps are agent-writable within the trial's window, so a forged timeline can mislead the process metrics, though not the scores. Takeovers count edit tool calls, not edits made through `Bash`. Pareto labels are placed by estimated text width, so a very crowded plot can still overlap; every value is also in the tables. Gantt charts stop at 40 per arm; the rest are counted, and their transcripts stay linked. Folded sections print folded: CSS can't open them, and the page has no script.

## 14. Open decisions

1. **Public or private repo?** Designing for other users (starter suite, `local/` split) makes sense either way, but if it will be public, the starter tasks must be ones we can license and publish. *Decided:* public, Apache-2.0 (`psymark/swe-orchestration-bench`).
2. **Starter-suite language and mix.** The proposal is Python-only first (§3.3), adding TypeScript later from CooperBench. Should one XL LoLBench task be in the suite from the start, or kept for occasional stress tests?
3. **What `super-team-lite` drops.** Specialist review? Checkpointing? Separate verifiers per lane? Each choice can be its own ablation arm, which tells us which piece of the super team is actually paying for itself. *2026-12-14:* not in M5 (§10.1); settled when the skill is written.
4. **Quota split.** Decided: runs use subscriptions only (§5.1). Still open: how much of each week's quota the bench may use, and whether a bigger plan for the benchmark period is worth it once calibration shows tokens per trial. On the smallest paid tiers, quota will be tight. *M3 calibration (§13.4):* on Pro, one five-hour window holds about $15 of API-equivalent dollars and a week about $180, so a single trial that uses its whole dollar limit on a large greenfield task needs about four windows. *2026-12-14 (user):* the bench needs a mode that fits a trial into one five-hour window on a Pro plan, and M5 runs in it (§5.2, §10.1 gate 6). How much of each week the bench may use is still open. *2026-12-14:* M5's stopping rule (item 17) takes its end date from this decision. A counted trial that uses its whole window budget moves the seven-day window by about 6%, so M5's 18 large-task trials need a little more than one week's window, before calibration and the control task.
5. **Network policy during runs:** a strict allowlist (recommended) or open access.
6. **Bench budget:** how many trials per week you're willing to spend quota on. This sets k and the suite size.
7. **Decision rules:** the adoption thresholds per comparison, written down before the first counted trial. *Decided 2026-12-14 for M5:* §10.1, confirmed by the user as drafted, then amended before any trial (amendments 1 and 2). What the amendments change beyond the user's own decisions is *awaiting the user's confirmation*, as items 11 to 19.
8. **Codex sandbox relaxation (from M0, §5.0.1).** Decided 2026-12-10: the 5-syscall seccomp addition, for Codex arms only.
9. **SWE-bench Pro licence.** Its dataset card grants no licence (§3.3.1). Fine for private use; for a public starter manifest, ask Scale or use only the other sources. *Decided 2026-12-11:* SWE-bench Pro is out of the public task set. The large tasks come from NL2Repo-Pro (Apache-2.0) and RoadmapBench (MIT), after FeatureBench Fast lv1 was set aside (§3.3, changed 2026-12-12). A user may still convert it for private use under `local/tasks/`, and M3 may scout its V2 Python tasks for that.
10. **Does `solo-claude` keep Claude Code's built-in subagents?** In M3's calibration it fanned out to 8 of them unprompted (§13.4). Keeping them makes the baseline what a user gets out of the box; disallowing the Agent tool makes it a single agent. Proposed: keep `solo-claude` as shipped, and add a single-agent arm to measure what the built-in fan-out buys. *Decided 2026-12-14 (§10.1, amendment 1):* `solo-claude` stays as shipped and is the only Claude baseline in M5. No single-agent arm runs in M5.

*Items 11 to 19 (2026-12-14) are the changes §10.1's amendments 1 and 2 make to the confirmed M5 decision rule, beyond the user's own decisions. Each is awaiting the user's confirmation. Until the user answers, the option marked "in force" is the one §10.1 states, and no counted M5 trial runs on it.*

11. **Which large tasks decide (the 10% minimum).** As confirmed, the decision is undecided "if neither arm scores at least 10% on any large task". Read over all three tasks, one task where both arms score 0 pins the interval's lower bound at 0: B could be rejected but never adopted. The options considered:
    - (a) the confirmed reading, over all tasks;
    - (b) the 10% applies per task: a large task on which neither arm averages 10% is left out of the decision;
    - (c) as (b), but undecided when fewer than two tasks are left;
    - (d) drop cubed and pdm before the comparison, saving about 12 window budgets (item 4).

    *In force:* (b), with all three tasks run. It decides nothing on a task that can't tell the arms apart, in either direction: under (a), B 7 points ahead on PyG with the other two tasks at 0 is rejected, while on PyG alone it is undecided. An adopt over one task holds for that task, and like every M5 decision it is provisional until the reserved tasks (§13.4). (c) is stricter, but M3's calibration makes PyG the likely only task left, so it would leave M5 undecided by design.
12. **The window mode's numbers for counted trials (§10.1 gate 6).** A five-hour window share of at most 10% at the start, a window budget of 70% and the 90% quota stop as the backstop. The options considered:
    - (a) these numbers;
    - (b) a 60% window budget, with more room for requests in flight but less work per trial, so more tasks fall under the 10% minimum;
    - (c) no window mode, on a plan whose window holds a whole trial (item 4).

    *In force:* (a). A kill at 80% at the latest leaves 10% of the window before the quota stop, the headroom M3's calibration advised for requests in flight (§13.4). Calibration measures the overshoot; if it is larger, (b) is the fallback.
13. **Gate 6's other conditions.** A seven-day window share of at most 80% at the start. A quota stop after the start, or $1 of API-equivalent dollars with no five-hour reading, counts as an unscored trial its agent may have caused (⚑). The window kill has its own exit reason, `window_budget` (§5.2). The options considered:
    - (a) check only the five-hour window, as amendment 1 drafted;
    - (b) these conditions.

    *In force:* (b). Without them, a trial that starts near the weekly limit, or an agent that forges a usage reading, can turn a bad trial into a quiet re-run.
14. **Overclaiming (§10.1 gate 5).** The options considered:
    - (a) B overclaims in at most one more counted large-task trial than A, whatever their exit, as confirmed;
    - (b) amendment 1's count, over trials that ended by themselves, with a 15-point share.

    *In force:* (a), the stricter. (b) rested on a wrong premise, since a killed trial keeps its claim. Almost every window-mode trial is killed, so it would have counted almost nothing.
15. **What failing each gate means.** The options considered:
    - (a) as confirmed, the gates don't say;
    - (b) the outcomes in §10.1.

    *In force:* (b). Under it, quota stops at the start, harness faults and trials with a reliability warning are re-run to fill their cells, and the warning stays with its arm. A comparison stopped early is read over its complete tasks, and with none complete it is undecided. A trial run off the frozen setup is re-run, and if that setup can't be had again the decision is undecided. Failing gate 4 or 5 means B isn't adopted; a warning on A blocks rejecting B until it is read. A trial not in the window mode is re-run in it. Every failure ends in a re-run, "not adopted" or undecided, never in an adopt.
16. **Other use of the account during a counted trial.** The options considered:
    - (a) rely on the operator, as amendment 1 drafted;
    - (b) a counted trial whose window share per API-equivalent dollar is more than 1.5× its arm's median is treated as one its agent may have caused, and re-run;
    - (c) the same at 1.25×.

    *In force:* (b). (c) would re-run more trials whose share is only noisy. Calibration shows how much the share varies, and the user may set the bar from that.
17. **How M5 is run: order, stopping and calibration.** The options considered:
    - (a) as confirmed: the operator chooses the order and when to stop, and "the calibration run" isn't defined;
    - (b) `local/m5/runs.yaml` fixes the task order (PyG 2.7.0, cubed, pdm, then the control task), and the arms take turns. The comparison stops early only when the seven-day window can't fit the next trial before the end date set by item 4. Calibration is every trial before the first counted one.

    *In force:* (b). It leaves no choice to make once results are in view. Its end date waits on item 4.
18. **What is frozen, and which model runs.** For what is frozen, the options considered:
    - (a) as confirmed: the arm files, skill commits, models and effort;
    - (b) also the task files and their dollar limits, a clean bench commit, the image ids, and the install and task-base hashes. Before the first counted trial, the record gains the effort and hashes of the arm and task files.

    For the model:
    - (c) the arm files' Opus 5.5 at high effort;
    - (d) a model chosen in calibration;
    - (e) Sonnet if quota is short, as the confirmed draft allowed.

    *In force:* (b) with (c). Any other model or effort is the user's choice after calibration.
19. **How the decision is read.** The options considered:
    - (a) as confirmed: `bench report` over the large tasks' runs;
    - (b) one trial per `bench run` and a run list. A report over all large tasks gives the 10% minimum and gate 5, and a decision report over the tasks that pass. Both are two-arm reports with A as `--baseline`, at 2,000 draws and the default seed, built once each. The decision is read from the numbers at one decimal, not from the verdict word, and adopt and reject hold "within one window budget".

    *In force:* (b). Under (a), a decision near a bar could change with the report's other arms or its seed.
