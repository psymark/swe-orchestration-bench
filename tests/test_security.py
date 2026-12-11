import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bench import images, sandbox
from bench.errors import BenchError
from bench.paths import REPO_ROOT
from bench.security import profile
from bench.security.redact import Redactor


def _argv():
    return profile.offline_argv(
        name="bench-t-x", image="img", mounts=[], labels={}, allowed_roots=[], command=["true"]
    )


class ProfileTests(unittest.TestCase):
    def test_floor_in_every_builder(self):
        td = Path(tempfile.mkdtemp())
        env = td / "env"
        profile.write_env_file(env, {"BENCH_ROLE": "x"})
        script = td / "proxy.py"
        script.write_text("")
        argvs = [
            _argv(),
            profile.agent_argv(
                name="bench-t-a",
                image="img",
                network="bench-egress-t",
                mounts=[],
                env_file=env,
                seccomp=None,
                labels={},
                allowed_roots=[],
                command=["true"],
            ),
            profile.proxy_argv(
                name="bench-t-p",
                script=script,
                allow=["api.anthropic.com"],
                labels={},
            ),
        ]
        self.assertEqual(argvs[-1][argvs[-1].index("--") + 1], images.base_tag())
        for argv in argvs:
            self.assertIn("--entrypoint", argv[: argv.index("--")])
            for tok in profile.FLOOR:
                self.assertIn(tok, argv)
            self.assertIn(f"{os.getuid()}:{os.getgid()}", argv)
            self.assertNotIn("--privileged", argv)

    def test_weakened_argv_rejected(self):
        good = _argv()
        cases = json.loads((REPO_ROOT / "tasks/security/weakened-argv.json").read_text())
        bad = [[a for a in good if a != "--read-only"]]
        end = good.index("--")
        bad.extend([*good[:end], *extra, *good[end:]] for extra in cases)
        for argv in bad:
            with self.subTest(argv=argv), self.assertRaises(BenchError):
                profile.check_argv(argv, allowed_roots=[Path("/task")])

    def test_mount_csv_injection(self):
        for bad in (",src=/private,consistency=", '"', "\n", "\r"):
            for src, dst in (("/task" + bad, "/repo"), ("/task", "/repo" + bad)):
                with self.subTest(src=src, dst=dst), self.assertRaises(BenchError):
                    profile.Mount("bind", src, dst).flag()

    def test_agent_needs_internal_network_and_codex_profile_only(self):
        td = Path(tempfile.mkdtemp())
        env = td / "env"
        profile.write_env_file(env, {})
        kw = dict(
            name="bench-t-a",
            image="img",
            mounts=[],
            env_file=env,
            labels={},
            allowed_roots=[],
            command=["true"],
        )
        with self.assertRaises(BenchError):
            profile.agent_argv(network="bridge", seccomp=None, **kw)
        with self.assertRaises(BenchError):
            profile.agent_argv(network="bench-egress-t", seccomp=td / "other.json", **kw)

    def test_bind_mount_of_home_refused(self):
        with self.assertRaises(BenchError):
            profile.offline_argv(
                name="bench-t-x",
                image="img",
                mounts=[profile.Mount("bind", str(Path.home()), "/h")],
                labels={},
                allowed_roots=[Path.home()],
                command=["true"],
            )

    def test_env_file(self):
        td = Path(tempfile.mkdtemp())
        p = td / "env"
        profile.write_env_file(p, {"CLAUDE_CODE_OAUTH_TOKEN": "tok", "BENCH_ROLE": "agent"})
        self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
        self.assertEqual(p.read_text(), "BENCH_ROLE=agent\nCLAUDE_CODE_OAUTH_TOKEN=tok\n")
        for env in (
            {"ANTHROPIC_API_KEY": "x"},
            {"OPENAI_API_KEY": "x"},
            {"CODEX_API_KEY": "x"},
            {"HOME": "/x"},
            {"BENCH_ROLE": "a\nANTHROPIC_API_KEY=x"},
        ):
            with self.assertRaises(BenchError, msg=env):
                profile.write_env_file(td / f"e{len(env)}{next(iter(env))}", env)

    def test_codex_profile_is_default_plus_one_rule(self):
        base = json.loads(profile.SECCOMP_DEFAULT.read_bytes())
        codex = json.loads(profile.codex_seccomp_profile())
        self.assertEqual(len(codex["syscalls"]), len(base["syscalls"]) + 1)
        self.assertEqual(
            codex["syscalls"][-1],
            {
                "names": ["clone", "unshare", "mount", "umount2", "pivot_root"],
                "action": "SCMP_ACT_ALLOW",
            },
        )
        self.assertEqual(codex["defaultAction"], base["defaultAction"])


class RedactTests(unittest.TestCase):
    def test_stream_redaction_across_blocks(self):
        secret = "test-only-credential-123"
        r = Redactor([secret])
        data = b"x" * 65530 + secret.encode() + b"\n" + b"sk-proj-" + b"a" * 200000 + b"\nend"
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "source"
            dst = Path(td) / "published"
            dst.mkdir()
            src.write_bytes(data)
            with mock.patch.object(Path, "read_bytes", side_effect=AssertionError):
                self.assertEqual(r.copy_file(src, dst / "out"), 2)
                self.assertFalse(r.scan_tree(dst))
            self.assertEqual((dst / "out").read_bytes(), r.redact(data)[0])

    def test_exact_and_pattern_redaction(self):
        tok = "sk-ant-oat01-" + "Ab3_" * 15
        jwt = "eyJhbGciOi" + "x" * 10 + ".eyJzdWIiOi" + "y" * 10 + "." + "z" * 20
        key = "sk-proj-" + "Q" * 40
        r = Redactor(["my-other-secret-value"])
        data = f"a {tok} b {jwt} c {key} d my-other-secret-value e".encode()
        out, n = r.redact(data)
        self.assertEqual(n, 4)
        for s in (tok, jwt, key, "my-other-secret-value"):
            self.assertNotIn(s.encode(), out)
        self.assertEqual(r.scan(out), [])
        self.assertEqual(r.redact(b"risk-assessment-framework-v2-and-more-words")[1], 0)

    def test_copy_tree_skips_symlinks(self):
        src, dst = Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp()) / "out"
        (src / "a").write_text("token sk-ant-oat01-" + "k" * 30)
        (src / "l").symlink_to("/etc/hostname")
        Redactor().copy_tree(src, dst)
        self.assertFalse((dst / "l").exists())
        self.assertIn("[REDACTED:anthropic]", (dst / "a").read_text())


class NetworkTests(unittest.TestCase):
    def test_refuse_unconfirmed_isolation(self):
        valid = {
            "Options": {sandbox.ISOLATED_GATEWAY: "isolated"},
            "EnableIPv6": False,
            "Internal": True,
        }
        for bad in (
            {"EnableIPv6": True},
            {"EnableIPv6": None},
            {"Internal": False},
            {"Options": {}},
        ):
            with self.subTest(bad=bad), mock.patch.object(sandbox, "docker") as docker:
                docker.return_value.stdout = json.dumps(valid | bad).encode()
                with self.assertRaises(BenchError):
                    sandbox.network_create("bench-egress-test", {}, internal=True)
                self.assertIn("--ipv6=false", docker.call_args_list[0].args)
                self.assertEqual(docker.call_args.args[:2], ("network", "rm"))


if __name__ == "__main__":
    unittest.main()
