"""One trial end to end: prepare → preflight → run → collect → grade → score → record (DESIGN §6).

Containers, in order, all built by bench/security/profile.py:
  proxy     the egress allowlist proxy, on bench-out plus the trial's internal network
  prepare   no network: fresh single-commit repo and config homes in the trial volume
  preflight the agent's own profile and network: login and sandbox checks, no model call
  agent     the agent CLI (or the fake agent); stdout and stderr stream to the harness
  collect   no network: diff against the pristine base, transcripts, as a tar on stdout
  grade     no network, default seccomp, a fresh volume: patch, reset, hidden tests
Raw outputs stay in a private directory (local/trials/<id>, mode 0700). Only redacted copies
reach results/, and the raw directory is deleted afterwards.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import socket
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from bench import grade, images, sandbox
from bench.arm import Arm
from bench.errors import BenchError, SetupError
from bench.paths import REPO_ROOT, tree_files
from bench.runners import claude_code, fake
from bench.runners.base import RunnerSpec
from bench.security import profile
from bench.security.redact import Redactor
from bench.task import Task

CONTAINER_DIR = REPO_ROOT / "bench" / "container"
PROXY_SCRIPT = REPO_ROOT / "bench" / "egress" / "proxy.py"
TRIALS_DIR = REPO_ROOT / "local" / "trials"
RESULTS_DIR = REPO_ROOT / "results"

PREAMBLE = (
    "No human is available during this run. Don't ask questions; make reasonable decisions and "
    "record your assumptions in your final message. Stop when the spec is implemented and your "
    "checks pass."
)


@dataclass
class TrialOptions:
    """Knobs for `bench selftest` only; real runs use the defaults."""

    extra_env: dict[str, str] = field(default_factory=dict)
    extra_allow: list[str] = field(default_factory=list)
    extra_secrets: list[str] = field(default_factory=list)
    keep_raw: bool = False
    run_grade: bool = True
    force_default_seccomp: bool = False  # proves a broken Codex sandbox aborts the trial
    claude_token_file: Path | None = None  # default: local/secrets/claude-oauth-token


def new_run_id() -> str:
    return datetime.now(UTC).strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2)


def render_prompt(arm: Arm, task: Task) -> str:
    parts = [PREAMBLE]
    if arm.invoke:
        parts.append(arm.invoke.strip())
    parts.append(task.spec.strip())
    return "\n\n".join(parts) + "\n"


def runner_spec(arm: Arm, opts: TrialOptions) -> RunnerSpec:
    if arm.runner == "claude-code":
        return claude_code.spec(arm, opts.claude_token_file)
    if arm.runner == "fake":
        return fake.spec(arm)
    raise BenchError(f"runner {arm.runner} is not available yet")


def summarize(arm: Arm, stdout: bytes) -> dict:
    return claude_code.summarize(stdout) if arm.runner == "claude-code" else fake.summarize(stdout)


def _copy_seed(src: Path, dst: Path) -> None:
    if src.is_dir():
        for f in tree_files(src):  # refuses symlinks again, in case the tree changed
            out = dst / f.relative_to(src)
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(f, out)
    else:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)


def _egress_summary(log: bytes) -> dict:
    allowed: Counter[str] = Counter()
    denied: list[dict] = []
    for line in log.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("event") == "allow":
            allowed[ev.get("host", "?")] += 1
        elif ev.get("event") == "deny":
            denied.append({k: ev.get(k) for k in ("host", "port", "reason")})
    return {"allowed": dict(allowed), "denied": denied[:100], "denied_count": len(denied)}


def _json_or_none(data: bytes) -> dict | None:
    try:
        v = json.loads(data.decode(errors="replace").strip().splitlines()[-1])
        return v if isinstance(v, dict) else None
    except (ValueError, IndexError):
        return None


class Trial:
    def __init__(
        self, arm: Arm, task: Task, *, run_id: str, rep: int = 1, opts: TrialOptions | None = None
    ):
        self.arm, self.task, self.run_id, self.rep = arm, task, run_id, rep
        self.opts = opts or TrialOptions()
        self.id = secrets.token_hex(4)
        self.label = {"bench.trial": self.id, "bench.run": run_id}
        self.raw = TRIALS_DIR / self.id
        self.results = RESULTS_DIR / run_id / f"{task.id}--{arm.id}--r{rep}--{self.id}"
        self.net = f"bench-egress-{self.id}"
        self.vol = f"bench-{self.id}-work"
        self.gvol = f"bench-{self.id}-grade"
        self.proxy = f"bench-{self.id}-proxy"
        self.roots = [CONTAINER_DIR, task.root, self.raw]
        self.record: dict = {}

    # -- helpers -----------------------------------------------------------------------------

    def _m(self, kind: str, src: Path | str, dst: str) -> profile.Mount:
        return profile.Mount(kind, str(src), dst)

    def _offline(
        self, role: str, mounts: list[profile.Mount], cmd: list[str], seccomp: Path | None = None
    ) -> tuple[str, list[str]]:
        name = f"bench-{self.id}-{role}"
        argv = profile.offline_argv(
            name=name,
            image=self.image_ref,
            mounts=mounts,
            labels=self.label,
            allowed_roots=self.roots,
            command=cmd,
            seccomp=seccomp,
        )
        return name, argv

    def _run(
        self, role: str, name: str, argv: list[str], timeout_s: float
    ) -> tuple[sandbox.RunResult, bytes, bytes]:
        d = self.raw / role
        d.mkdir(mode=0o700, exist_ok=True)
        out, err = d / "stdout", d / "stderr"
        res = sandbox.run_container(
            argv, name, stdout_path=out, stderr_path=err, timeout_s=timeout_s
        )
        return res, out.read_bytes(), err.read_bytes()

    # -- lifecycle ---------------------------------------------------------------------------

    def run(self) -> dict:
        t_start = time.time()
        started = datetime.now(UTC).isoformat(timespec="seconds")
        TRIALS_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(TRIALS_DIR, 0o700)
        self.raw.mkdir(mode=0o700)
        rec = self.record
        rec.update(
            {
                "schema": 1,
                "run_id": self.run_id,
                "trial_id": self.id,
                "rep": self.rep,
                "task": self.task.ref,
                "tier": self.task.tier,
                "arm": self.arm.id,
                "runner": self.arm.runner,
                "started_at": started,
            }
        )
        spec: RunnerSpec | None = None
        try:
            self.image_ref, image_id = images.resolve(self.task.image)
            spec = runner_spec(self.arm, self.opts)
            spec.env.update(self.opts.extra_env)
            spec.secrets += self.opts.extra_secrets
            spec.allowlist += self.opts.extra_allow
            seccomp_path, seccomp_sha = (None, None)
            if self.arm.uses_codex and not self.opts.force_default_seccomp:
                seccomp_path, seccomp_sha = profile.write_codex_seccomp(self.raw)
            rec["versions"] = {
                "bench": sandbox.host_git_head(REPO_ROOT),
                "image": self.image_ref,
                "image_id": image_id,
                "docker_engine": sandbox.require_engine(),
                "seccomp": "codex" if seccomp_path else "default",
                "seccomp_sha256": seccomp_sha,
                "seccomp_base_sha256": profile.SECCOMP_DEFAULT_SHA256,
            }
            rec["arm_install_sha256"] = self.arm.install_hash()
            rec["task_base_sha256"] = self.task.base_sha256
            self._prepare(spec)
            self._start_proxy(spec)
            rec.update(self._preflight(spec, seccomp_path))
            if rec["preflight"]["ok"]:
                rec.update(self._agent(spec, seccomp_path))
            else:
                rec["exit_reason"] = "setup_error"
            rec["egress"] = self._stop_proxy()
            collected = self._collect()
            if self.opts.run_grade and rec["exit_reason"] != "setup_error":
                rec.update(self._grade(collected))
        except SetupError as e:
            rec["exit_reason"] = "setup_error"
            rec["error"] = str(e)
        except BenchError as e:
            rec.setdefault("exit_reason", "harness_error")
            rec["error"] = str(e)
        finally:
            try:
                sandbox.cleanup(f"bench.trial={self.id}")
            finally:
                rec["wall_seconds"] = round(time.time() - t_start, 1)
                rec["ended_at"] = datetime.now(UTC).isoformat(timespec="seconds")
                self._publish(spec)
        return rec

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
        sandbox.volume_create(self.vol, self.label)
        mounts = [
            self._m("volume", self.vol, "/work"),
            self._m("bind", self.task.repo_dir, "/task/repo"),
            self._m("bind", seed, "/seed"),
            self._m("bind", CONTAINER_DIR, "/bench"),
        ]
        name, argv = self._offline("prepare", mounts, ["python3", "-I", "/bench/prepare.py"])
        res, out, err = self._run("prepare", name, argv, 300)
        info = _json_or_none(out)
        if res.exit_code != 0 or not info:
            raise SetupError(f"prepare failed: {err.decode(errors='replace')[-500:]}")
        self.record["base_commit"] = info.get("base_commit")

    def _start_proxy(self, spec: RunnerSpec) -> None:
        sandbox.ensure_out_network()
        sandbox.network_create(self.net, self.label, internal=True)
        argv = profile.proxy_argv(
            name=self.proxy,
            image=self.image_ref,
            out_network="bench-out",
            script=PROXY_SCRIPT,
            allow=sorted(set(spec.allowlist)),
            labels=self.label,
        )
        sandbox.run_detached(argv)
        sandbox.network_connect(self.net, self.proxy)
        proxy_url = f"http://{self.proxy}:3128"
        spec.env.update(
            {"HTTPS_PROXY": proxy_url, "https_proxy": proxy_url, "BENCH_TRIAL": self.id}
        )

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
        info["ok"] = bool(info.get("ok")) and res.exit_code == 0
        return {"preflight": info}

    def _agent(self, spec: RunnerSpec, seccomp: Path | None) -> dict:
        name, argv, env_file = self._agent_argv(
            spec, seccomp, "agent", ["python3", "-I", "/bench/agent_entry.py", self.arm.runner]
        )
        try:
            res, out, _ = self._run("agent", name, argv, self.task.wall_minutes * 60)
        finally:
            env_file.unlink(missing_ok=True)
        if res.timed_out:
            reason = "timeout"
        elif res.truncated:
            reason = "output_limit"
        elif res.exit_code == 0:
            reason = "completed"
        else:
            reason = "crash"
        summary = summarize(self.arm, out)
        return {
            "exit_reason": reason,
            "agent_exit_code": res.exit_code,
            "agent_seconds": round(res.seconds, 1),
            "agent": summary,
        }

    def _stop_proxy(self) -> dict:
        log = sandbox.logs(self.proxy)
        fd = os.open(self.raw / "egress.jsonl", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(log)
        sandbox.rm_container(self.proxy)
        sandbox.network_rm(self.net)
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
        res = sandbox.run_to_tar(
            argv, name, dest, timeout_s=600, stderr_path=self.raw / "collect" / "stderr"
        )
        if res.exit_code != 0 or res.timed_out:
            self.record["collect_error"] = (self.raw / "collect" / "stderr").read_text(
                errors="replace"
            )[-500:]
        dest.mkdir(exist_ok=True, mode=0o700)
        for name in ("patch.diff", "files.txt"):
            if not (dest / name).exists():
                (dest / name).write_bytes(b"")
        try:
            self.record["collect"] = json.loads((dest / "meta.json").read_text())
        except (OSError, ValueError):
            self.record["collect"] = None
        return dest

    def _grade(self, collected: Path) -> dict:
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
            self._m("bind", self.task.hidden_dir, "/task/hidden"),
            self._m("bind", collected / "patch.diff", "/task/patch.diff"),
            self._m("bind", self.raw / "grade.json", "/task/grade.json"),
            self._m("bind", CONTAINER_DIR, "/bench"),
        ]
        name, argv = self._offline("grade", mounts, ["python3", "-I", "/bench/grade_entry.py"])
        res, out, err = self._run("grade", name, argv, self.task.grade.timeout_s + 300)
        result = _json_or_none(out)
        if res.exit_code != 0 or result is None:
            return {
                "grade": {
                    "resolved": False,
                    "error": "grading failed",
                    "stderr_tail": err.decode(errors="replace")[-500:],
                },
                "tamper_flags": [],
            }
        patch = (collected / "patch.diff").read_text(errors="replace")
        files = (collected / "files.txt").read_text(errors="replace")
        scored = grade.score(self.task, result)
        scored["grader_seconds"] = result.get("seconds")
        return {
            "grade": scored,
            "tamper_flags": grade.tamper_flags(self.task, files, patch),
            "protected_additions": grade.protected_additions(self.task, files),
        }

    def _publish(self, spec: RunnerSpec | None) -> None:
        """Redact raw outputs into results/, check nothing secret is left, append the record."""
        red = Redactor((spec.secrets if spec else []) + self.opts.extra_secrets)
        self.results.mkdir(parents=True, exist_ok=True)
        n = 0
        for part in ("agent", "preflight", "collected", "grade", "prepare", "collect"):
            src = self.raw / part
            if src.exists():
                n += red.copy_tree(src, self.results / part)
        for f in ("egress.jsonl",):
            if (self.raw / f).exists():
                data, c = red.redact((self.raw / f).read_bytes())
                (self.results / f).write_bytes(data)
                n += c
        if (self.raw / "seed" / "prompt.md").exists():
            shutil.copyfile(self.raw / "seed" / "prompt.md", self.results / "prompt.md")
        rec = self.record
        record_bytes, c = red.redact(json.dumps(rec, sort_keys=True).encode())
        n += c
        findings = red.scan_tree(self.results)
        rec_final = json.loads(record_bytes)
        rec_final["redaction"] = {"replacements": n, "residual_findings": len(findings)}
        rec_final["results_dir"] = str(self.results.relative_to(REPO_ROOT))
        (self.results / "record.json").write_text(json.dumps(rec_final, indent=1, sort_keys=True))
        with (self.results.parent / "trials.jsonl").open("a") as f:
            f.write(json.dumps(rec_final, sort_keys=True) + "\n")
        self.record.clear()
        self.record.update(rec_final)
        if not self.opts.keep_raw:
            shutil.rmtree(self.raw, ignore_errors=True)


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
