import argparse
import hashlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bench import cli
from bench.arm import check_install_source, load_arm
from bench.data import Fields
from bench.errors import FormatError, UnsafePathError
from bench.paths import REPO_ROOT, safe_join, tree_sha256
from bench.task import load_task


class PathTests(unittest.TestCase):
    def setUp(self):
        self.td = Path(tempfile.mkdtemp())

    def test_safe_join_rejects_escapes(self):
        for bad in ("/etc/passwd", "../x", "a/../../x", "", "a\x00b"):
            with self.assertRaises(UnsafePathError, msg=bad):
                safe_join(self.td, bad)
        (self.td / "link").symlink_to("/etc")
        with self.assertRaises(UnsafePathError):
            safe_join(self.td, "link/passwd")
        self.assertEqual(safe_join(self.td, "a/b"), self.td.resolve() / "a" / "b")

    def test_tree_hash_is_stable_and_refuses_symlinks(self):
        (self.td / "a.txt").write_text("x")
        h1 = tree_sha256(self.td)
        self.assertEqual(h1, tree_sha256(self.td))
        (self.td / "a.txt").chmod(0o755)
        self.assertNotEqual(h1, tree_sha256(self.td))
        (self.td / "l").symlink_to("a.txt")
        with self.assertRaises(UnsafePathError):
            tree_sha256(self.td)

    def test_hash_streams_large_files_without_changing_the_digest(self):
        data = b"abc" * (1 << 20)
        f = self.td / "src"
        f.write_bytes(data)
        expected = hashlib.sha256(b"\0\0\0\x03src-" + len(data).to_bytes(8, "big") + data)
        reads = []
        real_open = Path.open

        def bounded_open(path, *args, **kwargs):
            file = real_open(path, *args, **kwargs)
            read = file.read

            def read_chunk(size=-1):
                self.assertGreater(size, 0)
                reads.append(size)
                return read(size)

            file.read = read_chunk
            return file

        with mock.patch.object(Path, "open", bounded_open):
            self.assertEqual(tree_sha256(self.td), expected.hexdigest())
        self.assertGreater(len(reads), 1)


class FieldsTests(unittest.TestCase):
    def test_required_nulls_and_non_string_keys_are_format_errors(self):
        for accessor in ("str", "int", "num", "str_list", "sub"):
            with self.subTest(accessor=accessor), self.assertRaises(FormatError):
                getattr(Fields("field", {"value": None}), accessor)("value")
        with self.assertRaises(FormatError):
            Fields("field", {1: "value", "text": "value"})

    def test_unknown_and_mistyped_fields(self):
        f = Fields("x", {"a": 1, "zzz": 2})
        self.assertEqual(f.int("a"), 1)
        with self.assertRaises(FormatError):
            f.done()
        with self.assertRaises(FormatError):
            Fields("x", {"a": True}).int("a")
        with self.assertRaises(FormatError):
            Fields("x", {"a": [1]}).str_list("a")


class ArmTests(unittest.TestCase):
    def setUp(self):
        self.td = Path(tempfile.mkdtemp())
        (self.td / "skill").mkdir()
        (self.td / "skill" / "SKILL.md").write_text("---\nname: s\n---\n")

    def write(self, text: str) -> Path:
        p = self.td / "arm.yaml"
        p.write_text(text)
        return p

    def test_valid_arm(self):
        arm = load_arm(
            self.write(
                "id: a1\nrunner: claude-code\nclaude: {model: claude-opus-5-5, effort: high}\n"
                "install: {skills: [skill]}\ninvoke: Use it.\n"
            )
        )
        self.assertEqual(arm.install.skills[0].name, "skill")
        self.assertFalse(arm.uses_codex)
        self.assertEqual(len(arm.install_hash()), 64)

    def test_codex_block_marks_codex_arm(self):
        arm = load_arm(
            self.write(
                "id: a2\nrunner: claude-code\nclaude: {model: m}\ncodex: {model: gpt-6.2-sol}\n"
            )
        )
        self.assertTrue(arm.uses_codex)

    def test_effort_says_when_the_arm_file_sets_none(self):
        head = "id: a\nrunner: claude-code\n"
        for blocks, want in (
            ("claude: {model: m, effort: high}\n", {"claude": "high"}),
            ("claude: {model: m}\n", {"claude": None}),
            (
                "claude: {model: m, effort: max}\ncodex: {model: m}\n",
                {"claude": "max", "codex": None},
            ),
        ):
            with self.subTest(blocks=blocks):
                self.assertEqual(load_arm(self.write(head + blocks)).effort, want)
        noop = load_arm(REPO_ROOT / "tasks" / "security" / "arms" / "fake-noop.yaml")
        self.assertEqual(noop.effort, {})

    def test_file_hash_covers_the_bytes_that_were_parsed(self):
        text = "id: a\nrunner: claude-code\nclaude: {model: m}\n"
        path = self.write(text)
        self.assertEqual(load_arm(path).file_sha256, hashlib.sha256(text.encode()).hexdigest())
        self.write(text + "# only a comment\n")
        self.assertNotEqual(load_arm(path).file_sha256, hashlib.sha256(text.encode()).hexdigest())
        # An edit during loading: whichever version was parsed is the one the hash names.
        first = text.replace("id: a", "id: first").encode()
        with mock.patch("bench.data._read_bytes", side_effect=[first, b"id: second\n"]):
            arm = load_arm(path)
        self.assertEqual((arm.id, arm.file_sha256), ("first", hashlib.sha256(first).hexdigest()))

    def test_rejections(self):
        for text in (
            "id: a\nrunner: nope\n",
            "id: A!\nrunner: fake\n",
            "id: a\nrunner: claude-code\n",  # no model
            "id: a\nrunner: claude-code\nclaude: {model: m, effort: huge}\n",
            "id: a\nrunner: claude-code\nclaude: {model: m}\nextra: 1\n",
            "id: a\nrunner: claude-code\nclaude: {model: m}\ninstall: {skills: [nope]}\n",
        ):
            with self.assertRaises(FormatError, msg=text):
                load_arm(self.write(text))

    def test_symlinked_skill_content_refused(self):
        (self.td / "skill" / "leak").symlink_to("/etc/hostname")
        with self.assertRaises(UnsafePathError):
            load_arm(
                self.write(
                    "id: a\nrunner: claude-code\nclaude: {model: m}\ninstall: {skills: [skill]}\n"
                )
            )

    def test_secret_locations_refused(self):
        home = self.td / "home"
        for rel in (".ssh", ".aws/creds", ".claude", ".codex/auth", ".config/gcloud/x"):
            (home / rel).mkdir(parents=True, exist_ok=True)
            with self.assertRaises(UnsafePathError, msg=rel):
                check_install_source(home / rel, home=home)
        for p in (home, Path("/"), home.parent):
            with self.assertRaises(UnsafePathError):
                check_install_source(p, home=home)
        (home / ".claude" / "skills" / "mine").mkdir(parents=True)
        check_install_source(home / ".claude" / "skills" / "mine", home=home)
        with self.assertRaises(UnsafePathError):
            check_install_source(REPO_ROOT / "local" / "secrets" / "x", home=home)
        for parent in (REPO_ROOT / "local", home / ".config", home / ".local/share"):
            with self.subTest(parent=parent), self.assertRaises(UnsafePathError):
                check_install_source(parent, home=home)

    def test_install_ancestor_refused_before_walking_private_subtree(self):
        with mock.patch("bench.arm.REPO_ROOT", self.td):
            root = self.td / "local"
            (root / "secrets").mkdir(parents=True)
            (root / "SKILL.md").write_text("example")
            (root / "secrets" / "fake.yaml").write_text("actions: []")
            with mock.patch("bench.arm.tree_size", side_effect=AssertionError):
                for config in (
                    "runner: claude-code\nclaude: {model: m}\ninstall: {skills: [local]}",
                    "runner: fake\nfake: {script: local/secrets/fake.yaml}",
                ):
                    with self.assertRaises(UnsafePathError):
                        load_arm(self.write("id: test\n" + config))


class HelpTests(unittest.TestCase):
    def test_every_help_screen_renders(self):
        # argparse %-formats help text only when it prints it, so a stray "%" hides until then.
        parsers = [cli.build_parser()]
        seen = []
        while parsers:
            parser = parsers.pop()
            seen.append(parser.prog)
            with self.subTest(parser.prog):
                self.assertIn("usage: " + parser.prog, parser.format_help())
            for action in parser._actions:
                if isinstance(action, argparse._SubParsersAction):
                    parsers.extend(action.choices.values())
        self.assertIn("bench run", seen)
        self.assertIn("bench task validate", seen)


class TaskTests(unittest.TestCase):
    def test_null_required_limit_has_clean_cli_error(self):
        root = self.copy_hello()
        task = root / "task.yaml"
        task.write_text(task.read_text().replace("wall_minutes: 15", "wall_minutes: null"))
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual(cli.main(["task", "check", str(root)]), 2)
        self.assertIn("limits.wall_minutes", err.getvalue())

    def copy_hello(self) -> Path:
        import shutil

        dst = Path(tempfile.mkdtemp()) / "suite" / "hello"
        shutil.copytree(REPO_ROOT / "tasks" / "starter" / "hello", dst)
        return dst

    def test_hello_loads(self):
        t = load_task(REPO_ROOT / "tasks" / "starter" / "hello")
        self.assertEqual(t.ref, "starter/hello")
        self.assertEqual(t.protected_paths, ("tests",))

    def test_task_file_and_hidden_tests_are_hashed_apart_from_the_base(self):
        root = self.copy_hello()
        before = load_task(root)
        data = (root / "task.yaml").read_bytes()
        self.assertEqual(before.file_sha256, hashlib.sha256(data).hexdigest())
        self.assertEqual(before.hidden_sha256, tree_sha256(root / "hidden"))
        (root / "hidden" / "extra.py").write_text("assert True\n")
        after = load_task(root)
        self.assertNotEqual(after.hidden_sha256, before.hidden_sha256)
        self.assertEqual(
            (after.file_sha256, after.base_sha256), (before.file_sha256, before.base_sha256)
        )
        spec = (root / "spec.md").read_bytes()
        self.assertEqual(before.spec_sha256, hashlib.sha256(spec).hexdigest())
        (root / "spec.md").write_bytes(b"One.\r\nTwo.\n")
        changed = load_task(root)
        self.assertEqual(changed.spec, "One.\nTwo.\n")
        self.assertEqual(changed.spec_sha256, hashlib.sha256(b"One.\r\nTwo.\n").hexdigest())
        (root / "spec.md").write_bytes(spec)
        edited = data.replace(b"wall_minutes: 15", b"wall_minutes: 16")
        with mock.patch("bench.data._read_bytes", side_effect=[edited, data]):
            t = load_task(root)
        self.assertEqual((t.wall_minutes, t.file_sha256), (16, hashlib.sha256(edited).hexdigest()))

    def test_hash_mismatch_refused(self):
        root = self.copy_hello()
        (root / "repo" / "hello.py").write_text("changed")
        with self.assertRaises(FormatError):
            load_task(root)
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual(cli.main(["task", "check", str(root)]), 2)
        self.assertIn(tree_sha256(root / "repo"), err.getvalue())

    def test_task_links_are_refused_before_hashing_or_printing(self):
        for name, target in (
            ("repo", "hidden"),
            ("hidden", "repo"),
            ("repo", "../outside"),
            ("task.yaml", "original"),
            ("spec.md", "hidden/run_hidden.py"),
        ):
            root = self.copy_hello()
            (root.parent / "outside").mkdir()
            (root / name).rename(root / "original")
            (root / name).symlink_to(target)
            with (
                self.subTest(name=name, target=target),
                mock.patch("bench.task.tree_sha256", side_effect=AssertionError),
                mock.patch("sys.stdout", new_callable=io.StringIO) as out,
                mock.patch("sys.stderr", new_callable=io.StringIO),
            ):
                with self.assertRaises(UnsafePathError):
                    load_task(root, verify_hash=False)
                self.assertEqual(cli.main(["task", "check", str(root)]), 2)
                self.assertEqual(out.getvalue(), "")
            if name == "repo":
                with self.assertRaises(UnsafePathError):
                    tree_sha256(root / name)

    def test_bad_fields_refused(self):
        cases = {
            "image: base": "image: python:3.12",  # a moving tag
            "protected_paths: [tests/]": "protected_paths: [../x]",
            "tier: S": "tier: XXL",
            "timeout_s: 60": "timeout_s: 0",
        }
        for old, new in cases.items():
            root = self.copy_hello()
            y = root / "task.yaml"
            y.write_text(y.read_text().replace(old, new))
            with self.assertRaises((FormatError, UnsafePathError), msg=new):
                load_task(root)

    def test_symlink_in_hidden_refused(self):
        root = self.copy_hello()
        os.symlink("/etc/passwd", root / "hidden" / "x")
        with self.assertRaises(UnsafePathError):
            load_task(root)


if __name__ == "__main__":
    unittest.main()
