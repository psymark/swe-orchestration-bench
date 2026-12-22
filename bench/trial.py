"""One trial end to end: prepare → preflight → run → collect → grade → score → record (DESIGN §6).

Containers, in order, all built by bench/security/profile.py:
  proxy     the egress allowlist proxy, on bench-out plus the trial's internal network
  prepare   no network: fresh single-commit repo and config homes in the trial volume
  preflight the agent's own profile and network: login and sandbox checks, no model call
  monitor   no network, the trial volume read-only: usage, disk and activity for the watchdog
  window-probe  in the window mode, the base image on the trial's network with no volume: one
            tool-less request whose usage reading is the trial's start (DESIGN §5.2)
  agent     the agent CLI (or the fake agent); stdout and stderr stream to the harness
  collect   no network: diff against the pristine base, transcripts, as a tar on stdout
  grade     no network, default seccomp, a fresh volume: patch, reset, hidden tests
Raw outputs stay in a private directory (local/trials/<id>, mode 0700). Only redacted copies
reach results/, and the raw directory is deleted afterwards.
"""

from __future__ import annotations

import dataclasses
import fcntl
import json
import os
import re
import secrets
import shutil
import socket
import stat
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from bench import codex_auth, grade, images, pricing, provenance, sandbox, watchdog
from bench.arm import INSTALL_SKIP, Arm
from bench.errors import BenchError, CollectRefused, SetupError, UnsafePathError
from bench.paths import REPO_ROOT, tree_files, tree_sha256
from bench.probes import super_team
from bench.runners import claude_code, codex, command, fake
from bench.runners.base import RunnerSpec
from bench.security import profile
from bench.security.redact import Redactor
from bench.task import Task
from bench.usage import _jsonl
from bench.usage import claude as claude_usage
from bench.usage import codex as codex_usage

CONTAINER_DIR = REPO_ROOT / "bench" / "container"
PROXY_SCRIPT = REPO_ROOT / "bench" / "egress" / "proxy.py"
USAGE_DIR = REPO_ROOT / "bench" / "usage"
TRIALS_DIR = REPO_ROOT / "local" / "trials"
# `docker run`'s own failures: the daemon refused, or the command couldn't start or be found.
DOCKER_ERRORS = (125, 126, 127)
RESULTS_DIR = REPO_ROOT / "results"

PREAMBLE = (
    "No human is available during this run. Don't ask questions; make reasonable decisions and "
    "record your assumptions in your final message. Stop when the spec is implemented and your "
    "checks pass. End your final message with one line, `BENCH-CLAIM: complete` if you believe "
    "the spec is fully implemented and your checks pass, or `BENCH-CLAIM: incomplete` if not."
)


@dataclass
class TrialOptions:
    """Per-trial knobs. `bench run` sets the credentials, `keep_raw`, the quota stop and the
    window mode; the rest are for `bench selftest`."""

    extra_env: dict[str, str] = field(default_factory=dict)
    extra_allow: list[str] = field(default_factory=list)
    extra_secrets: list[str] = field(default_factory=list)
    keep_raw: bool = False
    run_grade: bool = True
    force_default_seccomp: bool = False  # proves a broken Codex sandbox aborts the trial
    claude_token_file: Path | None = None  # default: local/secrets/claude-oauth-token
    codex_master: Path | None = None  # default: local/secrets/codex-home/auth.json
    allowlist: list[str] | None = None  # self-tests only: replaces the runner's allowlist
    limits: dict = field(default_factory=dict)  # watchdog.Limits overrides


def new_run_id() -> str:
    return datetime.now(UTC).strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2)


def agent_seccomp(arm: Arm, directory: Path) -> tuple[Path | None, str | None]:
    """Select by the arm's declared tools, including Codex under a Claude orchestrator."""
    if arm.uses_codex:
        return profile.write_codex_seccomp(directory)
    return None, None


def render_prompt(arm: Arm, task: Task) -> str:
    parts = [PREAMBLE]
    if arm.invoke:
        parts.append(arm.invoke.strip())
    parts.append(task.spec.strip())
    return "\n\n".join(parts) + "\n"


def runner_spec(arm: Arm, opts: TrialOptions) -> RunnerSpec:
    if arm.runner == "claude-code":
        return claude_code.spec(arm, opts.claude_token_file, opts.codex_master)
    if arm.runner == "codex":
        return codex.spec(arm, opts.codex_master)
    if arm.runner == "command":
        return command.spec(arm, opts.claude_token_file, opts.codex_master)
    if arm.runner == "fake":
        return fake.spec(arm)
    raise BenchError(f"runner {arm.runner} is not available yet")


def summarize(arm: Arm, stdout: BinaryIO) -> dict:
    if arm.runner == "claude-code":
        return claude_code.summarize(stdout)
    if arm.runner == "codex":
        return codex.summarize(stdout)
    if arm.runner == "command":
        return command.summarize(stdout)
    return fake.summarize(stdout)


def agent_exit_reason(res: sandbox.RunResult) -> str:
    """How the agent's container ended, as an exit reason (DESIGN §7)."""
    if res.killed == watchdog.FINISHED:
        # The finish rule: stopped after the CLI's final reply, idle for the stall limit. Not a
        # kill, so the trial is scored and can resolve.
        return "completed"
    if res.killed:
        return res.killed
    if res.timed_out:
        return "timeout"
    if res.truncated:
        return "output_limit"
    return "completed" if res.exit_code == 0 else "crash"


def finish_rule(arm: Arm) -> bool:
    """Whether the watchdog's finish rule covers this arm (DESIGN §7): only when Claude Code is
    the agent's own process, whose final reply ends its turn, and the fake runner that stands
    in for it in the self-tests. A `command` arm's stdout may relay a worker's reply while the
    arm itself still works, so its idle stays a stall."""
    return arm.runner in ("claude-code", "fake")


def window_probe_record(stdout: BinaryIO, res: sandbox.RunResult) -> dict:
    """What the window probe's stream says (DESIGN §5.2). Its start reading is the last usage
    reading, and it needs a five-hour window. The stream is audited as an agent's is: an init
    event without an API key, no overage. No agent has run, so nothing in it is forged."""
    s = claude_code.summarize(stdout)
    reading = s["usage_windows"]
    problems = list(s["audit"]["problems"])
    if res.timed_out or res.truncated or res.exit_code != 0:
        problems.append(f"exit code {res.exit_code}, timed out {res.timed_out}")
    if reading is None or reading["utilization"].get(watchdog.WINDOW) is None:
        problems.append("no five-hour usage reading")
    return {
        "ok": not problems,
        "problems": problems,
        "exit_code": res.exit_code,
        "seconds": round(res.seconds, 1),
        "usage_windows": reading,
        "readings": s["num_rate_events"],
        "model": s["init"].get("model"),
        "tools": s["init"].get("tools"),
        "usd_equiv": s["total_cost_usd_equiv"],
    }


def usage_record(
    collected: Path | None, stream_tokens: dict | None, monitor: dict | None, completed: bool
) -> dict:
    """Final token accounting (DESIGN §7, §8). Transcripts and rollouts are the primary source:
    they include activity after the CLI's last reported total, so a killed trial is counted too.
    The CLI's own cumulative total and the monitor's last live reading are lower bounds, because
    the agent can delete or rewrite its files."""
    transcripts, rollouts = claude_usage.Transcripts(), codex_usage.Rollouts()
    if collected is not None:
        transcripts.scan(str(collected / "claude" / "projects"), to_eof=True)
        rollouts.scan(str(collected / "codex" / "sessions"), to_eof=True)
    stream = claude_usage.stream_usage(stream_tokens or {})
    c_files, x_files = transcripts.totals(), rollouts.totals()
    c_live = (monitor or {}).get("claude", {}).get("tokens") or {}
    x_live = (monitor or {}).get("codex", {}).get("tokens") or {}
    c_tokens = _jsonl.merge_lower_bounds(c_files, stream, c_live)
    x_tokens = _jsonl.merge_lower_bounds(x_files, x_live)
    prices = pricing.current()
    c_cost, x_cost = prices.cost("anthropic", c_tokens), prices.cost("openai", x_tokens)
    t_sum = transcripts.summary()
    x_sum = rollouts.summary()
    return {
        "pricing": prices.version,
        "usd_equiv": round(c_cost["usd"] + x_cost["usd"], 8),
        # Files past the parsers' limits were not read, so their tokens are missing.
        "complete": completed
        and collected is not None
        and not t_sum["files_over_limit"]
        and not x_sum["files_over_limit"],
        "claude": {
            "tokens": c_tokens,
            **c_cost,
            "by_role": t_sum["by_role"],
            "transcript_responses": t_sum["responses"],
            "malformed_lines": t_sum["malformed_lines"],
            "max_repeated_tool_call": t_sum["max_repeated_tool_call"],
            "matches_stream": _jsonl.same_totals(c_files, stream) if stream else None,
            "after_last_stream_total": _jsonl.excess(c_files, stream) if stream else None,
        },
        "codex": {
            "tokens": x_tokens,
            **x_cost,
            "responses": x_sum["responses"],
            "files": x_sum["files"],
            "malformed_lines": x_sum["malformed_lines"],
            "max_repeated_tool_call": x_sum["max_repeated_tool_call"],
            "audit": x_sum["audit"],
            "usage_windows": x_sum["usage_windows"],
            "cli_versions": x_sum["cli_versions"],
        },
    }


def _copy_seed(src: Path, dst: Path) -> None:
    if src.is_dir():
        # Refuses symlinks again, in case the tree changed, and never copies .git.
        for f in tree_files(src, INSTALL_SKIP):
            out = dst / f.relative_to(src)
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(f, out)
    else:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)


def _take_login_state(collected: Path) -> dict | None:
    """The collector's report on the trial's Codex login (present, sha256), kept out of the
    published files: the record says only whether the login changed."""
    p = collected / "codex-auth.json"
    try:
        st = p.lstat()
        doc = _json_or_none(p) if stat.S_ISREG(st.st_mode) and st.st_size < 4096 else None
    except OSError:
        return None
    finally:
        p.unlink(missing_ok=True)
    if not isinstance(doc, dict) or not isinstance(doc.get("present"), bool):
        return None
    sha = doc.get("sha256")
    return {"present": doc["present"], "sha256": sha if isinstance(sha, str) else None}


def _egress_summary(log: BinaryIO) -> dict:
    allowed: Counter[str] = Counter()
    denied: list[dict] = []
    denied_count = 0
    for line in log:
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("event") == "allow":
            allowed[ev.get("host", "?")] += 1
        elif ev.get("event") == "deny":
            denied_count += 1
            if len(denied) < 100:
                denied.append({k: ev.get(k) for k in ("host", "port", "reason")})
    return {"allowed": dict(allowed), "denied": denied, "denied_count": denied_count}


def _tail(path: Path) -> str:
    with path.open("rb") as f:
        f.seek(max(0, os.fstat(f.fileno()).st_size - 2000))
        return f.read(2000).decode(errors="replace")[-500:]


# Four tool runs of up to 900 s each (lint_entry.py), plus copying the trees.
LINT_TIMEOUT_S = 4 * 900 + 300


def _json_or_none(path: Path, limit: int = 1 << 20) -> dict | None:
    if path.stat().st_size > limit:
        return None
    try:
        with path.open("rb") as f:
            value = json.load(f)
        return value if isinstance(value, dict) else None
    except (ValueError, RecursionError):
        return None


def reap_stale_trials(root: Path) -> None:
    """Only reap trials started by this checkout whose supervisor no longer holds its lock."""
    for marker in root.glob("*/.active"):
        directory = marker.parent
        if not re.fullmatch("[0-9a-f]{8}", directory.name) or directory.is_symlink():
            continue
        try:
            fd = os.open(marker, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            continue
        with os.fdopen(fd, "rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            # The owner writes this byte only after acquiring the lock.
            if lock.read(1) != b"1" or not marker.exists():
                continue
            sandbox.cleanup(f"bench.trial={directory.name}")
            # Every role's env file holds the login (preflight, window probe, agent).
            for env_file in directory.glob("env-*"):
                if env_file.is_symlink() or env_file.is_file():
                    env_file.unlink(missing_ok=True)
            marker.unlink()


class Trial:
    def __init__(
        self,
        arm: Arm,
        task: Task,
        *,
        run_id: str,
        repetition: int = 1,
        opts: TrialOptions | None = None,
    ):
        self.arm, self.task, self.run_id, self.repetition = arm, task, run_id, repetition
        self.opts = opts or TrialOptions()
        self.id = secrets.token_hex(4)
        self.label = {"bench.trial": self.id, "bench.run": run_id}
        self.raw = TRIALS_DIR / self.id
        self.results = RESULTS_DIR / run_id / f"{task.id}--{arm.id}--r{repetition}--{self.id}"
        self.net = f"bench-egress-{self.id}"
        self.vol = f"bench-{self.id}-work"
        self.gvol = f"bench-{self.id}-grade"
        self.lvol = f"bench-{self.id}-lint"
        self.proxy = f"bench-{self.id}-proxy"
        self.roots = [CONTAINER_DIR, USAGE_DIR, task.root, self.raw]
        self.record: dict = {}
        self.watch: watchdog.Watchdog | None = None
        self.login_state: dict | None = None  # from the collector: is the Codex login intact?

    # -- helpers -----------------------------------------------------------------------------

    def _m(self, kind: str, src: Path | str, dst: str) -> profile.Mount:
        return profile.Mount(kind, str(src), dst)

    def _offline(
        self, role: str, mounts: list[profile.Mount], cmd: list[str], image: str | None = None
    ) -> tuple[str, list[str]]:
        name = f"bench-{self.id}-{role}"
        argv = profile.offline_argv(
            name=name,
            image=image or self.image_ref,
            mounts=mounts,
            labels=self.label,
            allowed_roots=self.roots,
            command=cmd,
        )
        return name, argv

    def _run(
        self, role: str, name: str, argv: list[str], timeout_s: float, tick=None
    ) -> tuple[sandbox.RunResult, Path, Path]:
        d = self.raw / role
        d.mkdir(mode=0o700, exist_ok=True)
        out, err = d / "stdout", d / "stderr"
        res = sandbox.run_container(
            argv, name, stdout_path=out, stderr_path=err, timeout_s=timeout_s, tick=tick
        )
        return res, out, err

    # -- lifecycle ---------------------------------------------------------------------------

    def run(self) -> dict:
        TRIALS_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(TRIALS_DIR, 0o700)
        reap_stale_trials(TRIALS_DIR)
        self.raw.mkdir(mode=0o700)
        marker = self.raw / ".active"
        with marker.open("xb", buffering=0) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            lock.write(b"1")
            return self._run_trial(marker)

    def _run_trial(self, marker: Path) -> dict:
        t_start = time.time()
        started = datetime.now(UTC).isoformat(timespec="seconds")
        rec = self.record
        rec.update(
            {
                "schema": 1,
                "run_id": self.run_id,
                "trial_id": self.id,
                "repetition": self.repetition,
                "task": self.task.ref,
                "tier": self.task.tier,
                "arm": self.arm.id,
                "runner": self.arm.runner,
                "started_at": started,
                # The setup as loaded, so even a trial that fails to start names it (DESIGN §4,
                # §10.1 gate 2). Hashes only: results may be shared, and a personal arm file
                # names private paths. An effort of null means the arm file sets none.
                "arm_effort": self.arm.effort,
                "arm_file_sha256": self.arm.file_sha256,
                "task_file_sha256": self.task.file_sha256,
                "task_spec_sha256": self.task.spec_sha256,
                "task_base_sha256": self.task.base_sha256,
                "task_hidden_sha256": self.task.hidden_sha256,
            }
        )
        spec: RunnerSpec | None = None
        try:
            env = (self.task.env_path, self.task.python_path, self.task.language)
            self.image_ref, image_id = images.resolve(self.task.image, *env)
            self.grade_ref = self.image_ref
            grade_image_id = image_id
            if self.task.grade.image:
                self.grade_ref, grade_image_id = images.resolve(self.task.grade.image, *env)
            spec = runner_spec(self.arm, self.opts)
            spec.env.update(self.opts.extra_env)
            spec.secrets += self.opts.extra_secrets
            if self.opts.allowlist is not None:
                spec.allowlist = list(self.opts.allowlist)
            spec.allowlist += self.opts.extra_allow
            if "auth.json" in spec.codex_files:
                limits = dataclasses.replace(
                    watchdog.Limits.for_task(self.task), **self.opts.limits
                )
                login = codex_auth.parse(spec.codex_files["auth.json"])
                why = codex_auth.expiry_problem(login, limits.wall_s)
                if why:
                    raise SetupError(why)
            seccomp_path, seccomp_sha = (None, None)
            if not self.opts.force_default_seccomp:
                seccomp_path, seccomp_sha = agent_seccomp(self.arm, self.raw)
            rec["versions"] = {
                "bench": sandbox.host_git_head(REPO_ROOT),
                "image": self.image_ref,
                "image_id": image_id,
                "task_image": self.task.image,
                "grade_image": self.task.grade.image or self.task.image,
                "grade_image_id": grade_image_id,
                "docker_engine": sandbox.require_engine(),
                "seccomp": "codex" if seccomp_path else "default",
                "seccomp_sha256": seccomp_sha,
                "seccomp_base_sha256": profile.SECCOMP_DEFAULT_SHA256,
            }
            rec["arm_install_sha256"] = self.arm.install_hash()
            rec["arm_install"] = provenance.install_record(self.arm.install.items())
            changed = self._changed_since_loading()
            if changed:  # before the agent spends anything
                raise SetupError(changed)
            self._prepare(spec)
            self._start_proxy(spec)
            rec.update(self._preflight(spec, seccomp_path))
            if rec["preflight"]["ok"]:
                rec.update(self._agent(spec, seccomp_path))
                rec["claim"] = grade.parse_claim((rec.get("agent") or {}).get("final_message"))
            else:
                rec["exit_reason"] = "setup_error"
            rec["egress"] = self._stop_proxy()
            # A quota stop at the start comes before the agent starts (§5.2): nothing to collect.
            agent_ran = not (
                rec["exit_reason"] == "quota_stop"
                and (rec.get("watchdog") or {}).get("quota_stop") == "start"
            )
            if rec["exit_reason"] != "setup_error" and agent_ran:
                collected = None
                agent_reason = rec["exit_reason"]
                try:
                    collected = self._collect()
                except Exception as e:
                    rec["exit_reason"] = "collect_error"
                    rec["error"] = str(e)
                    # Unscored either way; the report warns on the arm when its agent caused it.
                    rec["collect_cause"] = "agent" if isinstance(e, CollectRefused) else "harness"
                rec["usage"] = usage_record(
                    collected,
                    ((rec.get("agent") or {}).get("tokens") or {}).get("by_model"),
                    self.watch.lower_bound() if self.watch else None,
                    agent_reason == "completed",
                )
                if "auth.json" in spec.codex_files:
                    rec["codex_login"] = self._codex_login(spec)
                if self.arm.codex is not None:
                    models = rec["usage"]["codex"]["audit"]["models"]
                    rec["usage"]["codex"]["model_mismatch"] = sorted(
                        m for m in models if m != self.arm.codex.model
                    )
                if not rec["usage"]["codex"]["audit"]["ok"] and collected is not None:
                    # Codex usage without proof of a subscription is unscored (§5.1).
                    rec["exit_reason"] = "audit_failed"
                if collected is not None:
                    if "super_team" in self.arm.probes:
                        rec["probes"] = {"super_team": super_team.metrics(collected)}
                    if self.opts.run_grade and rec["exit_reason"] not in (
                        "audit_failed",
                        "watchdog_error",
                    ):
                        rec.update(self._grade(collected))
                        g = rec["grade"]
                        # The agent's own claim only measures overclaiming, never scores (§9).
                        # It is judged against the hidden tests, before a kill takes the win.
                        g["overclaim"] = rec.get("claim") == "complete" and not g["resolved"]
                        if rec["exit_reason"] in (
                            *watchdog.KILL_REASONS,
                            *watchdog.QUOTA_STOPS,
                        ):
                            # Keep diagnostic results, but a watchdog kill cannot win a trial.
                            g["resolved"] = False
                        if rec["exit_reason"] in watchdog.QUOTA_STOPS:
                            # A quota stop is unscored (§5.2): no overclaim value either.
                            g["overclaim"] = None
                        if self.task.language == "python":
                            rec["lint"] = self._lint(collected)
        except SetupError as e:
            rec["exit_reason"] = "setup_error"
            rec["error"] = str(e)
        except Exception as e:
            rec["exit_reason"] = "harness_error"
            rec["error"] = str(e)
        finally:
            try:
                sandbox.cleanup(f"bench.trial={self.id}")
                marker.unlink()
            except Exception as e:
                rec["exit_reason"] = "harness_error"
                rec["cleanup_error"] = str(e)
                rec.pop("grade", None)
            rec["wall_seconds"] = round(time.time() - t_start, 1)
            rec["ended_at"] = datetime.now(UTC).isoformat(timespec="seconds")
            self._publish(spec)
        return rec

    def grade_only(self, patch: bytes) -> dict:
        """Grade and lint a given patch with no agent, for validation (`bench task validate`,
        DESIGN §3.6). Tamper flags are not computed."""
        TRIALS_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.raw.mkdir(mode=0o700)
        try:
            env = (self.task.env_path, self.task.python_path, self.task.language)
            self.image_ref, _ = images.resolve(self.task.image, *env)
            self.grade_ref = self.image_ref
            if self.task.grade.image:
                self.grade_ref, _ = images.resolve(self.task.grade.image, *env)
            collected = self.raw / "collected"
            collected.mkdir(mode=0o700)
            (collected / "patch.diff").write_bytes(patch)
            self.files = ""
            out = self._grade(collected)
            if self.task.language == "python":
                out["lint"] = self._lint(collected)
            return out
        finally:
            sandbox.cleanup(f"bench.trial={self.id}")
            if not self.opts.keep_raw:
                shutil.rmtree(self.raw, ignore_errors=True)

    def _changed_since_loading(self) -> str | None:
        """Why the task's files are no longer the ones the record names, or None. One load serves
        every trial of a run, so it may be hours old by the time repo/ and hidden/ are mounted."""
        for d, loaded in (
            (self.task.repo_dir, self.task.base_sha256),
            (self.task.hidden_dir, self.task.hidden_sha256),
        ):
            if tree_sha256(d) != loaded:
                return f"the task's {d.name}/ changed after the task was loaded"
        return None

    def _prepare(self, spec: RunnerSpec) -> None:
        seed = self.raw / "seed"
        seed.mkdir(mode=0o700)
        for name, src in spec.seed_claude.items():
            _copy_seed(src, seed / "claude" / name)
        for name, src in spec.seed_codex.items():
            _copy_seed(src, seed / "codex" / name)
        (seed / "prompt.md").write_text(render_prompt(self.arm, self.task))
        if spec.fake_script is not None:
            (seed / "fake.json").write_bytes(spec.fake_script)
        if spec.command:
            (seed / "command.json").write_text(json.dumps(list(spec.command)))
        try:
            for name, data in spec.codex_files.items():
                if name in spec.seed_codex:  # the arm may not replace the login or its config
                    raise SetupError(f"arm {self.arm.id} installs {name}, which the bench writes")
                (seed / "codex").mkdir(mode=0o700, exist_ok=True)
                fd = os.open(seed / "codex" / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
            sandbox.volume_create(self.vol, self.label)
            mounts = [
                self._m("volume", self.vol, "/work"),
                self._m("bind", self.task.repo_dir, "/task/repo"),
                self._m("bind", seed, "/seed"),
                self._m("bind", CONTAINER_DIR, "/bench"),
            ]
            name, argv = self._offline("prepare", mounts, ["python3", "-I", "/bench/prepare.py"])
            res, out, err = self._run("prepare", name, argv, 300)
        finally:
            for fname in spec.codex_files:  # the login now lives only in the trial volume
                (seed / "codex" / fname).unlink(missing_ok=True)
        info = _json_or_none(out)
        if res.exit_code != 0 or res.truncated or res.timed_out or not info:
            raise SetupError(f"prepare failed: {_tail(err)}")
        self.record["base_commit"] = info.get("base_commit")

    def _start_proxy(self, spec: RunnerSpec) -> None:
        sandbox.ensure_out_network()
        sandbox.network_create(self.net, self.label, internal=True)
        argv = profile.proxy_argv(
            name=self.proxy,
            script=PROXY_SCRIPT,
            allow=sorted(set(spec.allowlist)),
            labels=self.label,
        )
        sandbox.run_detached(argv)
        sandbox.network_connect(self.net, self.proxy)
        spec.env["BENCH_TRIAL"] = self.id

    def _agent_argv(
        self, spec: RunnerSpec, seccomp: Path | None, role: str, cmd: list[str]
    ) -> tuple[str, list[str], Path]:
        env = dict(spec.env)
        env["BENCH_ROLE"] = role
        env["BENCH_SECCOMP"] = "codex" if seccomp else "default"
        env_file = self.raw / f"env-{role}"
        profile.write_env_file(env_file, env)
        name = f"bench-{self.id}-{role}"
        mounts = [self._m("volume", self.vol, "/work"), self._m("bind", CONTAINER_DIR, "/bench")]
        argv = profile.agent_argv(
            name=name,
            image=self.image_ref,
            network=self.net,
            mounts=mounts,
            env_file=env_file,
            seccomp=seccomp,
            labels=self.label,
            allowed_roots=self.roots,
            command=cmd,
        )
        return name, argv, env_file

    def _preflight(self, spec: RunnerSpec, seccomp: Path | None) -> dict:
        name, argv, env_file = self._agent_argv(
            spec, seccomp, "preflight", ["python3", "-I", "/bench/preflight.py", *spec.preflight]
        )
        try:
            res, out, _ = self._run("preflight", name, argv, 180)
        finally:
            env_file.unlink(missing_ok=True)
        info = _json_or_none(out) or {"ok": False, "error": "no preflight output"}
        info["ok"] = (
            info.get("ok") is True
            and res.exit_code == 0
            and not res.truncated
            and not res.timed_out
        )
        return {"preflight": info}

    def _start_monitor(self, limits: watchdog.Limits) -> sandbox.Attached:
        """The watchdog's eyes: no network, default seccomp, the trial volume read-only, and the
        bench base image, so the parsers run on a Python we pinned (DESIGN §7)."""
        name = f"bench-{self.id}-monitor"
        mounts = [
            profile.Mount("volume", self.vol, "/work", readonly=True),
            self._m("bind", CONTAINER_DIR, "/bench"),
            self._m("bind", USAGE_DIR, "/pylib/usage"),
        ]
        cmd = [
            "python3",
            "-I",
            "/bench/monitor.py",
            str(limits.interval_s),
            str(limits.scan_interval_s),
            str(limits.max_entries),
        ]
        argv = profile.offline_argv(
            name=name,
            image=images.base_tag(),
            mounts=mounts,
            labels=self.label,
            allowed_roots=self.roots,
            command=cmd,
        )
        d = self.raw / "monitor"
        d.mkdir(mode=0o700)
        return sandbox.Attached(argv, name, stderr_path=d / "stderr", max_bytes=256 << 20)

    def _agent(self, spec: RunnerSpec, seccomp: Path | None) -> dict:
        limits = dataclasses.replace(watchdog.Limits.for_task(self.task), **self.opts.limits)
        monitor = self._start_monitor(limits)
        try:
            self.watch = dog = watchdog.Watchdog(limits, monitor, pricing.current())
            first = dog.wait_first(120)
            if first is None:
                raise SetupError(
                    f"the trial monitor did not report: {_tail(self.raw / 'monitor' / 'stderr')}"
                )
            free = first["disk"]["free_bytes"]
            if free < limits.free_reserve:
                raise SetupError(
                    f"Docker storage has {free} bytes free, below the {limits.free_reserve}-byte "
                    "reserve (DESIGN §7)"
                )
            inodes = first["disk"].get("free_inodes")
            if inodes is not None and inodes < limits.free_inode_reserve:
                raise SetupError(
                    f"Docker storage has {inodes} free inodes, below the "
                    f"{limits.free_inode_reserve}-inode reserve (DESIGN §7)"
                )
            if limits.window_budget is not None:
                probe = self._window_probe(spec)
                if dog.window_start(probe["usage_windows"]):
                    # Not a fresh window: stopped before the agent starts, so it spends nothing.
                    return {
                        "exit_reason": "quota_stop",
                        "window_probe": probe,
                        "watchdog": dog.summary(),
                    }
            name, argv, env_file = self._agent_argv(
                spec, seccomp, "agent", ["python3", "-I", "/bench/agent_entry.py", self.arm.runner]
            )
            dog.watch_stream(self.raw / "agent" / "stdout", finish_rule=finish_rule(self.arm))
            try:
                res, out, _ = self._run("agent", name, argv, limits.wall_s, tick=dog.tick)
            finally:
                env_file.unlink(missing_ok=True)
                if dog.usage_windows is not None:
                    dog.usage_windows.close()
            dog.poll()
        finally:
            monitor.stop()
        reason = agent_exit_reason(res)
        with out.open("rb") as stream:
            summary = summarize(self.arm, stream)
        if res.killed or reason in (*watchdog.KILL_REASONS, *watchdog.QUOTA_STOPS):
            # The bench stopped the CLI, so its stream may lack its last totals.
            summary["tokens_complete"] = False
        if not summary["audit"]["ok"]:
            reason = "audit_failed"
        out = {
            "exit_reason": reason,
            "agent_exit_code": res.exit_code,
            "agent_seconds": round(res.seconds, 1),
            "agent": summary,
            "watchdog": dog.summary(),
        }
        if limits.window_budget is not None:
            out["window_probe"] = probe
        return out

    def _window_probe(self, spec: RunnerSpec) -> dict:
        """The window mode's start reading (DESIGN §5.2), made just before the agent starts and
        out of its reach: the bench base image on the trial's egress network, with no trial
        volume, no tools and an empty config. One tool-less request on the cheapest model. A
        probe without a five-hour reading is a setup error: no agent has run."""
        role = "window-probe"
        name = f"bench-{self.id}-{role}"
        keep = ("CLAUDE_CODE_OAUTH_TOKEN", "BENCH_RUNNER")
        env = {k: v for k, v in spec.env.items() if k in keep}
        env["BENCH_ROLE"] = role
        env_file = self.raw / f"env-{role}"
        profile.write_env_file(env_file, env)
        cmd = ["python3", "-I", "/bench/window_probe.py", "claude"]
        if self.arm.runner == "fake":  # the self-tests script the probe's output too
            events = json.loads(spec.fake_script or b"{}").get("window_probe", [])
            cmd = [*cmd[:-1], "fake", json.dumps(events)]
        argv = profile.window_probe_argv(
            name=name,
            network=self.net,
            mounts=[self._m("bind", CONTAINER_DIR, "/bench")],
            env_file=env_file,
            labels=self.label,
            allowed_roots=self.roots,
            command=cmd,
        )
        try:
            res, out, _ = self._run(role, name, argv, 120)
        finally:
            env_file.unlink(missing_ok=True)
        with out.open("rb") as stream:
            info = window_probe_record(stream, res)
        if not info["ok"]:
            raise SetupError(
                f"the window mode's start reading failed ({'; '.join(info['problems'])}): "
                f"{_tail(self.raw / role / 'stderr')}"
            )
        return info

    def _codex_login(self, spec: RunnerSpec) -> dict:
        """Did the trial keep its copy of the bench login as given? The copy never comes back
        (DESIGN §5.1): Codex can't refresh it inside a trial, so a change means something else
        rewrote or deleted it, for example Codex logging out when it sees an API key."""
        state = self.login_state
        if state is None:
            out = {"present": None, "changed": None}
        else:
            given = codex_auth.digest(spec.codex_files["auth.json"])
            out = {"present": state["present"], "changed": state["sha256"] != given}
        if out["changed"] is not False:
            what = "deleted" if out["present"] is False else "changed"
            print(
                f"warning: the trial's Codex login was {what} (the bench login is untouched)",
                file=sys.stderr,
            )
        return out

    def _stop_proxy(self) -> dict:
        path = self.raw / "egress.jsonl"
        sandbox.save_logs(self.proxy, path)
        sandbox.rm_container(self.proxy)
        sandbox.network_rm(self.net)
        with path.open("rb") as log:
            return _egress_summary(log)

    def _collect(self) -> Path:
        dest = self.raw / "collected"
        mounts = [
            self._m("volume", self.vol, "/work"),
            self._m("bind", self.task.repo_dir, "/task/repo"),
            self._m("bind", CONTAINER_DIR, "/bench"),
        ]
        name, argv = self._offline("collect", mounts, ["python3", "-I", "/bench/collect.py"])
        (self.raw / "collect").mkdir(mode=0o700)
        # Who caused a failure (DESIGN §6): the collector reads only the trial volume, which the
        # agent wrote, so a collector that fails, overruns or breaks a limit is the agent's doing.
        # Only Docker failing to start it, or output that breaks no limit yet doesn't add up, is
        # the harness's. In doubt it is the agent's, so no agent can pass its failure off.
        try:
            res = sandbox.run_to_tar(
                argv, name, dest, timeout_s=600, stderr_path=self.raw / "collect" / "stderr"
            )
        except UnsafePathError as e:  # the archive's names, depth and count are the agent's
            raise CollectRefused(f"collector output refused: {e}") from e
        finally:
            self.login_state = _take_login_state(dest)
        if res.exit_code != 0 or res.timed_out or res.truncated:
            detail = _tail(self.raw / "collect" / "stderr")
            if res.exit_code in DOCKER_ERRORS and not (res.timed_out or res.truncated):
                raise BenchError(f"Docker couldn't run the collector ({res}): {detail}")
            raise CollectRefused(f"collect failed ({res}): {detail}")
        meta_path, patch, files = dest / "meta.json", dest / "patch.diff", dest / "files.txt"
        if not (meta_path.is_file() and patch.is_file() and files.is_file()):
            raise BenchError("incomplete collection")
        meta = _json_or_none(meta_path)
        if not meta:
            raise BenchError("incomplete collection")
        if meta.get("repo_missing"):
            raise CollectRefused("the agent left no repository at /work/repo")
        if meta.get("patch_truncated"):
            raise CollectRefused("the patch exceeds the collection limit")
        if patch.stat().st_size != meta.get("patch_bytes"):
            raise BenchError("the patch's size doesn't match the collector's count")
        if files.stat().st_size > 8 << 20:
            raise CollectRefused("the list of changed files exceeds the collection limit")
        # A genuine no-op has a zero-length diff AND a complete, empty status list.
        with files.open(errors="replace", newline="") as f:
            self.files = f.read()
        if self.files.count("\0") > 3 * sandbox.MAX_FILES:
            raise CollectRefused("too many git status fields")
        changes = grade.parse_name_status(self.files)
        if bool(changes) != bool(meta["patch_bytes"]):
            raise CollectRefused("inconsistent patch and name-status output")
        # Renames and copies each have two paths but only one status field.
        meta["files_changed"] = self.files.count("\0") - len(changes)
        self.record["collect"] = meta
        return dest

    def _grade(self, collected: Path) -> dict:
        changed = self._changed_since_loading()
        if changed:
            raise BenchError(changed)
        cfg = {
            "command": list(self.task.grade.command),
            "timeout_s": self.task.grade.timeout_s,
            "protected_paths": list(self.task.protected_paths),
        }
        (self.raw / "grade.json").write_text(json.dumps(cfg))
        sandbox.volume_create(self.gvol, self.label)
        mounts = [
            self._m("volume", self.gvol, "/work"),
            self._m("bind", self.task.repo_dir, "/task/repo"),
            # Read-only and never copied: the tests run the agent's code, which must not reach the
            # files a later test runs from (DESIGN §6).
            self._m("bind", self.task.hidden_dir, "/work/hidden"),
            self._m("bind", collected / "patch.diff", "/task/patch.diff"),
            self._m("bind", self.raw / "grade.json", "/task/grade.json"),
            self._m("bind", CONTAINER_DIR, "/bench"),
        ]
        name, argv = self._offline(
            "grade", mounts, ["python3", "-I", "/bench/grade_entry.py"], image=self.grade_ref
        )
        res, out, err = self._run("grade", name, argv, self.task.grade.timeout_s + 300)
        result = _json_or_none(out, limit=16 << 20)
        if res.exit_code != 0 or res.timed_out or res.truncated or result is None:
            raise BenchError(f"grading container failed ({res}): {_tail(err)}")
        with (collected / "patch.diff").open(errors="replace") as patch:
            flags = grade.tamper_flags(self.task, self.files, patch)
        scored = grade.grade_result(self.task, result)
        scored["grader_seconds"] = result.get("seconds")
        return {
            "grade": scored,
            "tamper_flags": flags,
            "protected_additions": grade.protected_additions(self.task, self.files),
        }

    def _lint(self, collected: Path) -> dict:
        """New ruff and mypy findings (DESIGN §6 step 4b). A secondary signal: any failure here is
        recorded and never changes the outcome."""
        with (collected / "patch.diff").open(errors="replace") as patch:
            suppressions = grade.added_suppressions(patch)
        try:
            base_ref, _ = images.resolve("base")
            (self.raw / "lint.json").write_text(
                json.dumps(
                    {
                        "protected_paths": list(self.task.protected_paths),
                        "python_path": list(self.task.python_path),
                    }
                )
            )
            sandbox.volume_create(self.lvol, self.label)
            mounts = [
                self._m("volume", self.lvol, "/work"),
                self._m("bind", self.task.repo_dir, "/task/repo"),
                self._m("bind", collected / "patch.diff", "/task/patch.diff"),
                self._m("bind", self.raw / "lint.json", "/task/lint.json"),
                self._m("bind", CONTAINER_DIR, "/bench"),
            ]
            cmd = ["python3", "-I", "/bench/lint_entry.py"]
            name, argv = self._offline("lint", mounts, cmd, image=base_ref)
            res, out, err = self._run("lint", name, argv, LINT_TIMEOUT_S)
            result = _json_or_none(out, limit=4 << 20)
            if res.exit_code != 0 or res.timed_out or res.truncated or result is None:
                raise BenchError(f"lint container failed ({res}): {_tail(err)}")
        except Exception as e:
            return {"status": "error", "error": str(e)[-2000:], "suppressions_added": suppressions}
        out_rec = {"status": "ok", "suppressions_added": suppressions}
        # A patch that doesn't apply leaves the base tree: "0 new findings" would mislead.
        apply = result.get("apply")
        out_rec["apply"] = apply if apply in ("ok", "empty", "failed") else None
        if apply == "failed":
            out_rec["status"] = "apply_failed"
        for tool in ("ruff", "mypy"):
            r = result.get(tool)
            out_rec[tool] = r if isinstance(r, dict) else {"status": "error", "error": "missing"}
        out_rec["seconds"] = result.get("seconds")
        return out_rec

    def _publish(self, spec: RunnerSpec | None) -> None:
        """Redact raw outputs into results/, check nothing secret is left, append the record."""
        red = Redactor((spec.secrets if spec else []) + self.opts.extra_secrets)
        if red.scan(os.fsencode(self.results.name)):
            self.results = self.results.with_name(f"trial-{self.id}")
        self.results.mkdir(parents=True, exist_ok=True)
        n = 0
        parts = ("agent", "preflight", "window-probe", "monitor", "collected", "grade", "prepare")
        for part in (*parts, "collect"):
            src = self.raw / part
            if src.exists():
                n += red.copy_tree(src, self.results / part)
        for path in (self.raw / "egress.jsonl", self.raw / "seed" / "prompt.md"):
            if path.is_file():
                n += red.copy_file(path, self.results / path.name)
        rec = self.record
        # Field by field, not on the serialized bytes: a secret that looks like JSON syntax
        # must not be able to break the record.
        rec_final, c = _redact_fields(red, rec)
        n += c
        findings = red.scan_tree(self.results)
        findings += red.scan(json.dumps(rec_final, sort_keys=True).encode())
        rec_final["redaction"] = {"replacements": n, "residual_findings": len(findings)}
        rec_final["results_dir"] = str(self.results.relative_to(REPO_ROOT))
        (self.results / "record.json").write_text(json.dumps(rec_final, indent=1, sort_keys=True))
        with (self.results.parent / "trials.jsonl").open("a") as f:
            f.write(json.dumps(rec_final, sort_keys=True) + "\n")
        self.record.clear()
        self.record.update(rec_final)
        if not self.opts.keep_raw and "cleanup_error" not in rec:
            shutil.rmtree(self.raw, ignore_errors=True)


def _redact_fields(red: Redactor, value: object) -> tuple[object, int]:
    """Redact every string, keys included, in a JSON-shaped value. Returns (copy, replacements)."""
    if isinstance(value, str):
        data, n = red.redact(value.encode("utf-8", "surrogatepass"))
        return data.decode("utf-8", "surrogatepass"), n
    if isinstance(value, dict):
        out, total = {}, 0
        for k, v in value.items():
            k2, a = _redact_fields(red, str(k))
            v2, b = _redact_fields(red, v)
            out[k2] = v2
            total += a + b
        return out, total
    if isinstance(value, (list, tuple)):
        items = [_redact_fields(red, v) for v in value]
        return [v for v, _ in items], sum(c for _, c in items)
    return value, 0


def host_ips() -> list[str]:
    """This machine's own addresses, for the self-tests' "reach the host" attempts."""
    ips = set()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # no packet is sent for UDP connect
            ips.add(s.getsockname()[0])
    except OSError:
        pass
    return sorted(ips)
