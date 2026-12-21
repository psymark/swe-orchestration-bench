"""Exercise the trial state transitions without Docker, credentials or a real agent."""

import dataclasses
import hashlib
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bench import sandbox, selftest, trial, watchdog
from bench.arm import ModelCfg, load_arm
from bench.errors import BenchError, SetupError, UnsafePathError
from bench.paths import REPO_ROOT, tree_sha256
from bench.task import load_task


class TrialTests(unittest.TestCase):
    def setUp(self):
        td = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.object(trial, "TRIALS_DIR", Path(td)))
        self.enterContext(mock.patch.object(trial.images, "resolve", return_value=("img", "id")))
        self.enterContext(mock.patch.object(sandbox, "host_git_head", return_value={}))
        self.enterContext(mock.patch.object(sandbox, "require_engine", return_value="29.10.1"))
        self.cleanup = self.enterContext(mock.patch.object(sandbox, "cleanup"))
        self.tar = self.enterContext(mock.patch.object(sandbox, "run_to_tar"))
        self.tar.return_value = sandbox.RunResult(0, False, 1.0, 0, False)
        arm = load_arm(selftest.SECURITY / "arms" / "fake-noop.yaml")
        task = load_task(REPO_ROOT / "tasks/starter/hello")
        self.trial = trial.Trial(arm, task, run_id="test")
        for name in ("_prepare", "_start_proxy", "_stop_proxy", "_publish", "_lint"):
            self.enterContext(mock.patch.object(self.trial, name, return_value={}))
        self.trial._preflight = mock.Mock(return_value={"preflight": {"ok": True}})
        self.trial._agent = mock.Mock(return_value={"exit_reason": "completed"})
        self.trial._grade = mock.Mock(return_value={"grade": {"resolved": True}})

    def collect(self, *, diff=b"", names=b"", **extra):
        def write_output(argv, name, dest, **kwargs):
            dest.mkdir()
            (dest / "patch.diff").write_bytes(diff)
            (dest / "files.txt").write_bytes(names)
            (dest / "meta.json").write_text(json.dumps({"patch_bytes": len(diff), **extra}))
            return self.tar.return_value

        self.tar.side_effect = write_output

    def test_real_noop_is_graded(self):
        self.collect()
        rec = self.trial.run()
        self.assertEqual(rec["exit_reason"], "completed")
        self.trial._grade.assert_called_once()
        self.cleanup.assert_called_once_with(f"bench.trial={self.trial.id}")

    def test_record_names_the_setup_by_hash_even_when_the_trial_never_starts(self):
        arm, task = self.trial.arm, self.trial.task
        self.trial.arm = dataclasses.replace(
            arm, claude=ModelCfg("m", "high"), codex=ModelCfg("m", None)
        )
        trial.images.resolve.side_effect = SetupError("no image")
        rec = self.assert_unscored("setup_error")
        self.assertEqual(rec["arm_effort"], {"claude": "high", "codex": None})
        self.assertEqual(
            {k: rec[k] for k in rec if k.endswith("_sha256")},
            {
                "arm_file_sha256": hashlib.sha256(arm.source.read_bytes()).hexdigest(),
                "task_file_sha256": hashlib.sha256(
                    (task.root / "task.yaml").read_bytes()
                ).hexdigest(),
                "task_spec_sha256": hashlib.sha256(
                    (task.root / "spec.md").read_bytes()
                ).hexdigest(),
                "task_base_sha256": tree_sha256(task.repo_dir),
                "task_hidden_sha256": tree_sha256(task.hidden_dir),
            },
        )
        # Results may be shared, and a personal arm file's path is private.
        self.assertNotIn(str(REPO_ROOT), json.dumps(rec))
        self.assertNotIn(arm.source.name, json.dumps(rec))

    def copied_task(self) -> Path:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "suite" / "hello"
        shutil.copytree(REPO_ROOT / "tasks" / "starter" / "hello", root)
        self.trial.task = load_task(root)
        return root

    def test_a_task_that_changed_since_loading_is_not_graded(self):
        for part in ("hidden", "repo"):
            with self.subTest(part=part):
                root = self.copied_task()
                (root / part / "extra.py").write_text("assert True\n")
                with (
                    mock.patch.object(
                        sandbox, "volume_create", side_effect=AssertionError("graded")
                    ),
                    self.assertRaisesRegex(BenchError, f"{part}/ changed"),
                ):
                    trial.Trial._grade(self.trial, self.trial.raw)

    def test_an_unchanged_task_is_graded(self):
        self.copied_task()
        self.trial.raw.mkdir()
        (self.trial.raw / "patch.diff").write_text("")
        self.trial.image_ref = self.trial.grade_ref = "img"
        self.trial.files = ""
        out = self.trial.raw / "stdout"
        out.write_text(json.dumps({"tests": [], "seconds": 1}))
        ran = (sandbox.RunResult(0, False, 1.0, 0, False), out, out)
        with (
            mock.patch.object(sandbox, "volume_create"),
            mock.patch.object(self.trial, "_offline", return_value=("n", [])) as offline,
            mock.patch.object(self.trial, "_run", return_value=ran) as run,
            mock.patch.object(trial.grade, "grade_result", return_value={"resolved": False}),
        ):
            graded = trial.Trial._grade(self.trial, self.trial.raw)
        run.assert_called_once()
        self.assertEqual(graded["grade"], {"resolved": False, "grader_seconds": 1})
        # The tests run from the task's own files, on a read-only mount, never from a copy that the
        # code they run could change.
        hidden = [m.flag() for m in offline.call_args.args[1] if "hidden" in m.src + m.dst]
        src = self.trial.task.hidden_dir
        self.assertEqual(hidden, [f"type=bind,src={src},dst=/work/hidden,readonly"])

    def test_a_task_that_changed_before_the_trial_costs_no_agent_usage(self):
        # `--repetitions 3` loads the task once: an edit during the first trial reaches the rest.
        for part in ("hidden", "repo"):
            with self.subTest(part=part):
                self.setUp()
                root = self.copied_task()
                (root / part / "extra.py").write_text("assert True\n")
                rec = self.assert_unscored("setup_error")
                self.assertIn(f"{part}/ changed", rec["error"])
                self.trial._prepare.assert_not_called()
                self.trial._agent.assert_not_called()

    def assert_unscored(self, reason):
        rec = self.trial.run()
        self.assertEqual(rec["exit_reason"], reason)
        self.assertNotIn("grade", rec)
        self.cleanup.assert_called_once()
        return rec

    def test_collect_failure_overrides_completed(self):
        self.tar.side_effect = tarfile.ReadError("bad archive")
        self.assert_unscored("collect_error")
        self.trial._grade.assert_not_called()

    def test_truncated_patch_is_not_a_noop(self):
        self.collect(patch_truncated=True, patch_bytes=999)
        self.assert_unscored("collect_error")
        self.trial._grade.assert_not_called()

    def test_missing_artifacts_are_not_a_noop(self):
        self.assert_unscored("collect_error")
        self.trial._grade.assert_not_called()

    def test_truncated_tar_is_not_graded(self):
        self.tar.return_value = sandbox.RunResult(0, False, 1.0, 100, True)
        self.assert_unscored("collect_error")
        self.trial._grade.assert_not_called()

    def test_collect_failures_name_their_cause(self):
        # The agent's: anything the collector does with the trial volume, which the agent wrote.
        # The harness's: Docker failing to start the collector, or output that breaks no limit
        # yet doesn't add up.
        cases = [
            ("agent", lambda: self.collect(patch_truncated=True, patch_bytes=999)),
            ("agent", lambda: self.collect(repo_missing=True)),
            ("agent", lambda: self.collect(diff=b"x", names=b"")),
            ("agent", lambda: self.collector_returns(sandbox.RunResult(1, False, 1.0, 0, False))),
            (
                "agent",
                lambda: self.collector_returns(sandbox.RunResult(137, True, 600.0, 0, False)),
            ),
            ("agent", lambda: self.collector_returns(sandbox.RunResult(125, False, 1.0, 9, True))),
            (
                "agent",
                lambda: self.collector_raises(
                    UnsafePathError("too many members in container output")
                ),
            ),
            (
                "harness",
                lambda: self.collector_returns(sandbox.RunResult(125, False, 1.0, 0, False)),
            ),
            (
                "harness",
                lambda: self.collector_returns(sandbox.RunResult(127, False, 1.0, 0, False)),
            ),
            ("harness", lambda: self.collector_raises(tarfile.ReadError("bad archive"))),
            ("harness", lambda: self.collector_raises(FileNotFoundError("docker"))),
            (
                "harness",
                lambda: self.collector_returns(self.tar.return_value),
            ),  # clean exit, no files
            ("harness", lambda: self.collect(diff=b"x", names=b"M\0a\0", patch_bytes=5)),
        ]
        for i, (cause, setup) in enumerate(cases):
            with self.subTest(i=i, cause=cause):
                self.setUp()
                setup()
                rec = self.assert_unscored("collect_error")
                self.assertEqual(rec["collect_cause"], cause, rec["error"])
                self.assertNotIn("Errno", rec["error"])  # failed where it meant to, not later
                self.trial._grade.assert_not_called()

    def collector_returns(self, res):
        def run(argv, name, dest, *, timeout_s, stderr_path):
            stderr_path.write_bytes(b"collector diagnostics")  # as run_container always does
            if res.exit_code == 0 and not (res.timed_out or res.truncated):
                dest.mkdir()  # as safe_extract does, here from an empty archive
            return res

        self.tar.side_effect = run

    def collector_raises(self, exc):
        self.tar.side_effect = exc

    def test_grade_exception_overrides_completed(self):
        self.collect()
        self.trial._grade.side_effect = subprocess.TimeoutExpired(["docker"], 1)
        self.assert_unscored("harness_error")

    def test_audit_failure_is_unscored(self):
        self.collect()
        self.trial._agent.return_value = {"exit_reason": "audit_failed"}
        self.assert_unscored("audit_failed")
        self.trial._grade.assert_not_called()

    def check_watchdog_failure(self, reason):
        self.collect(diff=b"solution", names=b"M\0hello.py\0")
        self.trial._agent.return_value = {"exit_reason": reason, "agent": {"tokens": {"input": 7}}}
        self.trial._grade.return_value = {"grade": {"resolved": True, "tests_passed": 1.0}}
        rec = self.trial.run()
        self.assertEqual(rec["exit_reason"], reason)
        self.assertEqual(rec["grade"], {"resolved": False, "tests_passed": 1.0, "overclaim": False})
        self.assertEqual(rec["agent"]["tokens"], {"input": 7})

    def test_timeout_cannot_resolve(self):
        self.check_watchdog_failure("timeout")

    def test_the_finish_rule_covers_claude_code_arms_only(self):
        # DESIGN §7: a command arm's stdout may relay a worker's final reply while the arm still
        # works; Codex writes no Claude reply. The fake runner stands in for Claude Code.
        for runner, want in (
            ("claude-code", True),
            ("fake", True),
            ("command", False),
            ("codex", False),
        ):
            arm = dataclasses.replace(self.trial.arm, runner=runner)
            self.assertIs(trial.finish_rule(arm), want, runner)

    def test_the_reaper_deletes_every_env_file_of_an_abandoned_trial(self):
        # Each role's env file holds the login, the window probe's too (DESIGN §5.0.1). A harness
        # killed mid-trial leaves them; the next run's reaper must not.
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "0123abcd"
            d.mkdir()
            (d / ".active").write_bytes(b"1")
            roles = ("preflight", "window-probe", "agent")
            for role in roles:
                (d / f"env-{role}").write_text("CLAUDE_CODE_OAUTH_TOKEN=x\n")
            (d / "env-dir").mkdir()  # not an env file: left alone, and no crash
            with mock.patch.object(trial.sandbox, "cleanup") as cleanup:
                trial.reap_stale_trials(Path(td))
            cleanup.assert_called_once_with("bench.trial=0123abcd")
            self.assertEqual(sorted(p.name for p in d.iterdir()), ["env-dir"])

    def test_the_finish_rule_ends_a_trial_as_completed_not_killed(self):
        # DESIGN §7: the watchdog stopped a CLI that had given its final reply and stayed open,
        # idle, on background work. Every other stop keeps its own exit reason.
        def reason(exit_code=0, timed_out=False, truncated=False, killed=None):
            res = sandbox.RunResult(exit_code, timed_out, 1.0, 0, truncated, killed)
            return trial.agent_exit_reason(res)

        self.assertEqual(reason(137, killed=watchdog.FINISHED), "completed")
        self.assertEqual(reason(137, killed="stall"), "stall")
        self.assertEqual(reason(137, killed="dollar_limit"), "dollar_limit")
        self.assertEqual(reason(137, timed_out=True), "timeout")
        self.assertEqual(reason(0, truncated=True), "output_limit")
        self.assertEqual(reason(0), "completed")
        self.assertEqual(reason(1), "crash")
        # Completed, so its grade stands: it can resolve.
        self.collect(diff=b"solution", names=b"M\0hello.py\0")
        self.trial._agent.return_value = {
            "exit_reason": "completed",
            "watchdog": {"kill_reason": None, "finished": "after the agent's final reply"},
        }
        rec = self.trial.run()
        self.assertEqual(rec["exit_reason"], "completed")
        self.assertIs(rec["grade"]["resolved"], True)

    def test_a_quota_stop_at_the_start_runs_nothing_after(self):
        # The window mode checks its start before the agent starts (DESIGN §5.2): no agent ran,
        # so there is nothing to collect or grade.
        self.collect()
        self.trial._agent.return_value = {
            "exit_reason": "quota_stop",
            "watchdog": {"quota_stop": "start"},
        }
        rec = self.trial.run()
        self.assertEqual(rec["exit_reason"], "quota_stop")
        self.tar.assert_not_called()
        self.trial._grade.assert_not_called()
        self.assertNotIn("usage", rec)

    def window_probe(self, stdout: bytes, exit_code: int = 0):
        t = self.trial
        t.net, t.label = "bench-egress-t", {}
        t.raw.mkdir(parents=True, exist_ok=True)
        seen = {}

        def run(role, name, argv, timeout_s, tick=None):
            d = t.raw / role
            d.mkdir(exist_ok=True)
            (d / "stdout").write_bytes(stdout)
            (d / "stderr").write_bytes(b"")
            seen["argv"] = argv
            seen["env"] = (t.raw / f"env-{role}").read_text()
            return sandbox.RunResult(exit_code, False, 1.0, len(stdout), False), d / "stdout", None

        t._run = run
        return t._window_probe(self.spec()), seen

    def spec(self):
        from bench.runners.base import RunnerSpec

        env = {"BENCH_RUNNER": "claude-code", "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-x"}
        return RunnerSpec(allowlist=[], env=env | {"BENCH_MODEL": "m"})

    def probe_stream(self, *events) -> bytes:
        init = {"type": "system", "subtype": "init", "apiKeySource": "none", "tools": []}
        return b"".join(json.dumps(e).encode() + b"\n" for e in (init, *events))

    def test_window_probe_reads_the_start_out_of_the_agents_reach(self):
        windows = {"five_hour": {"utilization": 0.07, "resetsAt": 1797020400}}
        reading = {
            "type": "rate_limit_event",
            "rate_limit_info": {"isUsingOverage": False, "unifiedWindows": windows},
        }
        self.trial.arm = dataclasses.replace(self.trial.arm, runner="claude-code")
        info, seen = self.window_probe(self.probe_stream(reading, {"type": "result"}))
        self.assertTrue(info["ok"])
        self.assertEqual(info["usage_windows"]["utilization"], {"five_hour": 0.07})
        argv = seen["argv"]
        end = argv.index("--")
        # The bench base image, on the trial's network, with no trial volume.
        self.assertEqual(argv[end + 1], trial.images.base_tag())
        self.assertEqual(argv[argv.index("--network") + 1], "bench-egress-t")
        self.assertFalse(any("type=volume" in a for a in argv[:end]))
        self.assertEqual(argv[end + 2 :], ["-I", "/bench/window_probe.py", "claude"])
        # Only the login and the role reach it.
        keys = sorted(line.split("=", 1)[0] for line in seen["env"].splitlines())
        self.assertEqual(keys, ["BENCH_ROLE", "BENCH_RUNNER", "CLAUDE_CODE_OAUTH_TOKEN"])
        self.assertFalse((self.trial.raw / "env-window-probe").exists())

    def test_a_window_probe_without_a_reading_is_a_setup_error(self):
        windows = {"seven_day": {"utilization": 0.07}}
        week_only = {
            "type": "rate_limit_event",
            "rate_limit_info": {"isUsingOverage": False, "unifiedWindows": windows},
        }
        for stdout, code, why in (
            (self.probe_stream({"type": "result"}), 0, "no five-hour usage reading"),
            (self.probe_stream(week_only), 0, "no five-hour usage reading"),
            (self.probe_stream({"type": "result"}), 1, "exit code 1"),
            (b"not json\n", 0, "malformed"),
        ):
            with self.assertRaises(SetupError) as cm:
                self.window_probe(stdout, code)
            self.assertIn(why, str(cm.exception))

    def test_output_limit_cannot_resolve(self):
        self.check_watchdog_failure("output_limit")

    def test_claim_of_completion_without_resolving_is_an_overclaim(self):
        self.collect(diff=b"x", names=b"M\0hello.py\0")
        claim = {"final_message": "Done.\nBENCH-CLAIM: complete"}
        # The claim is judged against the tests, before a watchdog kill forces resolved off.
        # A quota stop is unscored, so it has no overclaim value.
        for reason, resolved, over in (
            ("completed", True, False),
            ("completed", False, True),
            ("timeout", True, False),
            ("timeout", False, True),
            ("quota_stop", True, None),
        ):
            t = trial.Trial(self.trial.arm, self.trial.task, run_id="test")
            for name in ("_prepare", "_start_proxy", "_stop_proxy", "_publish", "_lint"):
                setattr(t, name, mock.Mock(return_value={}))
            t._preflight = mock.Mock(return_value={"preflight": {"ok": True}})
            t._agent = mock.Mock(return_value={"exit_reason": reason, "agent": claim})
            t._grade = mock.Mock(return_value={"grade": {"resolved": resolved}})
            rec = t.run()
            self.assertEqual((rec["claim"], rec["grade"]["overclaim"]), ("complete", over), reason)

    def test_cleanup_failure_preserves_marker(self):
        self.collect()
        self.cleanup.side_effect = BenchError("daemon down")
        self.assert_unscored("harness_error")
        self.assertTrue((self.trial.raw / ".active").is_file())

    def test_signal_exit_still_cleans_up(self):
        self.trial._agent.side_effect = SystemExit(143)
        with self.assertRaises(SystemExit):
            self.trial.run()
        self.cleanup.assert_called_once()
        self.assertFalse((self.trial.raw / ".active").exists())


class SandboxTests(unittest.TestCase):
    def test_ubuntu_mount_denial_only_unsupported_with_apparmor(self):
        refusal = {
            "exit_reason": "setup_error",
            "versions": {"seccomp": "codex"},
            "preflight": {
                "ok": False,
                "checks": {
                    "env": {"ok": True},
                    "codex-sandbox": {
                        "ok": False,
                        "network_control": True,
                        "exit": 1,
                        "seen": [],
                        "stderr_tail": "bwrap: Failed to make / slave: Permission denied\n",
                    },
                },
            },
        }
        workdir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx = {"listener": mock.Mock(port=12345), "run_id": "test"}
        with (
            mock.patch.object(selftest, "Trial") as fake,
            mock.patch.object(sandbox, "security_options") as options,
            mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}),
            mock.patch("builtins.print") as output,
        ):
            fake.return_value.run.return_value = refusal
            fake.return_value.raw = workdir / "raw"
            for active in (True, False):
                output.reset_mock()
                options.return_value = ["name=apparmor"] if active else []
                report = selftest.SelftestLog()
                selftest.attacker_trial(report, ctx, codex=True, workdir=workdir)
                self.assertEqual(report.ok, active)
                self.assertEqual(report.unsupported, ["Codex-arm attacks"] if active else [])
                warnings = [
                    c.args[0] for c in output.call_args_list if c.args[0].startswith("::warning::")
                ]
                self.assertEqual(len(warnings), int(active))
                if active:
                    self.assertIn("[UNSUPPORTED] Codex-arm attacks", warnings[0])
                    self.assertIn("bwrap: Failed to make / slave: Permission denied", warnings[0])

    def test_specific_bwrap_refusal_required(self):
        sbx = {
            "ok": False,
            "network_control": True,
            "exit": 1,
            "seen": [],
            "stderr_tail": "bwrap: No permissions to create a new namespace",
        }
        checks = {"env": {"ok": True}, "codex-sandbox": sbx}
        rec = {"exit_reason": "setup_error", "preflight": {"ok": False, "checks": checks}}
        self.assertTrue(selftest._sandbox_refused(rec))
        self.assertFalse(selftest._sandbox_refused({"exit_reason": "setup_error"}))
        self.assertFalse(selftest._sandbox_refused({**rec, "grade": {}}))
        self.assertFalse(selftest._sandbox_refused({**rec, "agent": {}}))
        for bad in (
            {"seen": ["NET-OPEN"]},
            {"network_control": False},
            {"exit": 0},
            {"ok": True},
            {"stderr_tail": "bwrap: command not found"},
            {"stderr_tail": "bwrap: another mount: Permission denied"},
            {"stderr_tail": "unrelated error"},
        ):
            with self.subTest(bad=bad), mock.patch.dict(sbx, bad):
                self.assertFalse(selftest._sandbox_refused(rec))
        checks["env"]["ok"] = False
        self.assertFalse(selftest._sandbox_refused(rec))

    def test_attached_cli_shutdown_is_bounded(self):
        proc = mock.Mock()
        proc.wait.side_effect = [subprocess.TimeoutExpired(["docker"], 5), 137]
        with (
            mock.patch.object(sandbox, "kill", return_value=False),
            mock.patch.object(sandbox, "rm_container") as remove,
        ):
            sandbox._stop_attached(proc, "bench-test")
        remove.assert_called_once_with("bench-test")
        proc.kill.assert_called_once()
        self.assertTrue(all(call.kwargs["timeout"] > 0 for call in proc.wait.call_args_list))
