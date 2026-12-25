import contextlib
import hashlib
import io
import json
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from bench import cli, fetch
from bench.errors import BenchError, FormatError
from bench.importers import terminal_bench
from bench.paths import REPO_ROOT

FILES = {
    "task.toml": '[task]\nname = "org/small"\n',
    "environment/Dockerfile": "FROM python:3.13-slim\nWORKDIR /app\n",
    "instruction.md": "Write /app/run.py.\n",
    "solution/solve.sh": "cat > run.py << 'EOF'\nx = 1\nEOF\n",
    "tests/test_outputs.py": "def test_x():\n    assert True\n",
}
REV = "a" * 40
IMAGE = "docker.io/org/img@sha256:" + "b" * 64


def pin(path: str, data: bytes) -> dict:
    return {"path": path, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def manifest(**task) -> dict:
    return {
        "datasets": {
            "terminal-bench": {
                "host": "github", "repo": "org/tb", "revision": REV, "licence": "MIT",
            }
        },
        "tasks": [
            {
                "task": "tb/small",
                "dataset": "terminal-bench",
                "directory": "tasks/small",
                "tier": "S",
                "split": "dev",
                "convert": {"grade_timeout_s": 60, "wall_minutes": 5},
                "files": [pin(p, t.encode()) for p, t in FILES.items()],
            }
            | task
        ],
    }  # fmt: skip


class FetchCase(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        (self.root / "tasks").mkdir()
        self.served = {
            f"https://raw.githubusercontent.com/org/tb/{REV}/tasks/small/{p}": t.encode()
            for p, t in FILES.items()
        }
        self.asked = []
        for p in (
            mock.patch.object(fetch, "REPO_ROOT", self.root),
            mock.patch.object(fetch, "_open", self.serve),
            mock.patch.object(fetch.sandbox, "require_engine", return_value="29.0.0"),
            mock.patch.object(fetch.sandbox, "keeps_loaded_digests", return_value=True),
            mock.patch.object(fetch.sandbox, "image_id", return_value="sha256:1"),
            mock.patch.object(fetch.sandbox, "docker", side_effect=AssertionError("docker")),
        ):
            p.start()
            self.addCleanup(p.stop)

    def serve(self, url):
        self.asked.append(url)
        if url not in self.served:
            raise urllib.error.URLError("not found")
        return io.BytesIO(self.served[url])

    def write(self, doc: dict) -> None:
        (self.root / "tasks" / "mini.yaml").write_text(json.dumps(doc))

    def run_cli(self, *argv: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = cli.main(["fetch", "mini", *argv])
        return code, out.getvalue()

    @property
    def task(self) -> Path:
        return self.root / "local" / "tasks" / "tb" / "small"

    def leftovers(self) -> list[str]:
        local = self.root / "local"
        return [p.name for p in local.rglob("*") if p.name.startswith(("fetch-", "."))]


class FetchTests(FetchCase):
    def test_fetches_converts_and_then_leaves_the_task_alone(self):
        self.write(manifest())
        code, out = self.run_cli()
        self.assertEqual(code, 0, out)
        self.assertIn("ready: 1 graded tests", out)
        self.assertIn("/work/repo/run.py", (self.task / "spec.md").read_text())
        self.assertEqual(self.leftovers(), [])
        (self.task / "spec.md").write_text("edited")
        self.asked.clear()
        code, out = self.run_cli()
        self.assertEqual((code, self.asked), (0, []))
        self.assertEqual((self.task / "spec.md").read_text(), "edited")

    def test_kept_source_files_are_not_downloaded_again_unless_they_changed(self):
        self.write(manifest())
        self.run_cli()
        (self.root / "local/sources/tb/small/instruction.md").write_text("Write /app/bad.py.\n")
        fetch.shutil.rmtree(self.task)
        self.asked.clear()
        self.assertEqual(self.run_cli()[0], 0)
        self.assertEqual([u.rsplit("/", 1)[1] for u in self.asked], ["instruction.md"])
        self.assertNotIn("bad.py", (self.task / "spec.md").read_text())

    def test_a_file_that_differs_from_its_pin_is_never_used(self):
        url = next(u for u in self.served if u.endswith("instruction.md"))
        good = self.served[url]
        self.write(manifest())
        for bad in (good[:-1], good + b"x", good[:-1] + b"x"):
            with self.subTest(bad=bad):
                self.served[url] = bad
                code, out = self.run_cli()
                self.assertEqual(code, 1)
                self.assertIn("doesn't match its pinned size and SHA-256", out)
                self.assertFalse(self.task.exists())
                self.assertFalse((self.root / "local/sources/tb/small/instruction.md").exists())
                self.assertEqual(self.leftovers(), [])

    def test_a_failed_download_is_an_error_not_a_traceback(self):
        self.served.clear()
        self.write(manifest())
        code, out = self.run_cli()
        self.assertEqual(code, 1)
        self.assertIn("cannot download", out)
        self.assertIn("0 of 1 task(s) fetched", out)

    def test_the_converted_task_must_be_the_one_listed(self):
        for change in ({"task": "tb/other"}, {"tier": "L"}):
            with self.subTest(change=change):
                self.write(manifest(**change))
                code, out = self.run_cli()
                self.assertEqual(code, 1)
                self.assertIn("isn't the one the manifest lists", out)
                self.assertEqual(list((self.root / "local").glob("tasks/*/*")), [])

    def test_asks_before_a_large_download(self):
        self.write(manifest(image={"pull": IMAGE, "bytes": 2 * 10**9}))
        with mock.patch.object(fetch.sandbox, "image_id", return_value=None):
            for answer in ("", "n", EOFError, RuntimeError("lost sys.stdin")):
                with mock.patch("builtins.input", side_effect=[answer]):
                    code, out = self.run_cli()
                self.assertEqual((code, self.asked), (1, []), answer)
                self.assertIn("nothing downloaded", out)
        with mock.patch("builtins.input", side_effect=AssertionError):
            self.assertEqual(self.run_cli()[0], 0)  # the image is there: a small download

    def test_images_are_pulled_or_loaded_only_when_missing(self):
        archive = b"image archive"
        load = {"load": pin("images/x.tar", archive), "provides": [IMAGE]}
        self.served[f"https://raw.githubusercontent.com/org/tb/{REV}/images/x.tar"] = archive
        for image, command in (({"pull": IMAGE, "bytes": 10}, "pull"), (load, "load")):
            with self.subTest(command):
                self.write(manifest(image=image))
                present, calls = [], []

                def docker(*args, present=present, calls=calls, **kw):
                    calls.append(args)
                    present.append(1)

                with (
                    mock.patch.object(fetch.sandbox, "docker", docker),
                    mock.patch.object(fetch.sandbox, "image_id", lambda ref, p=present: p or None),
                ):
                    code, out = self.run_cli("--yes")
                self.assertEqual(code, 0, out)
                self.assertEqual([c[0] for c in calls], [command])
                fetch.shutil.rmtree(self.task)
        with (
            mock.patch.object(fetch.sandbox, "docker"),
            mock.patch.object(fetch.sandbox, "image_id", return_value=None),
        ):
            code, out = self.run_cli("--yes")
        self.assertEqual(code, 1)
        self.assertIn("Docker has no image", out)

    def test_an_engine_that_drops_digests_is_refused_before_any_download(self):
        self.write(manifest(image={"load": pin("images/x.tar", b"x"), "provides": [IMAGE]}))
        with (
            mock.patch.object(fetch.sandbox, "image_id", return_value=None),
            mock.patch.object(fetch.sandbox, "keeps_loaded_digests", return_value=False),
        ):
            code, out = self.run_cli("--yes")
        self.assertEqual((code, self.asked), (2, []))
        self.assertIn("containerd image store", out)

    def test_docker_never_sees_an_archive_that_differs_from_its_pin(self):
        # setUp makes any docker call an error.
        base = f"https://raw.githubusercontent.com/org/tb/{REV}/"
        self.served |= {base + "t.tar.zst": b"bad", base + "images/x.tar": b"bad"}
        packed = manifest(archive=pin("t.tar.zst", b"new"))
        del packed["tasks"][0]["files"]
        image = {"load": pin("images/x.tar", b"new"), "provides": [IMAGE]}
        for doc in (packed, manifest(image=image)):
            self.write(doc)
            with mock.patch.object(fetch.sandbox, "image_id", return_value=None):
                code, out = self.run_cli("--yes")
            self.assertEqual(code, 1)
            self.assertIn("doesn't match its pinned size and SHA-256", out)

    def test_a_task_that_appears_meanwhile_is_kept(self):
        self.write(manifest())

        def convert(*args, **kw):
            self.task.mkdir(parents=True)
            (self.task / "mine").write_text("x")
            return terminal_bench.convert(*args, **kw)

        with mock.patch.dict(fetch.CONVERTERS, {"terminal-bench": convert}):
            code, out = self.run_cli()
        self.assertEqual(code, 1)
        self.assertIn("added by something else meanwhile", out)
        self.assertEqual([p.name for p in self.task.iterdir()], ["mine"])

    def test_a_task_with_an_image_the_manifest_lacks_is_refused(self):
        def convert(*args, **kw):
            out = terminal_bench.convert(*args, **kw)
            text = (out / "task.yaml").read_text()
            (out / "task.yaml").write_text(text.replace('"image": "base"', f'"image": "{IMAGE}"'))
            return out

        self.write(manifest())
        with mock.patch.dict(fetch.CONVERTERS, {"terminal-bench": convert}):
            code, out = self.run_cli()
        self.assertEqual(code, 1)
        self.assertIn("isn't the one the manifest lists", out)

    def test_ctrl_c_stops_cleanly(self):
        self.write(manifest())
        with mock.patch.object(fetch, "_open", side_effect=KeyboardInterrupt):
            code, out = self.run_cli()
        self.assertEqual((code, self.leftovers()), (130, []))
        self.assertIn("stopped", out)

    def test_choosing_tasks(self):
        self.write(manifest())
        self.assertEqual(self.run_cli("--task", "tb/small")[0], 0)
        code, out = self.run_cli("--task", "tb/nope")
        self.assertEqual(code, 2)
        self.assertIn("tb/small", out)
        for suite in ("nope", "../tasks/mini", "mini\n"):
            with self.assertRaises(BenchError):
                fetch.find_manifest(suite)


class ManifestTests(FetchCase):
    def test_bad_manifests_are_refused(self):
        good = pin("a", b"")
        for change in (
            {"task": "../x"},
            {"task": "tb/../x"},
            {"directory": "../up"},
            {"directory": "/abs"},
            {"dataset": "other"},
            {"files": []},
            {"files": [good | {"path": "../a"}]},
            {"files": [good | {"sha256": "0" * 63}]},
            {"files": [good | {"bytes": -1}]},
            {"files": [good | {"extra": 1}]},
            {"image": {"pull": "org/img:latest", "bytes": 1}},
            {"image": {"pull": "base", "bytes": 1}},
            {"convert": {"grade_timeout_s": 60, "wall_minutes": 5, "package": "x"}},
        ):
            with self.subTest(change=change):
                self.write(manifest(**change))
                with self.assertRaises(BenchError):
                    fetch.load_manifest(self.root / "tasks" / "mini.yaml")
        for key, value in (("revision", "main"), ("repo", "a/b/../c"), ("host", "example.com")):
            doc = manifest()
            doc["datasets"]["terminal-bench"][key] = value
            self.write(doc)
            with self.subTest(key=key), self.assertRaises(FormatError):
                fetch.load_manifest(self.root / "tasks" / "mini.yaml")
        doc = manifest()
        doc["tasks"] *= 2
        self.write(doc)
        with self.assertRaises(FormatError):
            fetch.load_manifest(self.root / "tasks" / "mini.yaml")

    def test_the_starter_manifest_loads(self):
        entries = fetch.load_manifest(REPO_ROOT / "tasks" / "starter.yaml")
        self.assertEqual(len(entries), 6)
        for e in entries:
            fetch._check_url(fetch._url(e, "x"))


class UrlTests(unittest.TestCase):
    def test_only_https_to_the_dataset_hosts(self):
        for ok in ("https://huggingface.co/x", "https://us.aws.cdn.hf.co/x?y=1"):
            self.assertEqual(fetch._check_url(ok), ok)
        for bad in (
            "http://huggingface.co/x",
            "file:///etc/passwd",
            "https://example.com/x",
            "https://evilhf.co/x",
            "https://hf.co.example.com/x",
            "https://user@hf.co/x",
            "https://hf.co:8443/x",
            "https://127.0.0.1/x",
        ):
            with self.subTest(bad), self.assertRaises(BenchError):
                fetch._check_url(bad)
        req = urllib.request.Request("https://huggingface.co/x")
        with self.assertRaises(BenchError):
            fetch._Redirects().redirect_request(req, None, 302, "", {}, "http://hf.co/x")


if __name__ == "__main__":
    unittest.main()
