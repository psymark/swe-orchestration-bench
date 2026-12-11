"""The codex runner (M2): login rules, the exec event summary and the AppArmor refusal."""

import argparse
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bench import cli, codex_auth, sandbox
from bench.arm import load_arm
from bench.errors import BenchError, FormatError
from bench.paths import REPO_ROOT
from bench.runners import codex
from bench.selftest import synthetic_login


def _master(td: str, doc: dict, mode: int = 0o600) -> Path:
    p = Path(td) / "auth.json"
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, "w") as f:
        json.dump(doc, f)
    return p


class LoginTests(unittest.TestCase):
    def test_master_must_be_a_private_chatgpt_login(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(BenchError):
                codex_auth.load_master(Path(td) / "auth.json")  # missing
            p = _master(td, synthetic_login(), 0o644)
            with self.assertRaisesRegex(BenchError, "mode 600"):
                codex_auth.load_master(p)
            p.chmod(0o600)
            self.assertEqual(len(codex_auth.secrets(codex_auth.load_master(p)[1])), 3)
            for change in ({"auth_mode": "apikey"}, {"OPENAI_API_KEY": "sk-x"}, {"tokens": {}}):
                p.unlink(missing_ok=True)
                _master(td, {**synthetic_login(), **change})
                with self.assertRaises(BenchError):
                    codex_auth.load_master(p)

    def test_refresh_times_compare_to_the_nanosecond(self):
        at = codex_auth.refreshed_at
        self.assertLess(
            at({"last_refresh": "2026-12-10T12:00:00.123456789Z"}),
            at({"last_refresh": "2026-12-10T12:00:00.12345679Z"}),
        )
        self.assertEqual(at({"last_refresh": "2026-12-10T12:00:00Z"})[1], 0)
        for bad in ("2026-12-10T12:00:00+02:00", "2026-12-10 12:00:00Z", "", None):
            self.assertIsNone(at({"last_refresh": bad}))

    def test_spec_seeds_login_and_allows_only_chatgpt(self):
        with tempfile.TemporaryDirectory() as td:
            master = _master(td, synthetic_login())
            arm = load_arm(REPO_ROOT / "arms" / "solo-codex.yaml")
            s = codex.spec(arm, master)
            self.assertEqual(s.codex_files["auth.json"], master.read_bytes())
        self.assertEqual(s.allowlist, ["chatgpt.com"])
        self.assertEqual(s.preflight, ["env", "codex", "codex-sandbox"])
        self.assertIn(b'forced_login_method = "chatgpt"', s.codex_files["config.toml"])
        self.assertEqual(s.env["BENCH_CODEX_MODEL"], "gpt-6.2-sol")

    def test_arm_cannot_replace_the_login_files(self):
        from bench.errors import SetupError
        from bench.task import load_task
        from bench.trial import Trial, TrialOptions

        with tempfile.TemporaryDirectory() as td:
            master = _master(td, synthetic_login())
            arm = load_arm(REPO_ROOT / "arms" / "solo-codex.yaml")
            s = codex.spec(arm, master)
            s.seed_codex["config.toml"] = master
            t = Trial(
                arm,
                load_task(REPO_ROOT / "tasks" / "starter" / "hello"),
                run_id="unit",
                opts=TrialOptions(codex_master=master),
            )
            t.raw = Path(td) / "raw"
            t.raw.mkdir()
            with mock.patch("bench.trial.sandbox") as sb, self.assertRaises(SetupError):
                t._prepare(s)
            sb.volume_create.assert_not_called()

    def test_codex_runner_needs_a_codex_block(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "a.yaml"
            p.write_text("id: a\nrunner: codex\n")
            with self.assertRaises(FormatError):
                load_arm(p)


class SummaryTests(unittest.TestCase):
    def test_exec_events(self):
        events = [
            {"type": "thread.started", "thread_id": "t1"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "first"}},
            {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": -1}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}},
            {"type": "turn.completed", "usage": {"input_tokens": 30, "output_tokens": 4}},
            {"type": "error", "message": "x"},
        ]
        raw = b"".join(json.dumps(e).encode() + b"\n" for e in events) + b"not json\n[1]\n"
        s = codex.summarize(raw)
        self.assertEqual(s["final_message"], "done")
        self.assertEqual(s["thread_usage"], {"input_tokens": 30, "output_tokens": 4})
        self.assertIsNone(s["tokens"])  # counted from the rollouts only
        self.assertEqual((s["threads"], s["errors"]), (1, 1))
        self.assertEqual(s["audit"]["unparseable_lines"], 2)


class AppArmorTests(unittest.TestCase):
    def test_codex_host_problem(self):
        self.assertIsNone(sandbox.codex_host_problem(["name=seccomp,profile=builtin"]))
        why = sandbox.codex_host_problem(["name=apparmor", "name=seccomp,profile=builtin"])
        self.assertIn("AppArmor", why)

    def test_run_refuses_codex_arms_before_starting(self):
        args = argparse.Namespace(
            arm="solo-codex",
            task="starter/hello",
            reps=1,
            keep_raw=False,
            claude_token_file=None,
            codex_home=None,
        )
        with (
            mock.patch.object(sandbox, "security_options", return_value=["name=apparmor"]),
            mock.patch("bench.trial.Trial") as trial,
            mock.patch("sys.stderr"),
        ):
            self.assertEqual(cli.cmd_run(args), 2)
            trial.assert_not_called()


if __name__ == "__main__":
    unittest.main()
