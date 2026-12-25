import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bench import cli, codex_auth, doctor, sandbox
from bench.arm import load_arm
from bench.errors import BenchError, FormatError, UnsafePathError
from bench.paths import REPO_ROOT
from bench.runners import claude_code
from bench.security import profile
from bench.selftest import synthetic_login


def run_cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(list(argv))
    return code, out.getvalue(), err.getvalue()


class ArmNewTests(unittest.TestCase):
    def setUp(self):
        self.td = Path(tempfile.mkdtemp()).resolve()
        self.home = self.td / "home"
        self.skill = self.home / "code" / "my-skill"
        self.skill.mkdir(parents=True)
        (self.skill / "SKILL.md").write_text("---\nname: my-skill\n---\n")
        self.root = self.td / "bench"
        (self.root / "arms").mkdir(parents=True)
        for name in ("solo-claude", "solo-codex"):
            text = (REPO_ROOT / "arms" / f"{name}.yaml").read_text()
            (self.root / "arms" / f"{name}.yaml").write_text(text)
        for target in ("bench.arm_new.REPO_ROOT", "bench.arm.REPO_ROOT"):
            self.patch(mock.patch(target, self.root))
        self.patch(mock.patch.dict("os.environ", {"HOME": str(self.home)}))

    def patch(self, p):
        p.start()
        self.addCleanup(p.stop)

    def dest(self, arm_id: str) -> Path:
        return self.root / "local" / "arms" / f"{arm_id}.yaml"

    def test_writes_an_arm_that_differs_from_its_baseline_only_in_the_workflow(self):
        for runner, baseline in (("claude-code", "solo-claude"), ("codex", "solo-codex")):
            with self.subTest(runner):
                arm_id = f"mine-{runner}"
                code, out, err = run_cli(
                    "arm", "new", arm_id, "--skill", str(self.skill), "--runner", runner
                )
                self.assertEqual((code, err), (0, ""))
                self.assertIn(str(self.dest(arm_id)), out)
                arm = load_arm(self.dest(arm_id))
                solo = load_arm(self.root / "arms" / f"{baseline}.yaml")
                self.assertEqual((arm.id, arm.runner), (arm_id, runner))
                self.assertEqual((arm.claude, arm.codex), (solo.claude, solo.codex))
                self.assertEqual(arm.install.skills, (self.skill,))
                self.assertIn("my-skill", arm.invoke)
                self.assertNotIn(str(self.home), self.dest(arm_id).read_text())

    def test_a_linked_skill_is_written_as_its_real_directory(self):
        link = self.home / ".claude" / "skills" / "my-skill"
        link.parent.mkdir(parents=True)
        link.symlink_to(self.skill)
        self.assertEqual(run_cli("arm", "new", "mine", "--skill", str(link))[0], 0)
        self.assertEqual(load_arm(self.dest("mine")).install.skills, (self.skill,))

    def test_awkward_directory_names_survive_the_yaml(self):
        odd = self.home / "a: b # 'c' \"d\" ü😀"
        self.skill.rename(odd)
        self.assertEqual(run_cli("arm", "new", "1.0", "--skill", str(odd))[0], 0)
        arm = load_arm(self.dest("1.0"))
        self.assertEqual((arm.id, arm.install.skills), ("1.0", (odd,)))

    def test_never_overwrites_and_never_shadows_a_built_in_arm(self):
        self.assertEqual(run_cli("arm", "new", "mine", "--skill", str(self.skill))[0], 0)
        self.dest("mine").write_text("edited")
        code, _, err = run_cli("arm", "new", "mine", "--skill", str(self.skill))
        self.assertEqual((code, self.dest("mine").read_text()), (2, "edited"))
        self.assertIn("already exists", err)
        self.assertEqual(run_cli("arm", "new", "solo-claude", "--skill", str(self.skill))[0], 2)
        self.assertFalse(self.dest("solo-claude").exists())

    def test_refusals_leave_no_file(self):
        from bench.arm_new import create

        (self.home / ".ssh").mkdir()
        (self.home / ".ssh" / "SKILL.md").write_text("x")
        (self.home / "empty").mkdir()
        leaky = self.home / "leaky"
        leaky.mkdir()
        (leaky / "SKILL.md").write_text("x")
        (leaky / "key").symlink_to(self.home / ".ssh")
        loop = self.home / "loop"
        loop.symlink_to(loop)
        for arm_id, skill, error in (
            ("../up", self.skill, FormatError),
            ("mine\n", self.skill, FormatError),
            ("mine", self.home / "empty", FormatError),
            ("mine", self.home / "missing", FormatError),
            ("mine", self.home / ".ssh", UnsafePathError),
            ("mine", self.home, UnsafePathError),
            ("mine", Path("~no-such-user/x"), BenchError),
            ("mine", loop, BenchError),
            ("mine", leaky, UnsafePathError),  # found only when the new file is loaded
        ):
            with self.subTest(arm_id=arm_id, skill=skill.name), self.assertRaises(error):
                create(arm_id, skill)
        self.assertEqual(list((self.root / "local").rglob("*.yaml")), [])


NOW = 1_800_000_000


class DoctorTests(unittest.TestCase):
    """Every check against synthetic logins and a stubbed Docker."""

    def setUp(self):
        self.td = Path(tempfile.mkdtemp())
        self.token = self.td / "claude-oauth-token"
        self.auth = self.td / "auth.json"
        for p in (
            mock.patch.object(claude_code, "TOKEN_FILE", self.token),
            mock.patch.object(codex_auth, "MASTER", self.auth),
            mock.patch.object(doctor.time, "time", return_value=NOW),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.host = {
            "require_engine": profile.SECCOMP_DEFAULT_ENGINE,
            "engine_version": profile.SECCOMP_DEFAULT_ENGINE,
            "image_id": "sha256:1",
            "codex_host_problem": None,
            "host_claude_status": {"authMethod": "claude.ai", "subscriptionType": "max"},
        }

    def write(self, path: Path, data: bytes, mode: int = 0o600) -> None:
        path.write_bytes(data)
        path.chmod(mode)

    def claude_login(self, **kw) -> None:
        self.write(self.token, claude_code.TOKEN_PREFIX.encode() + b"SECRETVALUE\n", **kw)

    def codex_login(self, exp: int) -> None:
        self.write(self.auth, json.dumps(synthetic_login(expires=exp)).encode())

    def doctor(self, **host) -> tuple[int, str]:
        stubs = {}
        for name, value in (self.host | host).items():
            effect = {"side_effect": value} if isinstance(value, Exception) else {}
            stubs[name] = mock.Mock(return_value=value, **effect)
        with mock.patch.multiple(sandbox, **stubs):
            code, out, err = run_cli("doctor")
        self.assertEqual(err, "")
        self.assertNotIn("SECRETVALUE", out)
        return code, out

    def test_everything_set_up(self):
        self.claude_login()
        self.codex_login(NOW + 9 * 86400)
        code, out = self.doctor()
        self.assertEqual(code, 0)
        self.assertIn("ready to run Claude and Codex arms", out)
        self.assertIn("max plan", out)
        self.assertIn("Claude extra usage and ChatGPT credits", out)
        self.assertNotIn("warn", out)

    def test_one_login_is_enough(self):
        self.claude_login()
        code, out = self.doctor()
        self.assertEqual(code, 0)
        self.assertIn("ready to run Claude arms", out)
        self.assertIn("codex login --device-auth", out)
        self.assertNotIn("ChatGPT credits", out)

    def test_no_login_says_how_to_make_both(self):
        code, out = self.doctor(host_claude_status=None)
        self.assertEqual(code, 1)
        self.assertIn("claude setup-token", out)
        self.assertIn("codex login --device-auth", out)

    def test_docker_problems_are_not_ready_and_hide_no_login_problem(self):
        self.claude_login()
        code, out = self.doctor(require_engine=BenchError("docker not found"))
        self.assertEqual(code, 1)
        self.assertIn("docker not found", out)
        self.assertNotIn("image build", out)
        self.assertIn("Claude token present", out)
        code, out = self.doctor(image_id=None)
        self.assertEqual(code, 1)
        self.assertIn("python3 -m bench image build", out)

    def test_refused_claude_tokens(self):
        for data, mode in (
            (claude_code.TOKEN_PREFIX.encode() + b"SECRETVALUE", 0o644),
            (b"sk-ant-api03-SECRETVALUE", 0o600),
            (b"\xffSECRETVALUE", 0o600),
        ):
            with self.subTest(data=data, mode=mode):
                self.write(self.token, data, mode)
                code, out = self.doctor()
                self.assertEqual(code, 1)
                self.assertIn("Claude token refused", out)

    def test_login_paths_that_cannot_be_read(self):
        def directory(path):
            path.mkdir()

        def dangling(path):
            path.symlink_to(self.td / "missing")

        for make in (directory, dangling):
            with self.subTest(make.__name__):
                make(self.token)
                make(self.auth)
                code, out = self.doctor()
                self.assertEqual(code, 1)
                self.assertIn("Claude token refused", out)
                self.assertIn("Codex bench login refused", out)
                for p in (self.token, self.auth):
                    p.unlink() if p.is_symlink() else p.rmdir()
        with mock.patch.object(Path, "exists", side_effect=PermissionError):
            code, out = self.doctor()
        self.assertEqual((code, out.count("cannot read")), (1, 2))

    def test_the_token_steps_leave_a_private_file(self):
        secrets = self.td / "local" / "secrets"
        secrets.mkdir(parents=True)
        self.write(secrets / "claude-oauth-token", b"old", 0o644)
        for step in doctor.CLAUDE_STEPS:
            if step.startswith("  ("):
                subprocess.run(["/bin/sh", "-c", step], cwd=self.td, input=b"new", check=True)
        token = secrets / "claude-oauth-token"
        self.assertEqual((token.read_bytes(), token.stat().st_mode & 0o777), (b"new", 0o600))

    def test_codex_login_expiry(self):
        for left, code, text in (
            (-1, 1, "expired at"),
            (300, 1, "too soon for any trial"),
            (3600, 0, "too soon for a four-hour trial"),
            (10**18, 1, "login refused"),
            (86400, 0, "valid until"),
        ):
            with self.subTest(left=left):
                self.codex_login(NOW + left)
                got, out = self.doctor()
                self.assertEqual(got, code)
                self.assertIn(text, out)

    def test_codex_host(self):
        self.codex_login(NOW + 86400)
        code, out = self.doctor(codex_host_problem="AppArmor blocks it")
        self.assertEqual(code, 1)
        self.assertIn("AppArmor blocks it", out)
        self.auth.unlink()  # said before the user makes a login that can't be used here
        self.assertIn("AppArmor blocks it", self.doctor(codex_host_problem="AppArmor blocks it")[1])
        self.codex_login(NOW + 86400)
        code, out = self.doctor(engine_version="99.0.0")
        self.assertEqual(code, 0)
        self.assertIn("99.0.0", out)

    def test_host_plan_is_shown_only_if_it_looks_like_one(self):
        self.claude_login()
        for status in (
            {"authMethod": "claude.ai", "subscriptionType": "\x1b[2Jmax"},
            {"authMethod": "api_key", "subscriptionType": "max"},
            {"authMethod": "claude.ai"},
        ):
            with self.subTest(status=status):
                _, out = self.doctor(host_claude_status=status)
                self.assertIn("isn't on a subscription login", out)
                self.assertNotIn("\x1b", out)


class HostClaudeStatusTests(unittest.TestCase):
    def status(self, stdout: bytes):
        cp = subprocess.CompletedProcess([], 0, stdout=stdout, stderr=b"")
        with (
            mock.patch.object(sandbox.shutil, "which", return_value="/opt/claude"),
            mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": "SECRETVALUE"}),
            mock.patch.object(sandbox.subprocess, "run", return_value=cp) as run,
        ):
            return sandbox.host_claude_status(), run

    def test_runs_only_the_status_command_without_the_shells_keys(self):
        doc, run = self.status(b'{"loggedIn": true, "authMethod": "claude.ai"}')
        self.assertEqual(doc["authMethod"], "claude.ai")
        self.assertEqual(run.call_args.args[0], ["/opt/claude", "auth", "status", "--json"])
        self.assertLessEqual(
            set(run.call_args.kwargs["env"]),
            {"PATH", "HOME", "LANG", "CLAUDE_CONFIG_DIR", "DISABLE_AUTOUPDATER"}
            | {"CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"},
        )
        self.assertEqual(run.call_args.kwargs["cwd"], "/")

    def test_no_usable_answer_is_none(self):
        for stdout in (b"", b"[]", b'{"loggedIn": false}', b"\xff"):
            with self.subTest(stdout=stdout):
                self.assertIsNone(self.status(stdout)[0])
        for error in (OSError("bad interpreter"), subprocess.TimeoutExpired("claude", 30)):
            with (
                self.subTest(error=error),
                mock.patch.object(sandbox.shutil, "which", return_value="/opt/claude"),
                mock.patch.object(sandbox.subprocess, "run", side_effect=error),
            ):
                self.assertIsNone(sandbox.host_claude_status())
        with mock.patch.object(sandbox.shutil, "which", return_value=None):
            self.assertIsNone(sandbox.host_claude_status())


if __name__ == "__main__":
    unittest.main()
