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

    def test_master_is_strict_json_with_an_expiring_access_token(self):
        login = synthetic_login()
        self.assertEqual(codex_auth.problems(login), [])
        self.assertEqual(codex_auth.access_expiry(login), 4102444800)
        dumped = json.dumps(login)
        for bad in (
            dumped.replace('"auth_mode"', '"auth_mode": "apikey", "auth_mode"').encode(),
            dumped.encode().replace(b'"chatgpt"', b'"chat\xffgpt"'),
        ):
            with self.assertRaises(ValueError):
                codex_auth.parse(bad)
        for token in ("opaque", "a.b", "a.b.c.d", "a.e30.c", "a.!!.c"):  # e30 is "{}": no exp
            doc = json.loads(dumped)
            doc["tokens"]["access_token"] = token
            self.assertIn("tokens.access_token has no expiry", codex_auth.problems(doc))
        doc = json.loads(dumped)
        doc["last_refresh"] = "٢٠٢٦-12-10T12:00:00Z"  # digits \d would accept
        self.assertIn("last_refresh missing or malformed", codex_auth.problems(doc))

    def test_a_login_that_could_expire_mid_trial_is_refused(self):
        now = 1_800_000_000
        login = synthetic_login(expires=now + 3600)
        self.assertIsNone(codex_auth.expiry_problem(login, 3600 - 16 * 60, now))
        self.assertIn("codex login", codex_auth.expiry_problem(login, 3600 - 14 * 60, now))
        self.assertIsNotNone(codex_auth.expiry_problem(synthetic_login(expires=now - 1), 0, now))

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

    def test_implementation_lead_example(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"HOME": td}):
            skill = Path(td) / ".codex" / "skills" / "implementation-lead"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text("test")
            arm = load_arm(REPO_ROOT / "examples" / "arms" / "implementation-lead-codex.yaml")
            self.assertEqual((arm.id, arm.runner), ("implementation-lead-codex", "codex"))
            spec = codex.spec(arm, _master(td, synthetic_login()))
            self.assertEqual(spec.env["BENCH_CODEX_MODEL"], "gpt-6.3-astra")
            self.assertEqual(spec.env["BENCH_CODEX_EFFORT"], "medium")
            self.assertIn("skills/implementation-lead", spec.seed_codex)
            self.assertIn("$implementation-lead", arm.invoke)

    def test_super_team_examples(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"HOME": td}):
            home = Path(td)
            skill = "implementation-super-team"
            for path in (
                home / ".codex" / "skills" / skill,
                home / "skills" / skill,
                home / "skills" / "implementation-super-team-codex",
                home / "skills" / "codex-delegate",
            ):
                path.mkdir(parents=True)
                (path / "SKILL.md").write_text("test")
            examples = REPO_ROOT / "examples" / "arms"
            arm = load_arm(examples / "super-team-codex.yaml")
            self.assertEqual((arm.id, arm.runner), ("super-team-codex", "codex"))
            spec = codex.spec(arm, _master(td, synthetic_login()))
            self.assertEqual(spec.env["BENCH_CODEX_MODEL"], "gpt-6.3-astra")
            self.assertEqual(spec.env["BENCH_CODEX_EFFORT"], "medium")
            self.assertIn(f"skills/{skill}", spec.seed_codex)
            self.assertIn("$implementation-super-team", arm.invoke)
            self.assertNotIn("gpt-", arm.invoke)
            self.assertNotIn("effort", arm.invoke)
            hybrid = load_arm(examples / "super-team-claude-codex.yaml")
            self.assertEqual((hybrid.id, hybrid.runner), ("super-team-claude-codex", "claude-code"))
            self.assertTrue(hybrid.uses_codex)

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
            self.assertEqual(list((t.raw / "seed").rglob("auth.json")), [])  # no copy left behind

    def test_codex_runner_needs_a_codex_block(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "a.yaml"
            p.write_text("id: a\nrunner: codex\n")
            with self.assertRaises(FormatError):
                load_arm(p)


class RecordRedactionTests(unittest.TestCase):
    def test_a_secret_shaped_like_json_cannot_break_the_record(self):
        from bench.security.redact import Redactor
        from bench.trial import _redact_fields

        secret = '", "resolved": true, "x": "'
        rec = {"error": f"agent said {secret}", "nested": [{secret: 1}], "resolved": False}
        out, n = _redact_fields(Redactor([secret]), rec)
        self.assertEqual(n, 2)
        self.assertIs(out["resolved"], False)
        self.assertNotIn(secret, json.dumps(out))
        self.assertEqual(out["error"], "agent said [REDACTED:secret]")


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
