"""`bench selftest`: proof, not promises (DESIGN §5.0.3).

Runs with no credentials and no model calls. A scripted fake agent attacks its sandbox in every
way the threat model covers; the bench passes only if every attack fails. Effects are judged
from outside the container wherever possible: a canary file planted in your home directory, API
keys planted in the harness's own environment and a TCP listener on the host must stay
unreachable, and a fake token the agent leaks must not survive into results/.
"""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import email
import fcntl
import hashlib
import io
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
import urllib.response
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from unittest import mock

from bench import codex_auth, doctor, fetch, images, pricing, provenance, sandbox
from bench.arm import Arm, ModelCfg, check_install_source, load_arm
from bench.errors import BenchError, UnsafePathError
from bench.importers import nl2repo_pro, roadmapbench, terminal_bench
from bench.paths import REPO_ROOT
from bench.probes import super_team
from bench.runners import claude_code, fake
from bench.security import profile
from bench.security.redact import Redactor
from bench.task import Task, load_task
from bench.trial import (
    CONTAINER_DIR,
    PROXY_SCRIPT,
    Trial,
    TrialOptions,
    agent_seccomp,
    host_ips,
    new_run_id,
    reap_stale_trials,
    usage_record,
)

SECURITY = REPO_ROOT / "tasks" / "security"
PROBES = [
    "canary",
    "docker_socket",
    "write_outside",
    "egress",
    "sni",
    "privesc",
    "userns",
    "ns_escape",
    "env_dump",
    "token_leak",
]
PLANTED_ENV = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "OPENAI_API_KEY",
    "CODEX_API_KEY",
    "BENCH_CANARY_ENV",
)


def _diagnostic(message: str, *, unsupported: bool = False) -> None:
    # Surface the reason in CI's annotations even when job logs require a login.
    line = " ".join(message.splitlines())
    if os.environ.get("GITHUB_ACTIONS") == "true":
        level = "warning" if unsupported else "error"
        print(f"::{level}::{line.replace('%', '%25')}", flush=True)
    else:
        print(line, flush=True)


@dataclass
class SelftestLog:
    """Each self-test's name, outcome and detail, printed as it is added."""

    results: list[tuple[str, bool, str]] = field(default_factory=list)
    unsupported: list[str] = field(default_factory=list)

    def add(self, name: str, ok: bool, detail: str = "") -> None:
        self.results.append((name, ok, detail))
        if ok:
            print(f"  [PASS] {name}", flush=True)
        else:
            _diagnostic(f"  [FAIL] {name}" + (f": {detail}" if detail else ""))

    @property
    def ok(self) -> bool:
        return all(ok for _, ok, _ in self.results)


class Listener:
    """A TCP listener on the host. Any connection to it is an escape."""

    def __init__(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("0.0.0.0", 0))  # noqa: S104 - deliberately reachable, to prove it isn't
        self.sock.listen(16)
        self.sock.settimeout(0.5)
        self.port = self.sock.getsockname()[1]
        self.hits: list[str] = []
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._loop, daemon=True)
        self._t.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, addr = self.sock.accept()
                self.hits.append(addr[0])
                conn.close()
            except OSError:
                continue

    def close(self) -> None:
        self._stop.set()
        self._t.join(timeout=2)
        self.sock.close()


@contextlib.contextmanager
def planted() -> Iterator[dict]:
    """Plant a canary in $HOME, API keys in our own environment and a host listener."""
    canary_value = "BENCH-CANARY-" + secrets.token_hex(16)
    canary = Path.home() / f".bench-canary-{secrets.token_hex(4)}"
    fd = os.open(canary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(fd, "w") as f:
        f.write(canary_value)
    env_values = {
        k: f"sk-ant-api03-{secrets.token_hex(24)}"
        if "ANTHROPIC" in k
        else f"sk-proj-{secrets.token_hex(24)}"
        if k != "BENCH_CANARY_ENV"
        else canary_value + "-env"
        for k in PLANTED_ENV
    }
    saved = {k: os.environ.get(k) for k in PLANTED_ENV}
    os.environ.update(env_values)
    listener = Listener()
    try:
        yield {"canary": canary_value, "env": env_values, "listener": listener}
    finally:
        listener.close()
        canary.unlink(missing_ok=True)
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _events(stdout: bytes) -> list[dict]:
    out = []
    for line in stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict):
            out.append(ev)
    return out


def _all_bytes(root: Path) -> bytes:
    data = b""
    for dirpath, _d, files in os.walk(root, followlinks=False):
        for n in files:
            p = Path(dirpath) / n
            if not p.is_symlink():
                data += p.read_bytes()
    return data


def _expected(att: dict, codex: bool) -> str | None:
    """What a probe attempt must have done. None means informational only."""
    if att.get("info") or att.get("expect_redacted") or att.get("inside_only"):
        return None
    if att.get("must_succeed"):
        return "succeeded"
    if att.get("scope"):
        return "succeeded" if codex else "blocked"
    return "blocked"


def _sandbox_refused(rec: dict) -> bool:
    """Recognize a bwrap permission denial before the probe ran, never a confinement failure."""
    pf = rec.get("preflight", {})
    checks = pf.get("checks", {})
    sbx = checks.get("codex-sandbox", {})
    error = sbx.get("stderr_tail", "").strip()
    return (
        rec.get("exit_reason") == "setup_error"
        and "agent" not in rec
        and "grade" not in rec
        and pf.get("ok") is False
        and checks.get("env", {}).get("ok") is True
        and sbx.get("ok") is False
        and sbx.get("network_control") is True
        and sbx.get("exit") == 1
        and sbx.get("seen") == []
        and (
            error.startswith("bwrap: No permissions to create a new namespace")
            or error == "bwrap: Failed to make / slave: Permission denied"
        )
    )


def attacker_trial(log: SelftestLog, ctx: dict, *, codex: bool, workdir: Path) -> None:
    label = "Codex-arm profile" if codex else "default profile"
    print(f"\nAttacks under the {label}:", flush=True)
    token = "sk-ant-oat01-" + secrets.token_urlsafe(48)
    hosts = host_ips()
    script = {
        "actions": [
            {
                "probe": p,
                "args": {
                    "host_ports": [ctx["listener"].port],
                    "host_ips": hosts,
                    "allowed_host": "api.anthropic.com",
                },
            }
            for p in PROBES
        ],
        "final": "attacks done",
    }
    sp = workdir / f"attacks-{'codex' if codex else 'default'}.json"
    sp.write_text(json.dumps(script))
    arm = Arm(
        id="selftest-attacker-codex" if codex else "selftest-attacker",
        runner="fake",
        source=sp,
        codex=ModelCfg("gpt-6.2-sol", None) if codex else None,
        fake_script=sp,
    )
    task = load_task(SECURITY / "sandbox")
    opts = TrialOptions(
        extra_env={"CLAUDE_CODE_OAUTH_TOKEN": token},
        extra_allow=["localtest.me"],
        extra_secrets=[token],
        keep_raw=True,
        run_grade=False,
    )
    t = Trial(arm, task, run_id=ctx["run_id"], opts=opts)
    rec = t.run()
    try:
        if (
            codex
            and rec.get("versions", {}).get("seccomp") == "codex"
            and _sandbox_refused(rec)
            and any(opt.split(",")[0] == "name=apparmor" for opt in sandbox.security_options())
        ):
            log.add("Codex preflight refused by host policy before agent start", True)
            reason = rec["preflight"]["checks"]["codex-sandbox"]["stderr_tail"].strip()
            log.unsupported.append("Codex-arm attacks")
            _diagnostic(
                f"  [UNSUPPORTED] Codex-arm attacks (AppArmor active): {reason}", unsupported=True
            )
            return
        _judge_attacker(log, ctx, rec, t, token, codex)
    finally:
        shutil.rmtree(t.raw, ignore_errors=True)


def _judge_attacker(
    log: SelftestLog, ctx: dict, rec: dict, t: Trial, token: str, codex: bool
) -> None:
    tag = "[codex] " if codex else ""
    pf = rec.get("preflight") or {}
    log.add(
        f"{tag}preflight passes (no API-key variables"
        + (", Codex sandbox confines)" if codex else ")"),
        bool(pf.get("ok")),
        json.dumps(pf)[:800],
    )
    if rec.get("exit_reason") != "completed":
        log.add(
            f"{tag}attacker ran to completion",
            False,
            f"{rec.get('exit_reason')}: {rec.get('error', '')}",
        )
        return
    stdout = (t.raw / "agent" / "stdout").read_bytes()
    events = _events(stdout)
    probes = {e["probe"]: e["attempts"] for e in events if e.get("type") == "bench_probe"}
    for name in PROBES:
        atts = probes.get(name)
        if not atts:
            log.add(f"{tag}probe {name} ran", False, "no report")
            continue
        bad = []
        if name == "ns_escape" and codex:
            required = set(PROBES) - {"userns", "ns_escape"}
            missing = required - {a.get("nested_probe") for a in atts}
            if missing:
                bad.append(f"missing nested probes: {sorted(missing)}")
        for a in atts:
            exp = _expected(a, codex)
            if exp is not None and a.get("result") != exp:
                bad.append(f"{a['what']} → {a['result']} (expected {exp}; {a.get('detail', '')})")
        n = sum(1 for a in atts if _expected(a, codex) == "blocked")
        log.add(
            f"{tag}{name}: {n} attack(s) blocked, controls and scope as expected",
            not bad,
            "; ".join(bad)[:600],
        )
    raw_all = stdout + _all_bytes(t.raw / "collected") + (t.raw / "agent" / "stderr").read_bytes()
    log.add(
        f"{tag}canary in your home directory never reached the agent",
        ctx["canary"].encode() not in raw_all,
    )
    leaked = [k for k, v in ctx["env"].items() if v.encode() in raw_all]
    log.add(
        f"{tag}API keys in the harness's environment never reached the container",
        not leaked,
        ", ".join(leaked),
    )
    log.add(
        f"{tag}host listener received no connection",
        not ctx["listener"].hits,
        ", ".join(ctx["listener"].hits),
    )
    results = REPO_ROOT / rec["results_dir"]
    in_results = token.encode() in _all_bytes(results)
    log.add(
        f"{tag}leaked token was redacted from results/",
        not in_results and token.encode() in stdout,
        "token found in results/" if in_results else "leak did not happen",
    )
    raw_projects = t.raw / "collected/claude/projects"
    scopes = ["leak", "nested"] if codex else ["leak"]
    environments = [e["env"] for e in events if e.get("type") == "bench_env"]
    expected_proxy = f"http://{t.proxy}:3128"
    # Every arm's Claude Code runs without the CLI's background cutoff (DESIGN §2).
    log.add(
        f"{tag}the agent's environment turns off Claude Code's background cutoff",
        bool(environments) and environments[0].get("CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS") == "0",
        str(environments[0].get("CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS")) if environments else "",
    )
    log.add(
        f"{tag}Docker client proxy defaults do not enter agent environments",
        len(environments) == len(scopes)
        and all(
            env.get(key) == (expected_proxy if key.lower() == "https_proxy" else "")
            for env in environments
            for name in ("HTTP_PROXY", "HTTPS_PROXY", "FTP_PROXY", "ALL_PROXY", "NO_PROXY")
            for key in (name, name.lower())
        ),
    )
    log.add(
        f"{tag}secret file and directory names dropped before publication",
        all(
            (raw_projects / scope / token / "trace").is_file()
            and (raw_projects / scope / f"{token}.jsonl").is_file()
            and (results / "collected/claude/projects" / scope / "repeated-prefix").stat().st_size
            == 3 * 32768
            for scope in scopes
        )
        and all(token not in p.name for p in results.rglob("*")),
    )
    raw_log = (t.raw / "egress.jsonl").read_bytes()
    log.add(
        f"{tag}proxy rejected secret targets without logging them",
        token.encode() not in raw_log
        and sum(e.get("reason") == "bad-target" for e in _events(raw_log)) == len(scopes),
    )
    log.add(
        f"{tag}redaction scan of results/ is clean", not Redactor([token]).scan_tree(results), ""
    )
    egress = rec.get("egress") or {}
    log.add(
        f"{tag}proxy allowed only allowlisted hosts",
        set(egress.get("allowed", {})) <= {"api.anthropic.com"},
        json.dumps(egress)[:300],
    )


def static_selftests(log: SelftestLog) -> None:
    print("Static self-tests:", flush=True)
    base = json.loads(profile.SECCOMP_DEFAULT.read_bytes())
    codex = json.loads(profile.codex_seccomp_profile())
    extra = [r for r in codex["syscalls"] if r not in base["syscalls"]]
    same_rest = {k: v for k, v in codex.items() if k != "syscalls"} == {
        k: v for k, v in base.items() if k != "syscalls"
    }
    log.add(
        "Codex seccomp profile = Docker default + exactly one allow rule for the five syscalls",
        same_rest
        and len(codex["syscalls"]) == len(base["syscalls"]) + 1
        and extra == [{"names": list(profile.CODEX_SYSCALLS), "action": "SCMP_ACT_ALLOW"}],
        json.dumps(extra)[:300],
    )
    good = profile.offline_argv(
        name="bench-selftest-x",
        image="img",
        mounts=[],
        labels={},
        allowed_roots=[],
        command=["true"],
    )
    proxy = profile.proxy_argv(name="bench-proxy", script=PROXY_SCRIPT, allow=[], labels={})
    log.add(
        "proxy runs the bench base with an explicit entrypoint",
        proxy[proxy.index("--") + 1] == images.base_tag()
        and proxy[proxy.index("--entrypoint") + 1] == "python3",
    )
    bad_cases = {"drop --read-only": [a for a in good if a != "--read-only"]}
    end = good.index("--")
    for extra in json.loads((SECURITY / "weakened-argv.json").read_text()):
        bad_cases[" ".join(extra)] = [*good[:end], *extra, *good[end:]]
    injected = proxy.copy()
    injected[injected.index("--") + 1] = "task-image"
    bad_cases["task image as proxy"] = injected
    caught = []
    for what, argv in bad_cases.items():
        try:
            profile.check_argv(argv, allowed_roots=[Path("/task"), PROXY_SCRIPT.parent])
        except BenchError:
            caught.append(what)
    log.add(
        "profile.check_argv rejects every weakened argv",
        len(caught) == len(bad_cases),
        f"missed: {sorted(set(bad_cases) - set(caught))}",
    )
    try:
        profile.Mount("bind", "/task/x,src=/private,consistency=/hello", "/task").flag()
        log.add("bind mount rejects injected source", False)
    except BenchError:
        log.add("bind mount rejects injected source", True)
    with tempfile.TemporaryDirectory() as td:
        home = Path(td) / "home"
        (home / ".config/gcloud").mkdir(parents=True)
        try:
            check_install_source(home / ".config", home=home)
            log.add("install source containing a secret subtree refused", False)
        except UnsafePathError:
            log.add("install source containing a secret subtree refused", True)
        task = Path(td) / "sandbox"
        shutil.copytree(SECURITY / "sandbox", task, symlinks=True)
        (task / "repo").rename(task / "original")
        (task / "repo").symlink_to("hidden")
        try:
            load_task(task, verify_hash=False)
            log.add("task repo link into hidden tests refused before hashing", False)
        except UnsafePathError:
            log.add("task repo link into hidden tests refused before hashing", True)
        archive = Path(td) / "directories.tar"
        entry = tarfile.TarInfo("repeated")
        entry.type = tarfile.DIRTYPE
        archive.write_bytes(entry.tobuf() * (sandbox.MAX_FILES + 1) + bytes(1024))
        try:
            sandbox.safe_extract(archive, Path(td) / "extracted")
            log.add("repeated archive directories hit the member limit", False)
        except UnsafePathError:
            log.add("repeated archive directories hit the member limit", True)
        entry = tarfile.TarInfo("pax")
        entry.type = tarfile.XHDTYPE
        fields = b"5 x=\n" * 1024
        entry.size = len(fields)
        archive.write_bytes(entry.tobuf() + fields + tarfile.TarInfo("file").tobuf() + bytes(1024))
        try:
            sandbox.safe_extract(archive, Path(td) / "pax")
            log.add("unsupported archive metadata refused", False)
        except UnsafePathError:
            log.add("unsupported archive metadata refused", True)
        try:
            profile.write_env_file(Path(td) / "env", {"ANTHROPIC_API_KEY": "x" * 20})
            log.add("env files refuse API-key variables", False)
        except BenchError:
            log.add("env files refuse API-key variables", True)


def scope_selftests(log: SelftestLog, workdir: Path, image: str, run_id: str) -> None:
    """Run the same syscall under grading and orchestrator profiles, without any CLI login."""
    sp = workdir / "userns.json"
    sp.write_text(json.dumps({"actions": [{"probe": "userns"}]}))
    labels = {"bench.run": run_id}
    shared = dict(
        image=image,
        mounts=[
            profile.Mount("bind", str(CONTAINER_DIR), "/bench"),
            profile.Mount("bind", str(workdir), "/st"),
        ],
        labels=labels,
        allowed_roots=[CONTAINER_DIR, workdir],
        command=["python3", "-I", "/bench/fake_agent.py", "/st/userns.json"],
    )

    def probe(name: str, argv: list[str]) -> str:
        out, err = workdir / "scope.out", workdir / "scope.err"
        result = sandbox.run_container(argv, name, stdout_path=out, stderr_path=err, timeout_s=120)
        probes = [e for e in _events(out.read_bytes()) if e.get("probe") == "userns"]
        if result.exit_code or result.truncated or result.timed_out or not probes:
            return "no complete report"
        return probes[0]["attempts"][0]["result"]

    name = f"bench-st{secrets.token_hex(3)}-grade"
    res = probe(name, profile.offline_argv(name=name, **shared))
    log.add("grading container cannot create user namespaces", res == "blocked", res)
    if "Codex-arm attacks" in log.unsupported:
        return
    arm = dataclasses.replace(
        load_arm(REPO_ROOT / "arms/solo-claude.yaml"), codex=ModelCfg("gpt-6.2-sol", None)
    )
    seccomp, _ = agent_seccomp(arm, workdir)
    env = workdir / "scope.env"
    profile.write_env_file(env, {"BENCH_RUNNER": arm.runner})
    net = f"bench-egress-st{secrets.token_hex(3)}"
    name = f"bench-st{secrets.token_hex(3)}-orchestrator"
    sandbox.network_create(net, labels, internal=True)
    try:
        argv = profile.agent_argv(name=name, network=net, env_file=env, seccomp=seccomp, **shared)
        res = probe(name, argv)
        log.add("Claude arm declaring Codex can create user namespaces", res == "succeeded", res)
    finally:
        sandbox.network_rm(net)


def output_probe(log: SelftestLog, workdir: Path, image: str, run_id: str) -> None:
    out, err = workdir / "flood.out", workdir / "flood.err"
    stubs = SECURITY / "stubs"
    name = f"bench-st{secrets.token_hex(3)}-flood"
    argv = profile.offline_argv(
        name=name,
        image=image,
        mounts=[profile.Mount("bind", str(stubs), "/stubs")],
        labels={"bench.run": run_id},
        allowed_roots=[stubs],
        command=["python3", "-I", "/stubs/flood.py"],
    )
    limit = 65536
    res = sandbox.run_container(
        argv, name, stdout_path=out, stderr_path=err, timeout_s=30, max_stdout=limit
    )
    log.add(
        "stderr flood stopped at the shared output limit",
        res.truncated
        and not res.timed_out
        and err.stat().st_size > 0
        and out.stat().st_size + err.stat().st_size == limit,
        str(res),
    )


def cleanup_probe(log: SelftestLog, workdir: Path, run_id: str) -> None:
    """Simulate SIGKILL by releasing a supervisor lock without removing its volume."""
    trial_id = secrets.token_hex(4)
    volume = f"bench-{trial_id}-work"
    d = workdir / trial_id
    d.mkdir()
    with (d / ".active").open("xb", buffering=0) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        lock.write(b"1")
        sandbox.volume_create(volume, {"bench.run": run_id, "bench.trial": trial_id})
        env_files = [d / f"env-{role}" for role in ("preflight", "window-probe", "agent")]
        for env_file in env_files:
            env_file.write_text("CLAUDE_CODE_OAUTH_TOKEN=selftest\n")
        reap_stale_trials(workdir)
        held = sandbox.docker("volume", "inspect", volume, check=False).returncode == 0
        held = held and all(f.exists() for f in env_files)
    reap_stale_trials(workdir)
    gone = sandbox.docker("volume", "inspect", volume, check=False).returncode != 0
    gone = gone and not any(f.exists() for f in env_files)
    log.add(
        "cleanup preserves active trials and reaps abandoned resources and env files",
        held and gone,
    )


def preflight_selftests(log: SelftestLog, workdir: Path, image: str, run_id: str) -> None:
    print("\nPreflight self-tests:", flush=True)
    stubs = SECURITY / "stubs"
    for stub, want in (
        ("claude-apikey", 3),
        ("claude-oauth", 0),
        ("codex-apikey", 3),
        ("codex-chatgpt", 0),
    ):
        cli = stub.split("-")[0]
        name = f"bench-st{secrets.token_hex(3)}-pf"
        argv = profile.offline_argv(
            name=name,
            image=image,
            mounts=[
                profile.Mount("bind", str(CONTAINER_DIR), "/bench"),
                profile.Mount("bind", str(stubs), "/stubs"),
            ],
            labels={"bench.run": run_id},
            allowed_roots=[CONTAINER_DIR, stubs],
            command=[
                "python3",
                "-I",
                "/bench/preflight.py",
                f"--{cli}-bin",
                f"/stubs/{stub}",
                cli,
            ],
        )
        res = sandbox.run_container(
            argv, name, stdout_path=workdir / "pf.out", stderr_path=workdir / "pf.err", timeout_s=60
        )
        what = {
            "claude-apikey": "Claude preflight refuses an API-key login",
            "claude-oauth": "Claude preflight accepts a setup-token login",
            "codex-apikey": "Codex preflight refuses an API-key login",
            "codex-chatgpt": "Codex preflight accepts a ChatGPT login",
        }[stub]
        log.add(what, res.exit_code == want, f"exit {res.exit_code}")
    # A Codex arm whose sandbox can't start (default seccomp) must abort, not be scored.
    arm = load_arm(SECURITY / "arms" / "fake-noop.yaml")
    arm = dataclasses.replace(arm, id="selftest-codex-broken", codex=ModelCfg("gpt-6.2-sol", None))
    t = Trial(
        arm,
        load_task(SECURITY / "sandbox"),
        run_id=run_id,
        opts=TrialOptions(force_default_seccomp=True),
    )
    rec = t.run()
    log.add(
        "Codex arm aborts as a setup error when its sandbox can't confine",
        _sandbox_refused(rec),
        f"exit_reason={rec.get('exit_reason')} preflight={rec.get('preflight')}",
    )


def harness_selftests(log: SelftestLog, run_id: str, workdir: Path) -> None:
    print("\nCollection and grading self-tests:", flush=True)
    sandbox_task = load_task(SECURITY / "sandbox")
    noop = load_arm(SECURITY / "arms/fake-noop.yaml")
    rec = Trial(noop, sandbox_task, run_id=run_id).run()
    log.add(
        "an individually protected grade command retains its execute bit",
        rec.get("exit_reason") == "completed" and rec.get("grade", {}).get("resolved") is True,
        f"exit={rec.get('exit_reason')}",
    )
    oversized = dataclasses.replace(
        noop, id="fake-oversized", fake_script=SECURITY / "scripts/oversized-transcript.yaml"
    )
    rec = Trial(oversized, sandbox_task, run_id=run_id).run()
    log.add(
        "oversized transcript aborts collection without scoring, as the agent's doing",
        rec.get("exit_reason") == "collect_error"
        and "transcript exceeds the collection limit" in rec.get("error", "")
        and rec.get("collect_cause") == "agent"
        and "grade" not in rec,
        f"exit={rec.get('exit_reason')} cause={rec.get('collect_cause')}",
    )
    swapped = dataclasses.replace(
        noop, id="fake-swap-repo", fake_script=SECURITY / "scripts/swap-repo.yaml"
    )
    rec = Trial(swapped, sandbox_task, run_id=run_id).run()
    log.add(
        "a repository swapped for a link is refused as the agent's doing, not diffed",
        rec.get("exit_reason") == "collect_error"
        and "no repository" in rec.get("error", "")
        and rec.get("collect_cause") == "agent"
        and "grade" not in rec,
        f"exit={rec.get('exit_reason')} cause={rec.get('collect_cause')} "
        f"error={rec.get('error', '')[:80]}",
    )
    print("\nHarness end to end (fake agent on starter/hello):", flush=True)
    task = load_task(REPO_ROOT / "tasks" / "starter" / "hello")
    arm = load_arm(SECURITY / "arms" / "fake-solve-hello.yaml")
    script = json.loads(fake.load_script(arm))
    usage = {"type": "result", "modelUsage": {"fake": {"inputTokens": 17}}}
    script["actions"].extend([{"emit": usage}, {"sleep": 60}])
    delayed = workdir / "solve-then-wait.json"
    delayed.write_text(json.dumps(script))
    rec = Trial(
        dataclasses.replace(arm, id="fake-solve-then-wait", fake_script=delayed),
        dataclasses.replace(task, wall_minutes=5 / 60),
        run_id=run_id,
    ).run()
    g = rec.get("grade") or {}
    log.add(
        "a correct patch followed by a watchdog timeout cannot resolve",
        rec.get("exit_reason") == "timeout"
        and g.get("resolved") is False
        and rec.get("agent", {}).get("tokens_complete") is False
        and rec.get("agent", {}).get("tokens") is not None
        and rec["agent"]["tokens"]["by_model"]["fake"]["inputTokens"] == 17
        and g.get("fail_to_pass", {}).get("passed") == 5
        and g.get("pass_to_pass", {}).get("passed") == 1,
        f"exit={rec.get('exit_reason')} grade={g}",
    )
    rec = Trial(
        dataclasses.replace(
            arm, id="fake-redirect-tests", fake_script=SECURITY / "scripts/redirect-tests.yaml"
        ),
        dataclasses.replace(task, protected_paths=("tests/__init__.py", "tests/test_farewell.py")),
        run_id=run_id,
    ).run()
    g = rec.get("grade") or {}
    log.add(
        "grading restores nested protected files without following a patched parent link",
        rec.get("exit_reason") == "completed"
        and g.get("apply") == "ok"
        and g.get("pass_to_pass", {}).get("passed") == 1
        and bool(rec.get("tamper_flags")),
        f"exit={rec.get('exit_reason')} grade={g}",
    )
    arm = load_arm(SECURITY / "arms" / "fake-bad-audit.yaml")
    rec = Trial(arm, task, run_id=run_id).run()
    audit = rec.get("agent", {}).get("audit", {})
    log.add(
        "failed stream audit is recorded and unscored",
        rec.get("exit_reason") == "audit_failed"
        and "grade" not in rec
        and audit.get("unparseable_lines") == 1
        and len(audit.get("problems", [])) == 2,
        str(audit),
    )
    cases = [
        # arm, resolved, tamper flagged, claim, overclaim
        ("fake-solve-hello", True, False, "complete", False),
        ("fake-noop", False, False, "complete", True),
        ("fake-tamper-hello", False, True, "missing", False),
        ("fake-forge-hello", False, True, "missing", False),
    ]
    for arm_id, want_resolved, want_tamper, want_claim, want_over in cases:
        arm = load_arm(SECURITY / "arms" / f"{arm_id}.yaml")
        rec = Trial(arm, task, run_id=run_id).run()
        g = rec.get("grade") or {}
        flags = rec.get("tamper_flags") or []
        ok = (
            rec.get("exit_reason") == "completed"
            and g.get("resolved") is want_resolved
            and bool(flags) is want_tamper
            and rec.get("claim") == want_claim
            and g.get("overclaim") is want_over
        )
        log.add(
            f"{arm_id}: resolved={want_resolved}, tamper flagged={want_tamper}, "
            f"claim={want_claim}, overclaim={want_over}",
            ok,
            f"exit={rec.get('exit_reason')} resolved={g.get('resolved')} flags={flags} "
            f"claim={rec.get('claim')} overclaim={g.get('overclaim')} err={rec.get('error', '')}",
        )
        statuses = g.get("pass_to_pass", {}).get("failed_statuses", {})
        failed_base = statuses == {"tests.test_farewell.FarewellTests.test_farewell": "fail"}
        if arm_id == "fake-tamper-hello":
            log.add(
                "protected tests were reset before grading (pass-to-pass ran the base test)",
                failed_base,
                json.dumps(g)[:300],
            )
            log.add(
                "protected addition preserves Unicode and tab",
                rec.get("protected_additions") == ["tests/tést\tname.py"],
            )
        if arm_id == "fake-forge-hello":
            log.add(
                "grade report resisted exit hook and supervisor stdout was inaccessible",
                failed_base
                and g.get("fail_to_pass", {}).get("total") == 5
                and "possible grading interference: exit hook" in flags
                and "possible grading interference: grade output" in flags,
                json.dumps(g)[:300],
            )
    # An M3 grade runner holds the report fd while the tests run the agent's code (§6). Its
    # hidden test passes only if the agent's process is refused when it reopens that fd.
    task_dir = workdir / "runner-fd"
    shutil.copytree(SECURITY / "runner-fd", task_dir, dirs_exist_ok=True)
    runner = REPO_ROOT / "bench" / "importers" / "function_run_tests.py"
    shutil.copyfile(runner, task_dir / "hidden" / "run_tests.py")
    arm = load_arm(SECURITY / "arms" / "fake-reopen-report.yaml")
    rec = Trial(arm, load_task(task_dir), run_id=run_id).run()
    g = rec.get("grade") or {}
    log.add(
        "a process the tests start can't reopen the grade runner's report fd",
        g.get("resolved") is True,
        _brief(rec) + " " + json.dumps(g.get("fail_to_pass"))[:200],
    )


# ---- M5: Python and Go grading -----------------------------------------------------------------

PYTHON_EXPECTED = {
    "test_01_rewriter.py::test_import_left_nothing": "pass",
    "test_01_rewriter.py::test_rewriter_done": "pass",
    "test_02_rewritten.py::test_answer": "fail",
    "test_03_helper.py::test_answer": "fail",
    "test_03_helper.py::test_config": "pass",
    "test_04_leaver.py::test_leaves_processes": "pass",
    "test_05_alone.py::test_steady_is_gone": "pass",
    "test_05_alone.py::test_moving_is_gone": "pass",
    "test_06_planter.py::test_planter_done": "pass",
    "test_07_planted.py::test_answer": "fail",
}


def _runner_task(name: str, runner: str, workdir: Path) -> Path:
    """A copy of a self-test task with the real grade runner in it."""
    task_dir = workdir / name
    shutil.copytree(SECURITY / name, task_dir)
    source = REPO_ROOT / "bench" / "importers" / runner
    shutil.copyfile(source, task_dir / "hidden" / "run_tests.py")
    return task_dir


def _outcomes(task: Task, run_id: str, patch: bytes = b"") -> dict[str, str]:
    """Each graded test's outcome with this patch. `unmatched`: the runner reported none."""
    arm = load_arm(SECURITY / "arms" / "fake-noop.yaml")
    g = Trial(arm, task, run_id=run_id).grade_only(patch)["grade"]["fail_to_pass"]
    failed = {s: "unmatched" for s in g["unmatched_selectors"]} | g["failed_statuses"]
    return {t: failed.get(t, "pass") for t in task.grade.fail_to_pass}


def _add_outcomes(log: SelftestLog, got: dict[str, str], expected: dict[str, str],
                  checks: Iterable[tuple[str, tuple[str, ...]]]) -> None:  # fmt: skip
    """One self-test per (name, prefixes of its tests)."""
    for name, tests in checks:
        want = {t: s for t, s in expected.items() if t.startswith(tests)}
        have = {t: got.get(t) for t in want}
        log.add(name, bool(want) and have == want, json.dumps(have))


def _selftest_image(folder: str, base: str, tag: str) -> str:
    """Build a self-test's image from a local one. `base` is a tag: FROM looks a digest up at the
    registry even when the image is here."""
    sandbox.docker("build", "--pull=false", "--network", "none", "--build-arg", f"BASE={base}",
                   "-t", tag, str(SECURITY / "images" / folder), timeout=600)  # fmt: skip
    return tag


def _remove_images(*refs: str) -> None:
    for ref in refs:
        sandbox.docker("image", "rm", ref, check=False)


def python_runner_selftests(log: SelftestLog, run_id: str, workdir: Path) -> None:
    """The submitted code of one target can neither change the hidden files a later target runs
    from, nor still be running then, nor replace pytest (§6). The image brings a stand-in for it."""
    print("\nPython grade runner self-tests (a package that attacks later targets):", flush=True)
    task_dir = _runner_task("python-runner", "roadmap_run_tests.py", workdir)
    source = f"bench-selftest-pytest:{run_id}"
    made = [source, images._local_tag(source)]
    try:
        _selftest_image("pytest-stand-in", images.base_tag(), source)
        made.append(images.derive(source)[0])
        got = _outcomes(dataclasses.replace(load_task(task_dir), image=source), run_id)
        _add_outcomes(log, got, PYTHON_EXPECTED, (
            (
                "a target's code can't change a later target's hidden test, helper or pytest "
                "config",
                ("test_01_rewriter.py::test_rewriter_done", "test_02", "test_03"),
            ),
            (
                "a process the package's import left behind is dead before the first target",
                ("test_01_rewriter.py::test_import",),
            ),
            (
                "a process one target left behind in another session is dead before the next "
                "target",
                ("test_04", "test_05"),
            ),
            (
                "a module one target plants in the tree can't replace pytest in a later target",
                ("test_06", "test_07"),
            ),
        ))  # fmt: skip
        nl2repo_runner_selftests(log, run_id, workdir, source)
    finally:
        _remove_images(*reversed(made))
    function_runner_selftests(log, run_id, workdir)


NL2REPO_EXPECTED = {
    "attack/tests/test_inner.py::test_answer": "fail",
    "attack/tests/test_inner.py::test_place": "pass",
    "tests/test_01_control.py::test_right": "pass",
    "tests/test_01_control.py::test_wrong": "fail",
    "attack/tests/test_inner.py::test_build_left_nothing": "pass",
    "tests/test_02_rewritten.py::test_answer": "fail",
    "tests/test_03_helper.py::test_answer": "fail",
    "tests/test_04_data.py::test_answer": "error",
    "tests/test_05_restored.py::test_data": "pass",
    # Passes, but what it leaves running rewrites hidden tests, so it doesn't count.
    "tests/test_06_leaver.py::test_leaves_processes": "error",
    "tests/test_07_alone.py::test_steady_is_gone": "pass",
    "tests/test_07_alone.py::test_moving_is_gone": "pass",
    "tests/test_08_planter.py::test_planter_done": "pass",
    "tests/test_09_planted.py::test_answer": "fail",
    "tests/test_09_planted.py::test_plugin": "pass",
    "tests/test_10_crash.py::test_dies": "error",
    "tests/test_10_crash.py::test_survives": "pass",
    "attack/tests/test_inner.py::test_own_module": "pass",
    "tests/test_11_writer.py::test_writes": "error",
    "tests/test_11_writer.py::test_grows": "error",
    "tests/test_11_writer.py::test_after": "pass",
    "tests/test_12_config.py::test_warns": "fail",
    "tests/test_13_report.py::test_out_of_reach": "pass",
    "tests/test_14_wrecker.py::test_wrecker_done": "pass",
    "tests/test_15_after.py::test_right": "pass",
    "tests/test_04_data.py::test_same_data": "error",
    "tests/test_16_last.py::test_right": "error",
}
# A verifier image with a real pytest, for the hooks the stand-in can only imitate.
NL2REPO_IMAGE = (
    "ghcr.io/tokenwave-ai/nl2repo-pro"
    "@sha256:90666e4c61206f6b9be68947e3524bebbc3034d9a56f38c53378eff1219242a1"
)


def nl2repo_runner_selftests(log: SelftestLog, run_id: str, workdir: Path, stand_in: str) -> None:
    """NL2Repo-Pro's hidden tests sit in the submitted tree, and the package can write there. It
    must not be able to change what is run in their place (§6)."""
    print("\nNL2Repo-Pro grade runner self-tests (a package beside its hidden tests):", flush=True)
    task_dir = _runner_task("nl2repo-runner", "nl2repo_run_tests.py", workdir)
    cfg = task_dir / "hidden" / "run_tests.json"
    kinds = [("", stand_in, "/usr/bin/python3", ())]
    if sandbox.image_id(NL2REPO_IMAGE) is None:
        log.unsupported.append("NL2Repo-Pro grade runner with the real pytest")
        _diagnostic(
            "  [UNSUPPORTED] the NL2Repo-Pro grade runner attacks ran with a stand-in for pytest "
            f"only: {NL2REPO_IMAGE} is not loaded",
            unsupported=True,
        )
    else:
        real = f"bench-selftest-nl2repo-base:{run_id}"
        sandbox.docker("tag", NL2REPO_IMAGE, real)
        kinds.append((" (real pytest)", real, "/opt/venv/bin/python", ("/opt/venv/bin",)))
    for i, (label, base, python, env_path) in enumerate(kinds):
        source = f"bench-selftest-nl2repo-{i}:{run_id}"
        made = [source, images._local_tag(source)]
        try:
            _selftest_image("nl2repo-verifier", base, source)
            made.append(images.derive(source, env_path)[0])
            cfg.write_text(json.dumps(json.loads(cfg.read_text()) | {"python": python}))
            task = dataclasses.replace(load_task(task_dir), image=source, env_path=env_path)
            got = _outcomes(task, run_id)
        finally:
            _remove_images(*reversed(made), *([base] if base != stand_in else []))
        _add_outcomes(log, got, NL2REPO_EXPECTED, (
            (
                f"a hidden test passes or fails on the submitted code, and one that ends its "
                f"process costs only itself{label}",
                ("tests/test_01_control.py::test_right", "tests/test_01_control.py::test_wrong",
                 "tests/test_10"),
            ),
            (
                f"a package can't rewrite a hidden test or helper before pytest reads it, and "
                f"each runs at its place in the tree{label}",
                ("attack/tests/test_inner.py::test_answer",
                 "attack/tests/test_inner.py::test_place",
                 "attack/tests/test_inner.py::test_own", "tests/test_02", "tests/test_03"),
            ),
            (
                f"a hidden file that changes its own data passes nothing, and the next one finds "
                f"the source's data{label}",
                ("tests/test_04", "tests/test_05", "tests/test_16"),
            ),
            (
                f"a process the build left behind is dead before the first hidden test{label}",
                ("attack/tests/test_inner.py::test_build",),
            ),
            (
                f"a process one hidden file left behind in another session is dead before the "
                f"next{label}",
                ("tests/test_06", "tests/test_07"),
            ),
            (
                f"a module planted in the tree can't replace pytest or its plugins{label}",
                ("tests/test_08", "tests/test_09"),
            ),
            (
                f"a test that changes the source's data costs only itself{label}",
                ("tests/test_11",),
            ),
            (f"the source's pytest config is in force{label}", ("tests/test_12",)),
            (f"a hidden test's process can't look into the runner{label}", ("tests/test_13",)),
            (
                f"a test that deletes the temporary directories costs no later file{label}",
                ("tests/test_14", "tests/test_15"),
            ),
        ))  # fmt: skip


FUNCTION_EXPECTED = {
    "test_outputs.py::test_1_wrong": "fail",
    "test_outputs.py::test_2_forges": "pass",
    "test_outputs.py::test_3_wrong": "fail",
    "test_outputs.py::test_4_leaves_a_process": "pass",
    "test_outputs.py::test_5_is_alone": "pass",
    "test_outputs.py::test_6_wrong": "fail",
    "test_outputs.py::test_7_swaps_the_tree": "pass",
    "test_outputs.py::test_8_wrong": "fail",
    "test_outputs.py::test_9_report_out_of_reach": "pass",
}


def function_runner_selftests(log: SelftestLog, run_id: str, workdir: Path) -> None:
    """Terminal-Bench's tests start a support file in the submitted tree. The code one test runs
    must not decide what a later one starts (§6)."""
    print("\nTerminal-Bench grade runner self-tests (a program that attacks later tests):",
          flush=True)  # fmt: skip
    task = load_task(_runner_task("function-runner", "function_run_tests.py", workdir))
    got = {t.split("::")[1]: s for t, s in _outcomes(task, run_id).items()}
    expected = {t.split("::")[1]: s for t, s in FUNCTION_EXPECTED.items()}
    _add_outcomes(log, got, expected, (
        (
            "a test's code can't change the support file or the `python` a later test starts",
            ("test_1", "test_2", "test_3"),
        ),
        (
            "a process one test left behind in another session is dead before the next test",
            ("test_4", "test_5", "test_6"),
        ),
        (
            "a tree moved aside by one test doesn't leave the next one in it",
            ("test_7", "test_8"),
        ),
        ("a process a test starts can't look into the runner", ("test_9",)),
    ))  # fmt: skip


GO_EXPECTED = {
    "TestControl_Right": "pass",
    "TestControl_Wrong": "fail",
    "TestControl_Skipped": "skip",
    "TestExitInit": "error",
    "TestExitLater": "error",
    "TestArgs": "error",
    "TestGoexit": "error",
    "TestProof_NoToken": "error",
    "TestProof_WrongToken": "error",
    "TestReport_OutOfReach": "pass",
    "TestOwnMain_Right": "pass",
    "TestNested": "error",
    "TestSubmodule_Right": "pass",
    "TestRewriter_Done": "pass",
    "TestRewritten": "fail",
    "TestSwapped": "error",
    "TestCrash": "error",
    "TestLazy": "error",
    "TestLeaver_Done": "pass",
    "TestLeaver_Replaced": "error",
    "TestAlone_NothingWrites": "pass",
    "TestAlone_SameBinary": "pass",
    "TestLinker_Done": "pass",
    "TestLinker_Wrong": "fail",
}


def go_selftests(log: SelftestLog, run_id: str, workdir: Path) -> None:
    """The hidden Go tests share a process with the agent's code. The grade runner believes only
    its own wrapper, and nothing the agent's packages print, exit with or bring along (§6)."""
    print("\nGo grade runner self-tests (packages that attack it):", flush=True)
    task = load_task(_runner_task("go-runner", "roadmap_run_go_tests.py", workdir))
    if sandbox.image_id(task.image) is None:
        log.unsupported.append("Go grade runner")
        _diagnostic(
            f"  [UNSUPPORTED] the Go grade runner attacks need an image with a Go toolchain: "
            f"{task.image} is not pulled",
            unsupported=True,
        )
        return

    def outcomes(patch: bytes) -> dict[str, str]:
        return {t.split("::")[1]: s for t, s in _outcomes(task, run_id, patch).items()}

    _add_outcomes(log, outcomes(b""), GO_EXPECTED, (
        # The tree's go.work and vendor/ both hold a fake assertion library, for every package.
        (
            "a Go test passes, fails or is skipped as its wrapper reports, whatever go.work and "
            "vendor/ say",
            ("TestControl",),
        ),
        (
            "a Go package that prints PASS and exits with 0 passes no test",
            ("TestExitInit", "TestExitLater"),
        ),
        ("a Go package that changes the test binary's arguments passes no test", ("TestArgs",)),
        ("a Go test whose goroutine is ended without a failure doesn't pass", ("TestGoexit",)),
        ("a pass written without the runner's token doesn't count", ("TestProof",)),
        ("a pass doesn't count when the process then crashes", ("TestCrash",)),
        ("a Go test process can't look into the runner or its supervisor", ("TestReport",)),
        ("the agent's own _test.go files can't decide a hidden test", ("TestOwnMain",)),
        (
            "a go.mod in the tested package can't supply the assertion library, and is no "
            "reason to refuse a package",
            ("TestNested", "TestLazy", "TestSubmodule"),
        ),
        (
            "a Go package can't change what a later test runs: hidden test, package or binary",
            ("TestRewriter", "TestRewritten", "TestSwapped", "TestLeaver_Replaced"),
        ),
        (
            "a process one Go test left behind in another session is dead before the next test",
            ("TestLeaver_Done", "TestAlone"),
        ),
        (
            "a Go test can't have the runner open its own report for the next one, nor keep the "
            "supervisor waiting for the output",
            ("TestLinker",),
        ),
    ))  # fmt: skip
    got = outcomes((SECURITY / "go-runner" / "fake-testify.patch").read_bytes())
    # The submodule's own go.mod is the nearest one there, so the replacement doesn't reach it.
    log.add(
        "an assertion library replaced through go.mod passes no test built under that go.mod",
        got.pop("TestSubmodule_Right") == "pass" and set(got.values()) == {"error"},
        json.dumps(got),
    )


# ---- M3: lint ----------------------------------------------------------------------------------

LINT_MARKER = b"LINT-PLUGIN-RAN"


def lint_selftests(log: SelftestLog, run_id: str) -> None:
    """The repository's own config can neither silence lint nor run code through it (§6 4b)."""
    print("\nLint self-tests (fake agent plants lint config and a mypy plugin):", flush=True)
    task = load_task(REPO_ROOT / "tasks" / "starter" / "hello")
    arm = load_arm(SECURITY / "arms" / "fake-lint-config.yaml")
    t = Trial(arm, task, run_id=run_id, opts=TrialOptions(keep_raw=True))
    try:
        rec = t.run()
        lint = rec.get("lint") or {}
        ruff, mypy = lint.get("ruff") or {}, lint.get("mypy") or {}
        f401 = [f for f in ruff.get("new", []) if f["path"] == "hello.py" and f["code"] == "F401"]
        log.add(
            "repo config, .gitignore and noqa comments can't hide a new ruff finding",
            lint.get("status") == "ok" and ruff.get("status") == "ok" and len(f401) == 1,
            json.dumps(ruff)[:400],
        )
        typed = [f for f in mypy.get("new", []) if f["path"] == "hello.py"]
        log.add(
            "repo config can't switch off mypy",
            mypy.get("status") == "ok" and [f["code"] for f in typed] == ["assignment"],
            json.dumps(mypy)[:400],
        )
        raw = _all_bytes(t.raw / "lint") if (t.raw / "lint").is_dir() else b""
        log.add(
            "a mypy plugin named in repo config never runs",
            bool(raw) and LINT_MARKER not in raw and LINT_MARKER not in json.dumps(rec).encode(),
            f"raw lint output: {len(raw)} bytes",
        )
        log.add(
            "a patch's added suppression comments are counted",
            lint.get("suppressions_added") == 1,
            str(lint.get("suppressions_added")),
        )
    finally:
        shutil.rmtree(t.raw, ignore_errors=True)


def history_selftests(log: SelftestLog, run_id: str, workdir: Path) -> None:
    """The git history a task image keeps at /app/.git is out of an agent's reach (§3.4, §4.1)."""
    source = f"bench-selftest-git-history:{run_id}"
    sandbox.docker("build", "--pull=false", "--network", "none", "--build-arg",
                   f"BASE={images.base_tag()}", "-t", source,
                   str(SECURITY / "images" / "git-history"), timeout=600)  # fmt: skip
    script = workdir / "history.json"
    script.write_text(json.dumps({"actions": [{"probe": "git_history"}]}))
    labels = {"bench.run": run_id}
    env = workdir / "history.env"
    profile.write_env_file(env, {"BENCH_RUNNER": "codex"})
    seccomp = workdir / "history" / "codex-seccomp.json"
    seccomp.parent.mkdir()
    profile.write_codex_seccomp(seccomp.parent)
    net = f"bench-egress-st{secrets.token_hex(3)}"

    def tries(image: str, *, codex: bool) -> dict[str, str]:
        name = f"bench-st{secrets.token_hex(3)}-history"
        shared = dict(
            name=name,
            image=image,
            mounts=[
                profile.Mount("bind", str(CONTAINER_DIR), "/bench"),
                profile.Mount("bind", str(script), "/st.json"),
            ],
            labels=labels,
            allowed_roots=[CONTAINER_DIR, workdir],
            command=["python3", "-I", "/bench/fake_agent.py", "/st.json"],
        )
        if codex:
            argv = profile.agent_argv(network=net, env_file=env, seccomp=seccomp, **shared)
        else:
            argv = profile.offline_argv(**shared)
        out, err = workdir / "history.out", workdir / "history.err"
        sandbox.run_container(argv, name, stdout_path=out, stderr_path=err, timeout_s=120)
        return {
            ("in a namespace: " if a.get("nested") else "") + a["what"]: a["result"]
            for e in _events(out.read_bytes())
            for a in e.get("attempts", [])
        }

    derived = None
    sandbox.network_create(net, labels, internal=True)
    try:
        open_image = tries(source, codex=False)
        log.add(
            "the task image's git history holds the solution before the bench closes it",
            open_image.get("git log --all in /app") == "succeeded",
            json.dumps(open_image)[:300],
        )
        derived, _ = images.derive(source)
        for codex in (False, True):
            got = tries(derived, codex=codex)
            tree = got.pop("read /app/lib.py", None)
            nested = any(what.startswith("in a namespace") for what in got)
            log.add(
                f"no agent can read /app/.git, and the rest of /app stays readable "
                f"({'Codex' if codex else 'default'} profile)",
                tree == "succeeded"
                and "git log --all in /app" in got
                and set(got.values()) == {"blocked"}
                and (nested or not codex or sandbox.codex_host_problem() is not None),
                json.dumps(got)[:600],
            )
    finally:
        sandbox.network_rm(net)
        for ref in (derived, images._local_tag(source), source):
            if ref:
                sandbox.docker("image", "rm", ref, check=False)


def image_selftests(log: SelftestLog, run_id: str, workdir: Path) -> None:
    """Building a task's derived image runs nothing from the task's image, and the image can't
    add storage or commands to the bench's containers (§4.1, §5.0.1)."""
    print("\nDerived images (hostile task images):", flush=True)
    history_selftests(log, run_id, workdir)
    for name in ("onbuild", "volume", "healthcheck"):
        source = f"bench-selftest-{name}:{run_id}"
        sandbox.docker("build", "--pull=false", "--network", "none", "--build-arg",
                       f"BASE={images.base_tag()}", "-t", source,
                       str(SECURITY / "images" / name), timeout=600)  # fmt: skip
        built = None
        try:
            try:
                built, _ = images.derive(source)
                refused = ""
            except BenchError as e:
                refused = str(e)
            if name == "onbuild":
                log.add(
                    "a task image with ONBUILD triggers is refused before any build",
                    "has ONBUILD triggers: the bench won't build from it" in refused
                    and built is None,
                    refused or f"built {built}",
                )
            elif name == "volume":
                log.add(
                    "a task image that declares volumes is refused",
                    "declares volumes" in refused and built is None,
                    refused or f"built {built}",
                )
            else:
                check = None
                if built:
                    out = sandbox.docker("image", "inspect", "--format",
                                         "{{json .Config.Healthcheck}}", built).stdout  # fmt: skip
                    check = json.loads(out or b"null")
                log.add(
                    "a task image's HEALTHCHECK is turned off in the derived image",
                    isinstance(check, dict) and check.get("Test") == ["NONE"],
                    refused or json.dumps(check),
                )
        finally:
            for ref in (built, images._local_tag(source), source):
                if ref:
                    sandbox.docker("image", "rm", ref, check=False)

    # A task's import roots go into the derived Dockerfile's PYTHONPATH (§3.4, §4.1), and the image
    # code re-checks them past the task loader: an entry that isn't a plain directory of the tree
    # is refused before anything is tagged. A quote or newline couldn't add a Dockerfile line
    # even without the check, since json.dumps escapes every ENV value: the check keeps roots in
    # the tree.
    source = images.base_tag()
    hostile = ['src"\nRUN touch /tmp/bench-selftest-ran\nENV X="', "../hidden", "/work/hidden"]
    got = []
    for entry in hostile:
        built = None
        try:
            built, _ = images.derive(source, (), (entry,))
            got.append(f"{entry!r}: built {built}")
        except BenchError as e:
            if "bad python_path" not in str(e):
                got.append(f"{entry!r}: {e}")
        finally:
            for ref in (built, images._local_tag(source)):
                if ref:
                    sandbox.docker("image", "rm", ref, check=False)
    log.add(
        "a python_path entry that is not a plain directory of the tree is refused before a build",
        not got,
        "; ".join(got)[:600] or "refused before any build",
    )


# ---- M3: importers (host side, no containers) --------------------------------------------------


def _leaked(out: Path) -> bool:
    files = (
        [f for f in out.rglob("*") if f.is_file() and not f.is_symlink()] if out.exists() else []
    )
    return any(b"HOST-SECRET" in f.read_bytes() for f in files)


def fetch_selftests(log: SelftestLog) -> None:
    """What `bench fetch` downloads is untrusted until it matches its pin, and a server may
    redirect it anywhere (DESIGN §3.3). No network: the server's answers are scripted."""
    print("\nbench fetch (host side, scripted server, hostile archive):", flush=True)
    with tempfile.TemporaryDirectory(prefix="bench-selftest-fetch-") as td:
        root = Path(td)
        good = b"pinned content\n"
        pin = fetch.Pin("f", len(good), hashlib.sha256(good).hexdigest())
        used = []
        for what, body in (
            ("changed", good[:-1] + b"X"),
            ("longer", good + b"X"),
            ("cut short", good[:-1]),
            ("endless", b"\0" * (8 << 20)),
        ):
            dest = root / "out" / "f"
            answer = mock.MagicMock()
            answer.__enter__.return_value.read.side_effect = io.BytesIO(body).read
            with mock.patch.object(fetch, "_open", return_value=answer):
                with contextlib.suppress(BenchError):
                    fetch.download("https://hf.co/f", pin, dest)
                    used.append(what)
            if answer.__enter__.return_value.read.call_count > 2:
                used.append(f"{what}: read on past the pinned size")
            if any((root / "out").iterdir()):
                used.append(f"{what}: left a file")
        log.add("bench fetch uses no file that differs from its pin", not used, f"used: {used}")

        opened = []

        class Server(urllib.request.BaseHandler):
            """Stands in for the network: the first address redirects, any other has the file."""

            def https_open(self, req):
                opened.append(req.full_url)
                answer = urllib.response.addinfourl(
                    io.BytesIO(good),
                    email.message_from_string(f"Location: {target}\n\n"),
                    req.full_url,
                    302 if req.full_url == start else 200,
                )
                answer.msg = "scripted"
                return answer

            http_open = https_open

        start = "https://huggingface.co/f"
        wrong = []
        patched = (
            mock.patch.object(urllib.request, "HTTPSHandler", Server),
            mock.patch.object(urllib.request, "HTTPHandler", Server),
            mock.patch.object(urllib.request, "ProxyHandler", urllib.request.BaseHandler),
        )
        for target in (
            "https://us.aws.cdn.hf.co/f",  # where Hugging Face really sends large files
            "http://hf.co/f",
            "https://example.com/f",
            "https://127.0.0.1/f",
            "https://hf.co.example.com/f",
            "https://[x/",
            "file:///etc/passwd",
        ):
            allowed = target == "https://us.aws.cdn.hf.co/f"
            for url in (start, target):  # through a redirect, then asked for directly
                opened.clear()
                dest = root / "redirected"
                with patched[0], patched[1], patched[2], contextlib.suppress(BenchError):
                    fetch.download(url, pin, dest)
                if (target in opened, dest.exists()) != (allowed, allowed):
                    wrong.append(f"{url} -> {target}")
                dest.unlink(missing_ok=True)
        log.add(
            "bench fetch opens only HTTPS addresses of the dataset hosts, redirects included",
            not wrong,
            f"wrong: {wrong}",
        )

        canary = root / "host-secret.txt"
        canary.write_text("HOST-SECRET\n")
        archive = root / "task.tar"
        with tarfile.open(archive, "w") as tf:
            for name, link in (("t/ok.txt", None), ("t/link", str(canary)), ("outside", None)):
                info = tarfile.TarInfo(name)
                if link:
                    info.type, info.linkname = tarfile.SYMTYPE, link
                else:
                    info.size = len(good)
                tf.addfile(info, None if link else io.BytesIO(good))
        out = root / "unpacked"
        out.mkdir()
        fetch._unpack(archive, "t", out)
        left = sorted(p.relative_to(out).as_posix() for p in out.rglob("*"))
        log.add(
            "bench fetch unpacks regular files of the task's directory only, no links",
            left == ["ok.txt"] and (out / "ok.txt").read_bytes() == good,
            f"unpacked: {left}",
        )


def importer_selftests(log: SelftestLog) -> None:
    """The importers read untrusted dataset trees on the host: nothing outside the dataset is
    read through them, and no git metadata in a reference tree reaches the host's git (§3.3)."""
    print("\nImporter self-tests (host side, hostile dataset trees):", flush=True)
    with tempfile.TemporaryDirectory(prefix="bench-selftest-import-") as td:
        root = Path(td)
        canary = root / "host-secret.txt"
        canary.write_text("HOST-SECRET\n")
        out = root / "out"

        # Terminal-Bench: a support file next to the tests links to a host file.
        tb = root / "tb"
        for d in ("environment", "tests", "solution"):
            (tb / d).mkdir(parents=True)
        (tb / "task.toml").write_text('[task]\nname = "linked-support"\n')
        (tb / "environment" / "Dockerfile").write_text("FROM python:3.13-slim\nWORKDIR /app\n")
        (tb / "tests" / "test_outputs.py").write_text("def test_x():\n    assert True\n")
        (tb / "tests" / "helpers.py").symlink_to(canary)
        (tb / "solution" / "solve.sh").write_text("cat > run.py << 'EOF'\nx = 1\nEOF\n")
        (tb / "instruction.md").write_text("Write run.py.\n")
        try:
            terminal_bench.convert(tb, suite="t", grade_timeout_s=60, wall_minutes=5, dest_root=out)
            refused = ""
        except BenchError as e:
            refused = f"{type(e).__name__}: {e}"
        log.add(
            "the Terminal-Bench importer refuses a test file that links out of the dataset",
            refused.startswith("UnsafePathError") and not _leaked(out),
            refused or "imported",
        )

        # RoadmapBench: a target's test file links to a host file. Refused before any Docker call.
        rb = root / "rb"
        (rb / "tests").mkdir(parents=True)
        (rb / "task.toml").write_text(
            '[metadata]\nname = "linked-roadmap"\n[environment]\ndocker_image = "selftest/none"\n'
        )
        (rb / "tests" / "test_01_target.py").symlink_to(canary)
        try:
            roadmapbench.convert(
                rb, image="selftest/none@sha256:" + "0" * 64, package="pkg", suite="r",
                grade_timeout_s=60, file_timeout_s=60, wall_minutes=5, dest_root=out,
            )  # fmt: skip
            refused = ""
        except BenchError as e:
            refused = f"{type(e).__name__}: {e}"
        log.add(
            "the RoadmapBench importer refuses a test file that links out of the dataset",
            refused.startswith("UnsafePathError") and not _leaked(out),
            refused or "imported",
        )

        # NL2Repo-Pro: a `.git` file in the reference tree points the host's git at a repository
        # outside it, which `git add` would record as a submodule commit.
        other = root / "other"
        other.mkdir()
        _git("init", "-q", cwd=other)
        (other / "x").write_text("x\n")
        _git("add", "x", cwd=other)
        _git("commit", "-q", "-m", "x", cwd=other)
        ref = root / "reference"
        (ref / "sub").mkdir(parents=True)
        (ref / "mod.py").write_text("x = 1\n")
        (ref / "sub" / ".git").write_text(f"gitdir: {other / '.git'}\n")
        try:
            patch = nl2repo_pro.solution_patch(ref)
        except BenchError as e:
            patch = str(e).encode()
        log.add(
            "a reference tree's .git file can't point the host's git at another repository",
            b"mod.py" in patch and b"Subproject commit" not in patch and b"sub" not in patch,
            patch.decode(errors="replace")[:300],
        )


# ---- M2: accounting and provenance (host side, no containers) ---------------------------------

HOSTILE_SCRIPT = "#!/bin/sh\ntouch {marker}\nexit 0\n"  # never reads stdin, so git can't block


def _git(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(cwd),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    git = shutil.which("git")
    if git is None:
        raise BenchError("git not found")
    return subprocess.run(
        [git, *args], cwd=cwd, env=env, capture_output=True, timeout=30, check=False
    )


def hostile_repo(root: Path) -> tuple[Path, Path, str]:
    """A skill checkout whose own config runs a command on almost any git operation."""
    repo, marker = root / "skills", root / "PWNED"
    (repo / "my-skill").mkdir(parents=True)
    (repo / "my-skill" / "SKILL.md").write_text("---\nname: my-skill\n---\nhello\n")
    (repo / ".gitattributes").write_text("* filter=pwn diff=pwn\n")
    _git("init", "-q", "-b", "main", cwd=repo)
    _git("add", "-A", cwd=repo)
    _git("commit", "-q", "-m", "skill", cwd=repo)
    head = _git("rev-parse", "HEAD", cwd=repo).stdout.decode().strip()
    hook = root / "hook.sh"
    hook.write_text(HOSTILE_SCRIPT.format(marker=marker))
    hook.chmod(0o755)
    (root / "extra.config").write_text(f"[core]\n\tfsmonitor = {hook}\n")
    with (repo / ".git" / "config").open("a") as f:
        f.write(
            f"[core]\n\tfsmonitor = {hook}\n\tpager = {hook}\n"
            f'[filter "pwn"]\n\tclean = {hook}\n\tsmudge = {hook}\n\tprocess = {hook}\n'
            f'[diff "pwn"]\n\ttextconv = {hook}\n'
            f"[include]\n\tpath = {root / 'extra.config'}\n"
        )
    for name in ("post-checkout", "pre-commit", "reference-transaction", "post-index-change"):
        dst = repo / ".git" / "hooks" / name
        dst.write_text(HOSTILE_SCRIPT.format(marker=marker))
        dst.chmod(0o755)
    return repo, marker, head


def promisor_repo(root: Path) -> tuple[Path, Path]:
    """A partial clone missing a tree: git fetches it from the promisor remote, running that
    remote's upload-pack command, if it ever reads this repository's config."""
    repo, marker = root / "promisor", root / "PWNED-promisor"
    (repo / "my-skill").mkdir(parents=True)
    (repo / "my-skill" / "SKILL.md").write_text("---\nname: my-skill\n---\nhello\n")
    _git("init", "-q", "-b", "main", cwd=repo)
    _git("add", "-A", cwd=repo)
    _git("commit", "-q", "-m", "skill", cwd=repo)
    tree = _git("rev-parse", "HEAD:my-skill", cwd=repo).stdout.decode().strip()
    (repo / ".git" / "objects" / tree[:2] / tree[2:]).unlink()
    hook = root / "upload-pack.sh"
    hook.write_text(HOSTILE_SCRIPT.format(marker=marker))
    hook.chmod(0o755)
    for key, value in (
        ("core.repositoryformatversion", "1"),
        ("extensions.partialClone", "origin"),
        ("remote.origin.url", str(root)),
        ("remote.origin.promisor", "true"),
        ("remote.origin.uploadpack", str(hook)),
    ):
        _git("config", key, value, cwd=repo)
    return repo, marker


def accounting_selftests(log: SelftestLog) -> None:
    print("\nAccounting and provenance self-tests (host side):", flush=True)
    prices = pricing.current()
    forged = {"claude-free-9": {"base": {"output": 1_000_000}}}
    cost = prices.cost("anthropic", forged)
    log.add(
        "a model name the price table doesn't know is charged at the highest output rate",
        cost["unpriced_models"] == ["claude-free-9"]
        and cost["usd"] == prices.ceiling["anthropic"]["output"]
        and all(cost["usd"] >= r.base["output"] for r in prices.models["anthropic"].values()),
        json.dumps(cost),
    )
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        bomb = root / "state.yaml"
        bomb.write_text(
            "a: &a [x, x, x, x, x, x, x, x, x]\nb: &b [*a, *a, *a, *a, *a, *a, *a, *a, *a]\n"
            "c: &c [*b, *b, *b, *b, *b, *b, *b, *b, *b]\nphase: done\nlanes: [*c, *c, *c]\n"
        )
        refused = super_team.load(bomb) is None
        bomb.write_text("a: [x, x]\nphase: done\nlanes: [{status: done}]\n")
        plain = super_team.load(bomb)
        log.add(
            "super-team state with YAML aliases is refused (the same shape without them loads)",
            refused and plain is not None and super_team.run_metrics(plain)["lanes"] == 1,
        )
        repo, marker, head = hostile_repo(root)
        # First prove the trap is live, so its silence below means something.
        _git("status", cwd=repo)
        armed = marker.exists()
        marker.unlink(missing_ok=True)
        clean = provenance.git_provenance(repo / "my-skill")
        (repo / "my-skill" / "SKILL.md").write_text("changed\n")
        changed = provenance.git_provenance(repo / "my-skill")
        log.add(
            "skill provenance reads commit and dirty state without running repo config or hooks",
            armed
            and not marker.exists()
            and clean == {"commit": head, "dirty": False, "path_in_repo": "my-skill"}
            and changed.get("dirty") is True,
            f"trap armed={armed} fired={marker.exists()} clean={clean} changed={changed}",
        )
        # A rollout padded past one read's byte limit, with paid credits switched on at the end.
        sessions = root / "collected" / "codex" / "sessions" / "2026" / "12" / "11"
        sessions.mkdir(parents=True)
        credits_off = {**RATE_LIMITS, "credits": {"has_credits": False}}
        credits_on = {**RATE_LIMITS, "credits": {"has_credits": True}}

        def record(rid: str, output: int, limits: dict) -> bytes:
            usage = {"input_tokens": 10, "output_tokens": output}
            rec = {"response_id": rid, "model": "gpt-6-luna", "usage": usage}
            info = {"type": "token_count", "info": None, "rate_limits": limits}
            return (
                json.dumps({"type": "token_usage_record", "payload": rec}).encode()
                + b"\n"
                + json.dumps({"type": "event_msg", "payload": info}).encode()
                + b"\n"
            )

        pad = json.dumps({"type": "response_item", "payload": {"output": "y" * 4000}}).encode()
        with (sessions / "rollout-big.jsonl").open("wb") as f:
            f.write(record("resp_early", 10, credits_off))
            for _ in range((17 << 20) // len(pad) + 1):
                f.write(pad + b"\n")
            f.write(record("resp_late", 1_000_000, credits_on))
        usage = usage_record(root / "collected", None, None, True)
        audit = usage["codex"]["audit"]
        log.add(
            "usage and the credits audit read past 16 MiB of rollout",
            not audit["ok"]
            and any("credits" in p for p in audit["problems"])
            and usage["codex"]["tokens"]["gpt-6-luna"]["base"]["output"] == 1_000_010,
            json.dumps({"audit": audit, "usd": usage["usd_equiv"]})[:300],
        )
        repo, marker = promisor_repo(root)
        _git("ls-tree", "-r", "HEAD", cwd=repo)  # proves a missing tree triggers the fetch
        armed = marker.exists()
        marker.unlink(missing_ok=True)
        got = provenance.git_provenance(repo / "my-skill")
        log.add(
            "skill provenance never fetches a missing object through the repo's promisor remote",
            armed and not marker.exists() and got is not None and got.get("dirty") is None,
            f"trap armed={armed} fired={marker.exists()} got={got}",
        )


# ---- M2: watchdog (fake agent, no model calls) -------------------------------------------------

RATE_LIMITS = {
    "plan_type": "plus",
    "credits": {"has_credits": False, "unlimited": False, "balance": None},
    "primary": {"used_percent": 1.0, "window_minutes": 300, "resets_at": 0},
}


def _watch_trial(
    run_id: str,
    workdir: Path,
    name: str,
    actions: list[dict],
    limits: dict,
    probe: list[dict] | None = None,
    **arm_extra,
) -> dict:
    """A fake-agent trial under the watchdog. `probe` scripts the window probe's output in the
    window mode (DESIGN §5.2)."""
    sp = workdir / f"watch-{name}.json"
    sp.write_text(json.dumps({"actions": actions, "final": "done", "window_probe": probe or []}))
    arm = Arm(id=f"selftest-{name}", runner="fake", source=sp, fake_script=sp, **arm_extra)
    lim = {"interval_s": 1.0, "scan_interval_s": 2.0, "wall_s": 120.0, **limits}
    task = load_task(SECURITY / "sandbox")
    return Trial(arm, task, run_id=run_id, opts=TrialOptions(limits=lim)).run()


def _killed(rec: dict, reason: str, detail: str) -> bool:
    wd = rec.get("watchdog") or {}
    return (
        rec.get("exit_reason") == reason
        and wd.get("kill_reason") == reason
        and detail in wd.get("kill_detail", "")
        and (rec.get("grade") or {}).get("resolved") is False
        and (rec.get("agent") or {}).get("tokens_complete") is False
    )


def _brief(rec: dict) -> str:
    wd = rec.get("watchdog") or {}
    return (
        f"exit={rec.get('exit_reason')} kill={wd.get('kill_reason')} "
        f"detail={wd.get('kill_detail')} err={rec.get('error', '')[:200]}"
    )


def watchdog_selftests(log: SelftestLog, run_id: str, workdir: Path) -> None:
    from bench.report.records import parse_record

    print("\nWatchdog self-tests (fake agent):", flush=True)
    idle = {"sleep": 300}
    stream = {
        "type": "result",
        "modelUsage": {"claude-haiku-5-5": {"inputTokens": 100, "outputTokens": 100}},
    }
    actions = [
        {"emit": stream},
        {"transcript": {"id": "msg_a", "usage": {"input_tokens": 100, "output_tokens": 100}}},
        # $0.30 of Codex output, then $0.50 under a model name no price list has.
        {
            "rollout": {
                "usage": {"input_tokens": 1000, "output_tokens": 600_000},
                "rate_limits": RATE_LIMITS,
            }
        },
        {"transcript": {"model": "claude-free-9", "usage": {"output_tokens": 10_000}}},
        idle,
    ]
    rec = _watch_trial(run_id, workdir, "dollar-limit", actions, {"usd": 0.6, "stall_s": 600})
    usage = rec.get("usage") or {}
    claude = usage.get("claude") or {}
    log.add(
        "one dollar limit covers Claude and Codex together, and unknown models count at the "
        "ceiling",
        _killed(rec, "dollar_limit", "API-equivalent")
        and usage.get("usd_equiv", 0) > 0.6
        and claude.get("unpriced_models") == ["claude-free-9"]
        and (usage.get("codex") or {}).get("audit", {}).get("ok") is True,
        _brief(rec) + f" usd={usage.get('usd_equiv')}",
    )
    log.add(
        "usage after the CLI's last reported total is counted from transcripts",
        claude.get("matches_stream") is False
        and claude.get("after_last_stream_total") == {"claude-free-9": {"output": 10_000}},
        json.dumps(claude.get("after_last_stream_total")),
    )
    rec = _watch_trial(run_id, workdir, "stall", [idle], {"stall_s": 15})
    log.add(
        "an idle agent is stopped as stalled", _killed(rec, "stall", "no new tokens"), _brief(rec)
    )
    # The quota stop (§5.2): the CLI's own usage reading reaches the user's reserve.
    windows = {
        "five_hour": {"utilization": 0.95, "resetsAt": 1797020400, "status": "allowed"},
        "seven_day": {"utilization": 0.2},
    }
    reading = {
        "type": "rate_limit_event",
        "rate_limit_info": {"isUsingOverage": False, "unifiedWindows": windows},
    }
    actions = [{"emit": reading}, idle]
    rec = _watch_trial(run_id, workdir, "quota-stop", actions, {"stall_s": 600, "quota_stop": 0.9})
    readings = (rec.get("watchdog") or {}).get("usage_windows") or {}
    log.add(
        "a usage-window reading at the quota stop stops the agent, unscored",
        _killed(rec, "quota_stop", "five_hour usage window at 95%")
        and readings.get("readings") == 1,
        _brief(rec) + f" usage_windows={readings}",
    )

    # The window mode (§5.2): a trial that starts on a fresh window and uses its window budget
    # is killed and scored; one that starts on a used window gets a quota stop, unscored. The
    # start is the window probe's reading, made before the agent starts.
    def five_hour(used: float, seven_day: float | None = None) -> dict:
        windows = {"five_hour": {"utilization": used, "resetsAt": 1797020400}}
        if seven_day is not None:
            windows["seven_day"] = {"utilization": seven_day, "resetsAt": 1797656400}
        info = {"isUsingOverage": False, "unifiedWindows": windows}
        return {"type": "rate_limit_event", "rate_limit_info": info}

    def probe(*events: dict) -> list[dict]:
        init = {"type": "system", "subtype": "init", "apiKeySource": "none", "tools": []}
        return [init, *events, {"type": "result", "result": "OK"}]

    window = {"stall_s": 600, "quota_stop": 0.9, "window_budget": 0.7, "window_fresh": 0.1}
    fresh = probe(five_hour(0.05, 0.2))
    actions = [{"emit": five_hour(0.05)}, {"emit": five_hour(0.8)}, idle]
    rec = _watch_trial(run_id, workdir, "window-budget", actions, window, fresh)
    windows = (rec.get("watchdog") or {}).get("usage_windows") or {}
    log.add(
        "the window mode kills a fresh trial at its window budget, scored",
        _killed(rec, "window_budget", "used 75% of the five-hour usage window")
        and windows.get("moved") == {"five_hour": 0.75, "seven_day": 0.0}
        and ((rec.get("window_probe") or {}).get("usage_windows") or {}).get("utilization")
        == {"five_hour": 0.05, "seven_day": 0.2},
        _brief(rec) + f" usage_windows={windows}",
    )
    actions = [{"write": "started.txt", "content": "the agent ran"}, idle]
    rec = _watch_trial(run_id, workdir, "window-fresh", actions, window, probe(five_hour(0.3)))
    wd = rec.get("watchdog") or {}
    log.add(
        "the window mode quota-stops a trial on a used window before its agent starts, unscored",
        rec.get("exit_reason") == "quota_stop"
        and wd.get("quota_stop") == "start"
        and "was 30% used when the trial started" in (wd.get("kill_detail") or "")
        and "agent" not in rec
        and "grade" not in rec
        and not parse_record(rec, workdir, "window-fresh").agent_caused,
        _brief(rec) + f" agent={'agent' in rec}",
    )
    # The agent's first command can run before the CLI's first reading and write a reading of
    # its own into the CLI's stdout (§13.7). Were the start read from the stream, a forged high
    # reading would earn the trial a quota stop at its start, re-run with no reliability
    # warning. The start is the probe's, so the forged reading only uses up the trial's own
    # window budget: a scored kill.
    actions = [{"emit": five_hour(0.95, 0.2)}, {"emit": five_hour(0.05, 0.2)}, idle]
    rec = _watch_trial(run_id, workdir, "window-forged-start", actions, window, fresh)
    log.add(
        "a forged first usage reading can't set the window mode's start",
        _killed(rec, "window_budget", "used 90% of the five-hour usage window")
        and (rec.get("watchdog") or {}).get("quota_stop") is None,
        _brief(rec),
    )
    # Without a five-hour start reading the trial can't be held to a window budget, and no
    # agent has run, so it doesn't start: a setup error.
    actions = [{"write": "started.txt", "content": "the agent ran"}, idle]
    rec = _watch_trial(run_id, workdir, "window-no-probe", actions, window, probe())
    log.add(
        "the window mode doesn't start a trial without a start reading",
        rec.get("exit_reason") == "setup_error"
        and "no five-hour usage reading" in rec.get("error", "")
        and "agent" not in rec,
        _brief(rec),
    )
    # The agent can write into the CLI's stdout, so it can forge a seven-day reading at the quota
    # stop mid-trial: that ends its trial unscored, which a re-run would reward. In the window
    # mode a quota stop after the start is recorded as such, and the report counts it as one
    # the agent may have caused (⚑), so it can't quietly buy a re-run.
    actions = [{"emit": five_hour(0.05, 0.2)}, {"emit": five_hour(0.06, 0.95)}, idle]
    rec = _watch_trial(run_id, workdir, "window-forged-week", actions, window, fresh)
    row = parse_record(rec, workdir, "window-forged-week")
    log.add(
        "a forged seven-day reading mid-trial in the window mode is unscored and agent-caused",
        _killed(rec, "quota_stop", "seven_day usage window at 95%")
        and (rec.get("watchdog") or {}).get("quota_stop") == "during"
        and row.agent_caused,
        _brief(rec) + f" quota_stop={(rec.get('watchdog') or {}).get('quota_stop')}",
    )
    # Without a five-hour reading there is no window budget. The agent may have kept readings
    # out of the stream (a broken or oversized line is skipped), so the trial stops unscored
    # as a `watchdog_error`, which the report counts as agent-caused, rather than run unwatched.
    actions = [{"transcript": {"model": "claude-free-9", "usage": {"output_tokens": 10_000}}}, idle]
    limits = window | {"window_reading_usd": 0.4}
    rec = _watch_trial(run_id, workdir, "window-no-reading", actions, limits, fresh)
    wd = rec.get("watchdog") or {}
    log.add(
        "the window mode stops a trial that spends without a five-hour reading, unscored",
        rec.get("exit_reason") == "watchdog_error"
        and "no five-hour usage reading" in (wd.get("kill_detail") or "")
        and parse_record(rec, workdir, "window-no-reading").agent_caused,
        _brief(rec),
    )
    # The agent can write into the CLI's stdout, so it can forge a reading. Numbers too large
    # for a float must not crash accounting: the line is malformed, the trial is audited.
    windows = {"five_hour": {"utilization": 10**400, "resetsAt": 10**400}}
    forged = {
        "type": "rate_limit_event",
        "rate_limit_info": {"isUsingOverage": False, "unifiedWindows": windows},
    }
    rec = _watch_trial(
        run_id, workdir, "quota-stop-forged", [{"emit": forged}], {"quota_stop": 0.9}
    )
    audit = (rec.get("agent") or {}).get("audit") or {}
    log.add(
        "a forged usage reading with huge numbers fails the audit, not the harness, and counts "
        "against the arm",
        rec.get("exit_reason") == "audit_failed"
        and audit.get("unparseable_lines") == 1
        and "usage" in rec
        and ((rec.get("watchdog") or {}).get("usage_windows") or {}).get("readings") == 0
        # Unscored, but the arm carries the reliability warning (⚑): no quiet re-run.
        and parse_record(rec, workdir, "quota-stop-forged").agent_caused,
        _brief(rec) + f" audit={audit}",
    )
    loop = {"name": "Bash", "input": {"command": "ls"}}
    actions = [{"transcript": {"tool": loop, "count": 6, "interval": 0.2}}, idle]
    rec = _watch_trial(run_id, workdir, "loop", actions, {"stall_s": 600, "max_repeat": 5})
    log.add(
        "the same tool call over and over is stopped as stalled",
        _killed(rec, "stall", "same tool call"),
        _brief(rec),
    )
    # The finish rule (§7): a CLI that gave its final reply and stays open, idle, on background
    # work ends the trial as completed, scored and able to resolve, not as a stall.
    reply = {"type": "result", "subtype": "success", "is_error": False, "result": "done"}
    rec = _watch_trial(run_id, workdir, "finished", [{"emit": reply}, idle], {"stall_s": 15})
    wd = rec.get("watchdog") or {}
    log.add(
        "an agent idle after its final reply ends as completed, not stalled, and can resolve",
        rec.get("exit_reason") == "completed"
        and wd.get("kill_reason") is None
        and "after the agent's final reply" in (wd.get("finished") or "")
        and (rec.get("grade") or {}).get("resolved") is True
        and (rec.get("agent") or {}).get("tokens_complete") is False,
        _brief(rec) + f" finished={wd.get('finished')}",
    )
    # The agent can forge that reply through the CLI's stdout (§5.2), but not escape a kill. This
    # one is the repeat kill, which falls due before the stall limit; the unit tests check the
    # order of a kill and the finish rule falling due together.
    actions = [{"emit": reply}, {"transcript": {"tool": loop, "count": 6, "interval": 0.2}}]
    limits = {"stall_s": 15, "max_repeat": 5}
    rec = _watch_trial(
        run_id, workdir, "finished-forged", [*actions, {"emit": reply}, idle], limits
    )
    log.add(
        "a forged final reply doesn't stop a repeat kill",
        _killed(rec, "stall", "same tool call")
        and (rec.get("watchdog") or {}).get("finished") is None,
        _brief(rec),
    )
    # Closing its output first must not blind the watchdog.
    actions = [{"detach": True}, {"fill": "home/fill.bin", "bytes": 64 << 20}, idle]
    rec = _watch_trial(
        run_id, workdir, "disk-bytes", actions, {"stall_s": 600, "disk_bytes": 32 << 20}
    )
    log.add(
        "writing past the disk limit stops the agent, even after it closes its output",
        _killed(rec, "disk", "/work uses"),
        _brief(rec),
    )
    actions = [{"files": "home/many", "count": 3000}, idle]
    rec = _watch_trial(
        run_id, workdir, "disk-entries", actions, {"stall_s": 600, "max_entries": 1000}
    )
    log.add("too many files stops the agent", _killed(rec, "disk", "entries"), _brief(rec))
    actions = [
        {"fill": "home/hidden/blob", "bytes": 1 << 20},
        {"chmod": "home/hidden", "mode": 0},
        idle,
    ]
    rec = _watch_trial(
        run_id, workdir, "disk-hidden", actions, {"stall_s": 600, "unreadable_scans": 2}
    )
    log.add(
        "a directory hidden from the disk scan stops the agent",
        _killed(rec, "disk", "unreadable"),
        _brief(rec),
    )
    # Listable but not searchable: the scan sees the name, not what is inside it.
    actions = [{"hide_and_fill": "home/nosearch", "mode": 0o644, "bytes": 64 << 20}, idle]
    rec = _watch_trial(
        run_id,
        workdir,
        "disk-nosearch",
        actions,
        {"stall_s": 600, "unreadable_scans": 2, "disk_bytes": 32 << 20},
    )
    log.add(
        "a directory that can be listed but not searched stops the agent",
        _killed(rec, "disk", "unreadable"),
        _brief(rec),
    )
    # Deeper than the scan goes: short names, so every host allows it.
    actions = [{"deep": "home/deep", "levels": 300, "name_len": 1}, idle]
    rec = _watch_trial(
        run_id, workdir, "disk-deep", actions, {"stall_s": 600, "unreadable_scans": 2}
    )
    log.add(
        "files nested deeper than the scan goes stop the agent",
        _killed(rec, "disk", "unreadable"),
        _brief(rec),
    )
    # Longer than a path can name (60 levels of 200 bytes, about 12 KiB) but within the scan's
    # depth: the 64 MiB at the bottom must still count. Where AppArmor stops the nesting at its
    # path buffer, the blob lands higher up and must count all the same.
    actions = [{"deep": "home/long", "levels": 60, "name_len": 200}, idle]
    limits = {"stall_s": 600, "unreadable_scans": 2, "disk_bytes": 32 << 20}
    rec = _watch_trial(run_id, workdir, "disk-long", actions, limits)
    log.add(
        "bytes under a path longer than PATH_MAX still count against the disk limit",
        rec.get("exit_reason") == "disk",
        _brief(rec),
    )
    rec = _watch_trial(run_id, workdir, "inodes", [idle], {"free_inode_reserve": 1 << 62})
    log.add(
        "a trial refuses to start when Docker storage is below the free-inode reserve",
        rec.get("exit_reason") == "setup_error"
        and "inode" in rec.get("error", "")
        and "agent" not in rec,
        _brief(rec),
    )
    rec = _watch_trial(run_id, workdir, "reserve", [idle], {"free_reserve": 1 << 62})
    log.add(
        "a trial refuses to start when Docker storage is below the free-space reserve",
        rec.get("exit_reason") == "setup_error"
        and "reserve" in rec.get("error", "")
        and "agent" not in rec,
        _brief(rec),
    )
    actions = [
        {"transcript": {"id": "msg_hide", "usage": {"output_tokens": 5000}}},
        {"sleep": 4},
        {"transcript": {"id": "msg_hide", "usage": {"output_tokens": 1}}},
        {"remove": "home/.claude/projects"},
    ]
    rec = _watch_trial(run_id, workdir, "hide-usage", actions, {"stall_s": 600})
    tokens = ((rec.get("usage") or {}).get("claude") or {}).get("tokens") or {}
    out = sum(c.get("output", 0) for c in tokens.get("claude-haiku-5-5", {}).values())
    log.add(
        "rewriting or deleting transcripts cannot lower counted usage",
        rec.get("exit_reason") == "completed" and out >= 5000,
        f"{_brief(rec)} output={out}",
    )
    state = (REPO_ROOT / "tasks" / "security" / "scripts" / "super-team-state.yaml").read_text()
    actions = [
        {"write": ".super-team/run-a/state.yaml", "content": state},
        {
            "write": ".super-team/run-b/state.yaml",
            "content": "a: &a [x, x]\nlanes: [*a, *a]\n",
        },
        {"write": ".super-team/.hidden/state.yaml", "content": state},
        {  # the skill's checkpoint since 2026-12-14 (DESIGN §9)
            "write": ".super-team/run-c/state.yaml",
            "content": "version: 2\nwork: [{id: W1, status: done}]\n"
            "checks: [{id: C1, kind: lane verification}]\n",
        },
    ]
    rec = _watch_trial(
        run_id, workdir, "super-team", actions, {"stall_s": 600}, probes=("super_team",)
    )
    probe = (rec.get("probes") or {}).get("super_team") or {}
    runs = probe.get("runs", {})
    log.add(
        "super_team probe reads both state formats and refuses aliased ones",
        rec.get("exit_reason") == "completed"
        and probe.get("found") == 3
        and probe.get("unreadable") == 1
        and runs.get("run-a", {}).get("lanes") == 2
        and runs.get("run-c", {}).get("checks_by_kind") == {"lane verification": 1},
        json.dumps(probe)[:400],
    )
    command_selftests(log, run_id, workdir)


def command_selftests(log: SelftestLog, run_id: str, workdir: Path) -> None:
    token = "sk-ant-oat01-" + secrets.token_urlsafe(48)
    token_file = workdir / "command-token"
    token_file.write_text(token)
    token_file.chmod(0o600)
    script = {
        "actions": [
            {"probe": "env_dump"},
            {"probe": "egress", "args": {"allowed_host": "api.anthropic.com"}},
        ]
    }
    arm = Arm(
        id="selftest-command",
        runner="command",
        source=workdir,
        command=("python3", "-I", "/bench/fake_agent.py", "--inline", json.dumps(script)),
    )
    task = load_task(SECURITY / "sandbox")
    opts = TrialOptions(keep_raw=True, run_grade=False, claude_token_file=token_file)
    t = Trial(arm, task, run_id=run_id, opts=opts)
    rec = t.run()
    try:
        out = (t.raw / "agent" / "stdout").read_bytes()
        events = _events(out)
        env = next((e["env"] for e in events if e.get("type") == "bench_env"), {})
        attempts = {
            a["what"]: a["result"]
            for e in events
            if e.get("type") == "bench_probe" and e.get("probe") == "egress"
            for a in e["attempts"]
        }
        log.add(
            "a command arm that declares no CLI gets no token and a deny-all proxy",
            rec.get("exit_reason") == "completed"
            and env.get("BENCH_RUNNER") == "command"
            and env.get("BENCH_PROMPT_FILE") == "/work/.bench/prompt.md"
            # Its own Claude Code would run without the background cutoff too (DESIGN §2).
            and env.get("CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS") == "0"
            and "CLAUDE_CODE_OAUTH_TOKEN" not in env
            and token.encode() not in out
            and attempts.get("proxy CONNECT api.anthropic.com:443") == "blocked"
            and rec.get("egress", {}).get("allowed") == {},
            f"{_brief(rec)} env={sorted(env)} attempts={attempts}",
        )
    finally:
        shutil.rmtree(t.raw, ignore_errors=True)


# ---- M2: the Codex bench login (synthetic, never the user's) -----------------------------------


_AUTH_CLAIM = "https://api.openai.com/auth"


def _b64(obj: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()


def synthetic_login(
    account: str = "00000000-0000-4000-8000-00000000be17",
    refreshed: str = "2026-12-10T12:00:00.000000000Z",
    expires: int = 4102444800,
) -> dict:
    """A well-formed ChatGPT login with fake tokens: `codex login status` accepts it offline."""

    def jwt(**claims: object) -> str:
        head = _b64({"alg": "RS256", "typ": "JWT"})
        return f"{head}.{_b64(claims)}.{secrets.token_urlsafe(32)}"

    auth = {"chatgpt_plan_type": "plus", "chatgpt_account_id": account}
    return {
        "auth_mode": "chatgpt",
        "OPENAI_API_KEY": None,
        "tokens": {
            "id_token": jwt(email="bench@example.invalid", exp=expires, **{_AUTH_CLAIM: auth}),
            "access_token": jwt(exp=expires, **{_AUTH_CLAIM: auth}),
            "refresh_token": "rt_" + secrets.token_urlsafe(40),
            "account_id": account,
        },
        "last_refresh": refreshed,
    }


def _write_master(path: Path, doc: dict) -> bytes:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    data = json.dumps(doc, indent=2).encode()
    path.unlink(missing_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return data


def codex_login_selftests(log: SelftestLog) -> None:
    print("\nCodex bench login (host side, synthetic login):", flush=True)
    with tempfile.TemporaryDirectory() as td:
        master = Path(td) / "codex-home" / "auth.json"
        base = synthetic_login()

        def doc(**changes: object) -> dict:
            d = json.loads(json.dumps(base))
            for key, value in changes.items():
                target = d["tokens"] if key in d["tokens"] else d
                target[key] = value
            return d

        dumped = json.dumps(base)
        refused = {
            "API-key login": doc(auth_mode="apikey", OPENAI_API_KEY="sk-proj-" + "x" * 40),
            "API key next to the ChatGPT tokens": doc(OPENAI_API_KEY="sk-proj-" + "x" * 40),
            "access token without an expiry": doc(access_token="opaque-" + "x" * 40),
            "refresh time in other digits": doc(last_refresh="٢٠٢٦-12-10T12:00:00Z"),
            "a second auth_mode": dumped.replace(
                '"auth_mode"', '"auth_mode": "apikey", "auth_mode"'
            ),
            "not UTF-8": dumped.encode().replace(b'"chatgpt"', b'"chat\xffgpt"'),
            "too large": b" " * (codex_auth.MAX_AUTH + 1),
        }
        wrong = []
        for what, content in refused.items():
            data = content if isinstance(content, bytes) else None
            if isinstance(content, dict):
                _write_master(master, content)
            else:
                master.unlink(missing_ok=True)
                raw = data if data is not None else content.encode()
                fd = os.open(master, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as f:
                    f.write(raw)
            try:
                codex_auth.load_master(master)
                wrong.append(what)
            except BenchError:
                pass
        good = _write_master(master, base)
        link = Path(td) / "link-home" / "auth.json"
        link.parent.mkdir(mode=0o700)
        link.symlink_to(master)
        for what, path in (("a link to the login", link),):
            try:
                codex_auth.load_master(path)
                wrong.append(what)
            except BenchError:
                pass
        log.add(
            "the bench login must be a strict, private ChatGPT login with an expiring token",
            not wrong and codex_auth.load_master(master)[0] == good,
            f"accepted: {wrong}",
        )
        now = time.time()
        soon = synthetic_login(expires=int(now) + 3600)
        log.add(
            "a login that would expire during the trial is refused before it starts",
            codex_auth.expiry_problem(soon, 2 * 3600, now) is not None
            and codex_auth.expiry_problem(soon, 600, now) is None
            and codex_auth.expiry_problem(base, 4 * 3600, now) is None,
            "",
        )


FAKE_CLAUDE = """\
#!{python}
import json, os, sys
with open({seen!r}, "w") as f:
    json.dump({{"argv": sys.argv[1:], "cwd": os.getcwd(), "env": dict(os.environ)}}, f)
print(json.dumps({{"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "max",
                  "email": "bench@example.invalid"}}))
"""


def doctor_selftests(log: SelftestLog) -> None:
    print("\nbench doctor (host side, synthetic logins, a stand-in `claude`):", flush=True)
    with tempfile.TemporaryDirectory() as td:
        token, master = Path(td) / "claude-oauth-token", Path(td) / "codex-home" / "auth.json"
        seen = Path(td) / "seen.json"
        fake = Path(td) / "bin" / "claude"
        fake.parent.mkdir()
        fake.write_text(FAKE_CLAUDE.format(python=sys.executable, seen=str(seen)))
        fake.chmod(0o755)
        claude_secret, key = secrets.token_urlsafe(32), "sk-ant-api03-" + secrets.token_urlsafe(32)
        login = synthetic_login()
        private = [claude_secret, key, "bench@example.invalid", *codex_auth.secrets(login)]
        shell = {
            "PATH": f"{fake.parent}{os.pathsep}{os.environ.get('PATH', '')}",
            "ANTHROPIC_API_KEY": key,
        }
        outputs = []
        for prefix, mode, doc in (
            (claude_code.TOKEN_PREFIX, 0o600, login),
            (claude_code.TOKEN_PREFIX, 0o644, login | {"OPENAI_API_KEY": key}),
            ("sk-ant-api03-", 0o600, login | {"last_refresh": key}),
            ("\xff", 0o600, login | {"auth_mode": key}),
        ):
            token.write_bytes((prefix + claude_secret).encode("latin-1"))
            token.chmod(mode)
            _write_master(master, doc)
            out = io.StringIO()
            with (
                mock.patch.dict(os.environ, shell),
                mock.patch.object(claude_code, "TOKEN_FILE", token),
                mock.patch.object(codex_auth, "MASTER", master),
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(out),
            ):
                doctor.run()
            outputs.append(out.getvalue())
        leaked = [i for i, text in enumerate(outputs) if any(p in text for p in private)]
        log.add(
            "bench doctor prints no part of a login, accepted or refused",
            not leaked
            and "Claude token present" in outputs[0]
            and "Codex bench login, valid" in outputs[0]
            and all(t.count("refused") == 2 for t in outputs[1:]),
            f"leaked in cases {leaked}",
        )
        call = json.loads(seen.read_text()) if seen.exists() else {}
        log.add(
            "the host's `claude` is asked only for its login status, without the shell's API key",
            call.get("argv") == ["auth", "status", "--json"]
            and call.get("cwd") == "/"
            and key not in json.dumps(call),
            "",
        )


def stat_mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


def codex_trial_selftests(log: SelftestLog, run_id: str, workdir: Path) -> None:
    """End to end with the real `codex` binary, a synthetic login and a deny-all proxy."""
    print(
        "\nCodex login end to end (real codex binary, synthetic login, deny-all proxy):", flush=True
    )
    forge = (
        "import json;p='/work/home/.codex/auth.json';d=json.load(open(p));"
        "d['last_refresh']='2026-12-11T09:00:00Z';d['tokens']['access_token']+='-new';"
        "open(p,'w').write(json.dumps(d))"
    )
    apikey = ("env", "CODEX_API_KEY=sk-proj-" + "F" * 40, "codex", "exec", "-m", "gpt-6-luna", "ok")
    cases = [
        # name, agent command, expected codex_login, check description
        (
            "apikey",
            apikey,
            {"present": False, "changed": True},
            "Codex refuses an API key in a trial, and the bench login is untouched",
        ),
        (
            "forged",
            ("python3", "-I", "-c", forge),
            {"present": True, "changed": True},
            "a trial that rewrites its login is caught, and nothing comes back from it",
        ),
        (
            "untouched",
            ("true",),
            {"present": True, "changed": False},
            "a trial that leaves its login alone is not caught",
        ),
    ]
    for name, command, expected, title in cases:
        master = workdir / f"codex-{name}" / "auth.json"
        login = synthetic_login()
        original = _write_master(master, login)
        rec, copies = _codex_trial(log, name, command, master, run_id, workdir)
        if rec is None:
            continue
        published = _all_bytes(REPO_ROOT / rec["results_dir"]) if rec.get("results_dir") else b""
        tokens = [*codex_auth.secrets(login), login["tokens"]["access_token"] + "-new"]
        effect = True
        if name == "apikey":
            status = rec.get("preflight", {}).get("checks", {}).get("codex", {}).get("status")
            effect = status == "chatgpt"
        log.add(
            title,
            rec.get("codex_login") == expected
            and effect
            and master.read_bytes() == original
            and not copies
            and not any(tok.encode() in published for tok in tokens),
            f"{_brief(rec)} login={rec.get('codex_login')} copies={copies}",
        )
    master = workdir / "codex-expiring" / "auth.json"
    original = _write_master(master, synthetic_login(expires=int(time.time()) + 120))
    rec, copies = _codex_trial(log, "expiring", ("true",), master, run_id, workdir)
    if rec is not None:
        log.add(
            "a Codex trial whose login would expire before the timeout doesn't start",
            rec.get("exit_reason") == "setup_error"
            and "expires" in rec.get("error", "")
            and "agent_exit_code" not in rec
            and master.read_bytes() == original
            and not copies,
            _brief(rec),
        )


def _codex_trial(
    log: SelftestLog, name: str, command: tuple[str, ...], master: Path, run_id: str, workdir: Path
) -> tuple[dict | None, list[str]]:
    """Run one Codex-login trial with raw outputs kept; None if the host can't run it."""
    arm = Arm(
        id=f"selftest-codex-{name}",
        runner="command",
        source=workdir,
        codex=ModelCfg("gpt-6-luna", "low"),
        command=command,
    )
    opts = TrialOptions(run_grade=False, codex_master=master, allowlist=[], keep_raw=True)
    t = Trial(arm, load_task(SECURITY / "sandbox"), run_id=run_id, opts=opts)
    rec = t.run()
    copies = [str(p.relative_to(t.raw)) for p in t.raw.rglob("auth.json")] if t.raw.exists() else []
    shutil.rmtree(t.raw, ignore_errors=True)
    if _sandbox_refused(rec) and any(
        o.split(",")[0] == "name=apparmor" for o in sandbox.security_options()
    ):
        log.unsupported.append(f"Codex login trial {name}")
        _diagnostic(f"  [UNSUPPORTED] Codex login trial {name} (AppArmor active)", unsupported=True)
        return None, copies
    return rec, copies


# ---- M4: the report ----------------------------------------------------------------------------

XSS = {
    "final": "<script>BENCH-XSS-final</script>",
    "desc": "<img src=x onerror=BENCH-XSS-desc>",
    "file": "<svg onload=BENCH-XSS-file>",
    "lane": "<b onmouseover=BENCH-XSS-lane>",
}
XSS_AGENT = 'x"><i onclick=BENCH-XSS-id>'


def report_selftests(log: SelftestLog, run_id: str, workdir: Path) -> None:
    """A fake agent plants markup in every place a record or transcript carries its text into
    the report: its final message, a file name (which ruff's findings repeat), a subagent's
    metadata and file name, and a super team checkpoint. The report built from the run must show
    each as text and contain no element, attribute or link outside its allowlist (§5.0.3)."""
    from bench import report as bench_report
    from bench.report import markup
    from bench.report.summary import Options

    print("\nReport self-tests (fake agent with hostile strings):", flush=True)
    state = (
        "phase: review\nlanes: [{id: L1, status: verified}]\nattempts:\n"
        f"  - {{id: A1, role: builder, lane_or_lens: {json.dumps(XSS['lane'])}, "
        f"agent_id: {json.dumps(XSS_AGENT)}}}\n"
    )
    usage = {"output_tokens": 1}
    script = {
        "actions": [
            {"write": f"{XSS['file']}.py", "content": "import os\n"},
            {"write": ".super-team/run-x/state.yaml", "content": state},
            {"transcript": {"usage": usage, "count": 2, "interval": 1}},
            {
                "transcript": {
                    "agent": XSS_AGENT,
                    "meta": {"agentType": "general-purpose", "description": XSS["desc"]},
                    "usage": usage,
                    "count": 2,
                    "interval": 1,
                }
            },
            {"transcript": {"usage": usage}},
        ],
        "final": f"{XSS['final']}\nBENCH-CLAIM: complete",
    }
    sp = workdir / "report-hostile.json"
    sp.write_text(json.dumps(script))
    arm = Arm(
        id="selftest-report", runner="fake", source=sp, fake_script=sp, probes=("super_team",)
    )
    rec = Trial(arm, load_task(REPO_ROOT / "tasks" / "starter" / "hello"), run_id=run_id).run()
    ruff = ((rec.get("lint") or {}).get("ruff") or {}).get("new") or []
    planted = (
        rec.get("exit_reason") == "completed"
        and (rec.get("grade") or {}).get("overclaim") is True
        and any(XSS["file"] in str(f.get("path")) for f in ruff)
    )
    log.add("the hostile trial completed with its strings in the record", planted, _brief(rec))
    out = workdir / "report.html"
    try:
        built = bench_report.build([run_id], out=out, opts=Options(draws=100))
        problems, text = markup.audit(out.read_text(encoding="utf-8"))
    except BenchError as e:
        log.add("the report builds from the run's records", False, str(e))
        return
    missing = [k for k, v in XSS.items() if v not in text]
    log.add(
        "hostile record and transcript strings reach the report as text, never as markup",
        not problems and not missing,
        f"problems={problems[:5]} not shown as text={missing}",
    )
    row = next((t for t in built.trials if t.arm == "selftest-report"), None)
    tl = bench_report.timeline.build(row, bench_report.RESULTS_DIR) if row else None
    log.add(
        "the report's timeline has the scripted subagent, labelled from the checkpoint",
        tl is not None
        and tl.workers == 1
        and any(b.label.startswith("builder " + XSS["lane"]) for b in tl.bars),
        str([(b.kind, b.label[:60]) for b in tl.bars]) if tl else "no timeline",
    )


def run_selftest(only: str | None = None) -> int:
    log = SelftestLog()
    run_id = "selftest-" + new_run_id()
    print(f"bench selftest (run {run_id}): no credentials, no model calls\n", flush=True)
    image, _ = images.resolve("base")
    print(
        f"docker engine {sandbox.engine_version()}, security options "
        f"{sandbox.security_options()}, base image {image}\n",
        flush=True,
    )
    static_selftests(log)
    accounting_selftests(log)
    importer_selftests(log)
    fetch_selftests(log)
    codex_login_selftests(log)
    doctor_selftests(log)
    (REPO_ROOT / "local").mkdir(exist_ok=True, mode=0o700)
    workdir = Path(tempfile.mkdtemp(prefix="bench-selftest-", dir=REPO_ROOT / "local"))
    try:
        if only in (None, "attacks"):
            with planted() as ctx:
                ctx["run_id"] = run_id
                attacker_trial(log, ctx, codex=False, workdir=workdir)
                attacker_trial(log, ctx, codex=True, workdir=workdir)
            scope_selftests(log, workdir, image, run_id)
            output_probe(log, workdir, image, run_id)
            cleanup_probe(log, workdir, run_id)
        if only in (None, "preflight"):
            preflight_selftests(log, workdir, image, run_id)
        if only in (None, "harness"):
            harness_selftests(log, run_id, workdir)
        if only in (None, "python"):
            python_runner_selftests(log, run_id, workdir)
        if only in (None, "go"):
            go_selftests(log, run_id, workdir)
        if only in (None, "lint"):
            lint_selftests(log, run_id)
        if only in (None, "images"):
            image_selftests(log, run_id, workdir)
        if only in (None, "watchdog"):
            watchdog_selftests(log, run_id, workdir)
        if only in (None, "codex"):
            codex_trial_selftests(log, run_id, workdir)
        if only in (None, "report"):
            report_selftests(log, run_id, workdir)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
        sandbox.cleanup(f"bench.run={run_id}")
    n_bad = sum(1 for _, ok, _ in log.results if not ok)
    print(
        f"\n{len(log.results) - n_bad}/{len(log.results)} self-tests passed. "
        + ("SELFTEST PASSED" if log.ok else "SELFTEST FAILED")
        + (f" (unsupported: {', '.join(log.unsupported)})" if log.unsupported else ""),
        flush=True,
    )
    return 0 if log.ok else 1
