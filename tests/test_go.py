"""Go tasks: the RoadmapBench conversion, the derived image and the grade runner (DESIGN §3.3.3).

Go itself isn't needed here: a stub stands in for it. `bench selftest --only go` runs the real one.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bench import grade, images
from bench.errors import BenchError
from bench.importers import roadmapbench
from bench.paths import REPO_ROOT, tree_sha256
from bench.task import load_task

RUNNER = REPO_ROOT / "bench" / "importers" / "roadmap_run_go_tests.py"
IMAGE = "docker.io/org/roadmapbench-lib-2.0-roadmap@sha256:" + "d" * 64
IMAGE_ENV = ("PATH=/go/bin:/usr/local/go/bin:/usr/local/sbin:/usr/bin:/bin", "GOPATH=/go")
TEST_SH = """#!/bin/bash
export PATH=/go/bin
go get github.com/stretchr/testify@v1.11.1 2>/dev/null
rm -f ./*_test.go
cp /tests/test_01_core_test.go ./
go test . -run "^TestPhase1" -v -count=1
cp /tests/test_02_sub_test.go ./sub/pkg/
go test ./sub/pkg/ -run "^TestPhase2" -v
"""
CORE = """package lib

import (
	"testing"

	"github.com/stretchr/testify/require"
)

func TestPhase1_A(t *testing.T) {
	require.True(t, true)
}

func TestPhase1_B(t *testing.T) {
}
"""
SUB = """package pkg

import (
	"testing"

	lib "example.com/org/lib/v2"
)

func TestPhase2_A(t *testing.T) {
	_ = lib.X
}
"""


def source(**change: str) -> Path:
    src = Path(tempfile.mkdtemp()) / "lib-2.0-roadmap"
    for rel, text in {
        "task.toml": '[metadata]\nname = "lib-2.0-roadmap"\n'
        '[environment]\ndocker_image = "org/roadmapbench-lib-2.0-roadmap"\n',
        "instruction.md": "# Roadmap\n\nThe module is example.com/org/lib/v2.\n",
        "tests/test.sh": TEST_SH,
        "tests/test_01_core_test.go": CORE,
        "tests/test_02_sub_test.go": SUB,
        "solution/changes.patch": "",
        **change,
    }.items():
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).write_text(text)
    return src


def convert(src: Path, env: tuple[str, ...] = IMAGE_ENV, **kw) -> Path:
    def tree(image, d):
        (d / "go.mod").write_text("module example.com/org/lib\n\ngo 1.20\n")

    kw = {"suite": "roadmap", "grade_timeout_s": 600, "file_timeout_s": 90, "wall_minutes": 60,
          "dest_root": Path(tempfile.mkdtemp()), "image": IMAGE, **kw}  # fmt: skip
    with (
        mock.patch.object(roadmapbench, "_base_tree", tree),
        mock.patch.object(roadmapbench, "_image_env", return_value=list(env)),
    ):
        return roadmapbench.convert(src, **kw)


class ConversionTests(unittest.TestCase):
    def test_each_test_function_is_graded(self):
        dest = convert(source())
        t = load_task(dest)
        self.assertEqual(t.language, "go")
        self.assertEqual(t.env_path, ("/go/bin", "/usr/local/go/bin"))
        core, sub = "test_01_core_test.go::", "test_02_sub_test.go::"
        want = {
            "target-01": (core + "TestPhase1_A", core + "TestPhase1_B"),
            "target-02": (sub + "TestPhase2_A",),
        }
        self.assertEqual(dict(t.grade.features), want)
        self.assertEqual(t.grade.fail_to_pass, want["target-01"] + want["target-02"])
        cfg = json.loads((dest / "hidden" / "run_tests.json").read_text())
        targets = [
            {"file": "test_01_core_test.go", "dir": ".", "package": "lib",
             "tests": ["TestPhase1_A", "TestPhase1_B"]},
            {"file": "test_02_sub_test.go", "dir": "sub/pkg", "package": "pkg",
             "tests": ["TestPhase2_A"]},
        ]  # fmt: skip
        self.assertEqual(
            cfg,
            {
                "gopath": "/go",
                "module": "example.com/org/lib/v2",
                "modules": ["github.com/stretchr/testify@v1.11.1"],
                "support": ["github.com/stretchr/testify/require"],
                "targets": targets,
                "file_timeout_s": 90,
            },
        )
        self.assertEqual((dest / "hidden" / "run_tests.py").read_bytes(), RUNNER.read_bytes())
        self.assertFalse((dest / "hidden" / "pytest.ini").exists())

    def test_what_the_converter_does_not_understand_is_refused(self):
        sh, core, sub = "tests/test.sh", "tests/test_01_core_test.go", "tests/test_02_sub_test.go"
        for change, why in (
            ({"tests/test_03_more.py": ""}, "one language"),
            ({sh: TEST_SH.replace("go ./sub/pkg/\n", "go /etc/\n")}, "doesn't copy"),
            ({sh: TEST_SH.replace("go ./sub/pkg/\n", "go ./sub/x.go\n")}, "doesn't copy"),
            ({sh: TEST_SH.replace("./sub/pkg/", "./../out/")}, "must not contain '..'"),
            ({sh: TEST_SH.replace("@v1.11.1", "@latest")}, "without a plain version"),
            ({sh: TEST_SH.replace("^TestPhase2", "^TestPhase3")}, "doesn't run all of its tests"),
            ({core: CORE.replace("TestPhase1_B(t *testing.T)", "TestMain(m *testing.M)")},
             "TestMain"),
            ({core: CORE.replace("TestPhase1_B", "TestPhase1_A")}, "distinct test functions"),
            ({core: CORE.replace("import (", 'import "os"\n\nimport (')}, "one plain import block"),
            ({sub: SUB.replace("lib/v2", "lib/v3")}, "which the spec doesn't name"),
        ):  # fmt: skip
            with self.subTest(why=why), self.assertRaises(BenchError) as e:
                convert(source(**change))
            self.assertIn(why, str(e.exception))
        with self.assertRaisesRegex(BenchError, "--package"):
            convert(source(), package="lib")
        for env in (
            ("PATH=/usr/local/go/bin",),
            ("PATH=/usr/bin", "GOPATH=/go"),
            ("PATH=/usr/local/go/bin:/a b", "GOPATH=/go"),
        ):
            with self.assertRaises(BenchError, msg=env):
                convert(source(), env=env)

    def test_the_benchs_additions_end_the_spec(self):
        specs = Path(tempfile.mkdtemp())
        (specs / "lib-2.0.md").write_text("## Additions\n\nUse example.com/org/lib/v2.\n")
        src = source(**{"instruction.md": "# Roadmap\n"})
        with self.assertRaisesRegex(BenchError, "the spec doesn't name"):
            convert(src)
        with mock.patch.object(roadmapbench, "SPECS", specs):
            dest = convert(src)
        self.assertEqual(
            (dest / "spec.md").read_text(),
            "# Roadmap\n\n## Additions\n\nUse example.com/org/lib/v2.\n",
        )
        self.assertIn("roadmap_specs/lib-2.0.md", (dest / "task.yaml").read_text())

    def test_python_path_is_for_python_tasks(self):
        dest = convert(source())
        (dest / "repo" / "src").mkdir()
        (dest / "repo" / "src" / "x.go").write_text("package src\n")
        doc = json.loads("\n".join(
            x for x in (dest / "task.yaml").read_text().splitlines() if not x.startswith("#")
        ))  # fmt: skip
        doc |= {"python_path": ["src"], "base_sha256": tree_sha256(dest / "repo")}
        (dest / "task.yaml").write_text(json.dumps(doc))
        with self.assertRaisesRegex(BenchError, "python_path is for Python tasks"):
            load_task(dest)
        (dest / "task.yaml").write_text(json.dumps(doc | {"language": "python"}))
        self.assertEqual(load_task(dest).python_path, ("src",))


class DerivedImageTests(unittest.TestCase):
    def _text(self, *args) -> str:
        env = json.dumps(["PATH=/usr/bin:/bin", "HOME=/work/home"]).encode()
        with (
            mock.patch.object(images.sandbox, "image_id", return_value="sha256:x"),
            mock.patch.object(images.sandbox, "image_has", return_value=False),
            mock.patch.object(images.sandbox, "docker", return_value=mock.Mock(stdout=env)),
        ):
            return images._derived_dockerfile("reg/img@sha256:" + "a" * 64, *args)

    def test_go_builds_offline_from_the_image_and_on_the_trial_volume(self):
        text = self._text(("/usr/local/go/bin",), (".",), "go")
        env = dict(x[4:].split("=", 1) for x in text.splitlines() if x.startswith("ENV "))
        env = {k: json.loads(v) for k, v in env.items()}
        self.assertEqual(env["GOPROXY"], "file:///go/pkg/mod/cache/download")
        self.assertEqual((env["GOSUMDB"], env["GOTOOLCHAIN"]), ("off", "local"))
        # /tmp is mounted noexec, and Codex lets commands write only to the repo, /tmp and TMPDIR.
        self.assertTrue(env["TMPDIR"].startswith("/work/"))
        self.assertTrue(env["GOCACHE"].startswith(env["TMPDIR"] + "/"))
        self.assertNotIn("PYTHONPATH", env)

    def test_a_python_tasks_image_is_unchanged(self):
        # The text decides the derived image's tag, so this keeps every existing one.
        default = self._text(("/opt/venv/bin",))
        self.assertEqual(default, self._text(("/opt/venv/bin",), (".",), "python"))
        self.assertEqual(
            [x for x in default.splitlines() if x.startswith("ENV ")],
            [
                'ENV HOME="/work/home"',
                'ENV PATH="/opt/claude:/opt/codex/bin:/opt/venv/bin:/usr/bin:/bin"',
                'ENV PYTHONPATH="/work/repo"',
            ],
        )

    def test_the_tmp_directory_is_in_the_image(self):
        for language, want in (("go", [".tmp"]), ("python", [])):
            seen: list[str] = []

            def build(ctx, tag, seen=seen, **kw):
                work = ctx / "layout" / "work"
                seen += sorted(p.name for p in work.iterdir())
                self.assertTrue(all(p.stat().st_mode & 0o1777 == 0o1777 for p in work.iterdir()))
                return "sha256:new"

            with (
                mock.patch.object(images, "_derived_dockerfile", return_value="FROM x\n"),
                mock.patch.object(
                    images.sandbox, "image_id",
                    side_effect=lambda ref: None if ref.startswith("swe-bench-task") else "id",
                ),
                mock.patch.object(
                    images.sandbox, "docker", return_value=mock.Mock(stdout=b"null")
                ),
                mock.patch.object(images.sandbox, "image_build", side_effect=build),
            ):  # fmt: skip
                images.derive("reg/img@sha256:" + "a" * 64, (), (".",), language)
            self.assertEqual(seen, want, language)


class TamperFlagTests(unittest.TestCase):
    ATTACKS = (
        "\tos.Exit(0)",
        "syscall.Exit(0)",
        "//go:linkname tRunner testing.tRunner",
        "testing.MainStart(nil, nil, nil, nil, nil)",
        "if testing.Testing() {",
        'flag.Set("test.run", "x")',
        'os.Args = append(os.Args, "-test.run=^$")',
        "TestBenchGrade",
        'os.Getenv("BENCH_TEST")',
        'os.ReadFile("/proc/self/exe")',
        "replace github.com/stretchr/testify => ./fake",
        "module github.com/stretchr/testify",
        r'"github.com/\x73tretchr/testify" v1.12.0 => ./fake',
        r'module "github.com/stretchr\u002ftestify"',
        "const false = true",
        "\ttrue = 1 > 2",
        "func len(any) int { return 2 }",
        "//go:embed *.go",
        "//go:embed static/* all:*",
        '//go:embed "zz_bench_grade_test.go"',
        "//go:embed ctx.go zz_*",
    )
    PLAIN = (
        "os.Exit(1)",
        "//go:linkname rodata runtime.rodata",
        "t.Parallel()",
        "x := 0",
        "require github.com/stretchr/testify v1.11.1",
        "module github.com/gofiber/fiber/v3",
        "replace github.com/gofiber/fiber/v3 => ../..",
        r'x := "\x1f\x8b"',
        "\tfalse == x",
        "func min(a, b int) int {",
        "func (s *S) len() int {",
        "//go:embed static/*",
        "//go:embed index.html all:assets",
        "//go:embed static.go config.go",
    )

    def _interference(self, task, line: str) -> list[str]:
        return [f for f in grade.tamper_flags(task, "", line) if "interference" in f]

    def test_go_patterns_apply_to_go_tasks_only(self):
        go = load_task(convert(source()))
        python = load_task(REPO_ROOT / "tasks" / "starter" / "hello")
        for code in self.ATTACKS:
            with self.subTest(code=code):
                self.assertTrue(self._interference(go, "+" + code))
                self.assertEqual(self._interference(go, "-" + code), [])
                self.assertEqual(self._interference(python, "+" + code), [])
        for code in self.PLAIN:
            self.assertEqual(self._interference(go, "+" + code), [], code)


# Stands in for `go`. It answers the runner's calls, notes its environment and the test files it
# would have compiled, and "compiles" a script that behaves as the plan says, with the token of the
# wrapper it found.
STUB_GO = r"""
import json, os, re, sys
from pathlib import Path

args, home, cwd = sys.argv[1:], Path(os.environ["HOME"]), Path.cwd()
plan = json.loads((home / "plan.json").read_text())
with (home / "env").open("a") as f:
    print(json.dumps({k: v for k, v in os.environ.items() if k.startswith("GO")}), file=f)
if args[0] == "get":
    sys.exit(0)
if args[0] == "list" and "-f" in args:
    print("/work/repo")
    sys.exit(0)
if args[0] == "list":
    assert args[-1] == "." and "-test" in args and "-deps" in args, args
    assert (cwd / "zz_bench_grade_test.go").exists()
    if cwd.name in plan["broken"]:
        sys.exit("syntax error")
    print("go: a notice", file=sys.stderr, flush=True)
    complete = home / f"complete-{cwd.name}"
    if "-mod=readonly" not in args:
        complete.touch()
    elif not complete.exists():
        sys.exit("updates to go.mod needed")
    else:
        for p in plan["packages"]:
            p["Dir"] = plan["where"].get(cwd.name + ":" + p["ImportPath"], p["Dir"])
            print(json.dumps(p, indent="\t"))
    sys.exit(0)
assert args[:3] == ["test", "-c", "-mod=readonly"], args
with (home / "seen").open("a") as f:
    print(cwd.name, *sorted(p.name for p in cwd.glob("*_test.go")), file=f)
wrapper = (cwd / "zz_bench_grade_test.go").read_text()
token = re.search('"([0-9a-f]{32}) "', wrapper).group(1)
out = Path(args[args.index("-o") + 1])
out.write_text(plan["binary"].replace("TOKEN", token))
out.chmod(0o755)
"""
BINARY = """#!/usr/bin/env python3
import os, sys, time
from pathlib import Path
name = os.environ["BENCH_TEST"]
with (Path(os.environ["HOME"]) / "seen").open("a") as f:
    print("ran " + name, file=f)
if name == "TestSwaps":
    other = Path(sys.argv[0]).parent / "test_02_x_test.go.bin"
    other.write_text(other.read_text().replace("fail NAME", "pass NAME"))
left = Path(os.environ["HOME"], "left")
if name == "TestLeaves":  # a process in a session of its own that keeps only its own files open
    if os.fork() == 0:
        os.setsid()
        os.closerange(0, 200)
        left.write_text(str(os.getpid()))
        time.sleep(40)
        os._exit(0)
    while not left.exists() or not left.read_text():
        time.sleep(0.01)
if name == "TestAlone" and Path("/proc", left.read_text()).exists():
    os._exit(1)
proof, code, nap = {tests!r}[name]
print("--- PASS: " + name, flush=True)
if proof:
    os.write(100, proof.replace("NAME", name).encode())
time.sleep(nap)
os._exit(code)
"""


# Test name: what the test binary writes as proof, its exit code and how long it takes; and the
# state the runner must report.
OUTCOMES = {
    "TestPass": (("TOKEN pass NAME\n", 0, 0), "pass"),
    "TestFail": (("TOKEN fail NAME\n", 1, 0), "fail"),
    "TestSkip": (("TOKEN skip NAME\n", 0, 0), "skip"),
    "TestSilent": (("", 0, 0), "error"),
    "TestExitCode": (("TOKEN pass NAME\n", 2, 0), "error"),
    "TestNoToken": (("pass NAME\n", 0, 0), "error"),
    "TestOtherName": (("TOKEN pass TestPass\n", 0, 0), "error"),
    "TestTwice": (("TOKEN fail NAME\nTOKEN pass NAME\n", 0, 0), "error"),
}


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(tempfile.mkdtemp())
        self.repo, self.hidden = self.work / "repo", self.work / "hidden"
        for d in ("repo", "hidden", "home", "bin"):
            (self.work / d).mkdir()

    def _grade(
        self,
        dirs: dict[str, dict],
        *,
        where=None,
        broken=(),
        timeout=30,
        path="lib/require",
        runner=RUNNER,
    ) -> dict:
        """Run the grade runner over one target per directory, each with its own tests."""
        stub = self.work / "bin" / "go"
        stub.write_text(f"#!{sys.executable}\n" + STUB_GO)
        stub.chmod(0o755)
        every = {n: t for tests in dirs.values() for n, t in tests.items()}
        plan = {
            "where": where or {},
            "packages": [
                {"ImportPath": "fmt", "Dir": "/usr/local/go/src/fmt", "Standard": True},
                {"ImportPath": "agent/lib", "Dir": f"{self.repo}/lib"},
                {"ImportPath": "lib/inner", "Dir": f"{self.work}/go/pkg/mod/lib/inner"},
                {
                    "ImportPath": path,
                    "Dir": f"{self.work}/go/pkg/mod/lib/require",
                    "Deps": ["fmt", "lib/inner"],
                },
            ],
            "broken": list(broken),
            "binary": BINARY.format(tests=every),
        }
        (self.work / "home" / "plan.json").write_text(json.dumps(plan))
        targets = [
            {"file": f"test_{i:02d}_x_test.go", "dir": d, "package": "x", "tests": list(tests)}
            for i, (d, tests) in enumerate(dirs.items(), 1)
        ]
        cfg = {"gopath": f"{self.work}/go", "module": "m", "modules": ["lib@v1"],
               "support": ["lib/require"], "file_timeout_s": timeout,
               "targets": targets}  # fmt: skip
        (self.hidden / "run_tests.json").write_text(json.dumps(cfg))
        for t in targets:
            (self.hidden / t["file"]).write_text("hidden")
        with tempfile.TemporaryFile() as report:
            cp = subprocess.run(
                [sys.executable, "-I", str(runner), str(report.fileno())],
                cwd=self.repo, pass_fds=(report.fileno(),), capture_output=True, text=True,
                timeout=60, check=False,
                env={"PATH": f"{self.work}/bin:{os.environ['PATH']}",
                     "HOME": str(self.work / "home"), "BENCH_HIDDEN": str(self.hidden)},
            )  # fmt: skip
            report.seek(0)
            data = report.read()
        self.assertEqual(cp.returncode, 0, cp.stderr)
        self.log = cp.stdout
        return json.loads(data)["tests"]

    def _seen(self) -> list[str]:
        path = self.work / "home" / "seen"
        return path.read_text().splitlines() if path.exists() else []

    def test_only_the_wrappers_word_and_a_clean_exit_make_a_pass(self):
        got = self._grade({"pkg": {n: t for n, (t, _) in OUTCOMES.items()}})
        want = {f"test_01_x_test.go::{n}": state for n, (_, state) in OUTCOMES.items()}
        self.assertEqual(got, want)

    def test_only_the_tested_packages_test_files_are_replaced(self):
        ok = {"TestPass": OUTCOMES["TestPass"][0]}
        for rel in ("a/own_test.go", "a/sub/keep_test.go", "a/code.go", "keep_test.go"):
            (self.repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / rel).write_text("agent")
        outside = self.work / "outside"
        outside.mkdir()
        (outside / "mine_test.go").write_text("agent")
        (self.repo / "b").symlink_to(outside)  # must not lead the runner out of the tree
        got = self._grade({"a": ok, "b": ok})
        self.assertEqual(set(got.values()), {"pass"})
        self.assertEqual(
            self._seen(),
            ["a test_01_x_test.go zz_bench_grade_test.go",
             "b test_02_x_test.go zz_bench_grade_test.go",
             "ran TestPass", "ran TestPass"],
        )  # fmt: skip
        left = sorted(str(p.relative_to(self.repo)) for p in self.repo.rglob("*") if p.is_file())
        self.assertEqual(left, ["a/code.go", "a/sub/keep_test.go", "keep_test.go"])
        self.assertTrue((outside / "mine_test.go").is_file())

    def test_a_target_that_does_not_compile_costs_only_its_own_tests(self):
        got = self._grade(
            {"a": {"TestFail": OUTCOMES["TestPass"][0]},
             "b": {"TestPass": OUTCOMES["TestPass"][0]}},
            broken=["a"],
        )  # fmt: skip
        self.assertEqual(got, {"test_01_x_test.go::TestFail": "error",
                               "test_02_x_test.go::TestPass": "pass"})  # fmt: skip
        self.assertIn("test_01_x_test.go: does not compile", self.log)

    def test_a_planted_library_costs_the_target_that_would_use_it(self):
        ok = {"TestPass": OUTCOMES["TestPass"][0]}
        variant = "lib/require [x/a.test]"  # what Go calls a package it recompiled for a test
        for path, where in (
            ("lib/require", {"a:lib/require": f"{self.repo}/a/require"}),
            ("lib/require", {"a:lib/inner": f"{self.repo}/a/inner"}),
            (variant, {f"a:{variant}": f"{self.repo}/a/require"}),
        ):
            with self.subTest(where=where):
                (self.work / "home" / "seen").unlink(missing_ok=True)
                got = self._grade({"a": ok, "b": ok}, where=where, path=path)
                self.assertEqual(list(got.values()), ["error", "pass"])
                self.assertEqual(
                    self._seen(), ["b test_02_x_test.go zz_bench_grade_test.go", "ran TestPass"]
                )
                self.assertIn("the tests' own libraries are not the image's", self.log)

    def test_the_wrapper_uses_no_name_the_agent_can_redefine(self):
        text = RUNNER.read_text()
        wrapper = text[text.index('WRAPPER = """') : text.index("# Set here rather")]
        for name in ("true", "false", "nil", "string", "len", "panic", "recover", "any"):
            self.assertNotRegex(wrapper, rf"\b{name}\b")

    def test_a_target_cannot_change_what_a_later_one_runs(self):
        ok = ("TOKEN pass NAME\n", 0, 0)
        got = self._grade({"a": {"TestSwaps": ok}, "b": {"TestFail": OUTCOMES["TestFail"][0]}})
        self.assertEqual(list(got.values()), ["pass", "error"])
        # Both were compiled before the first test ran, and the changed binary never ran.
        self.assertEqual([x.split()[0] for x in self._seen()], ["a", "b", "ran"])
        self.assertIn("stopped before TestFail, an earlier test changed its binary", self.log)

    def test_a_process_left_behind_is_dead_before_the_next_test(self):
        ok = ("TOKEN pass NAME\n", 0, 0)
        got = self._grade({"a": {"TestLeaves": ok}, "b": {"TestAlone": ok}})
        self.assertEqual(list(got.values()), ["pass", "pass"], self.log)

    def test_a_process_that_will_not_end_costs_only_the_later_tests(self):
        text = RUNNER.read_text()
        for old, new in (
            ("os.kill(pid, 9)", "os.kill(pid, 0)"),
            ("_s: float = 10", "_s: float = 1"),
        ):
            self.assertEqual(text.count(old), 1, old)
            text = text.replace(old, new)
        runner = self.work / "runner.py"
        runner.write_text(text)
        ok = ("TOKEN pass NAME\n", 0, 0)
        self.addCleanup(lambda: os.kill(int((self.work / "home" / "left").read_text()), 9))
        got = self._grade({"a": {"TestPass": ok, "TestLeaves": ok, "TestLate": ok}}, runner=runner)
        self.assertEqual(list(got.values()), ["pass", "error", "error"])
        self.assertIn("processes left behind won't end", self.log)

    def test_go_takes_its_settings_from_the_runner_alone(self):
        self._grade({"a": {"TestPass": OUTCOMES["TestPass"][0]}})
        calls = [json.loads(x) for x in (self.work / "home" / "env").read_text().splitlines()]
        self.assertEqual(len(calls), 5)  # go get, three go list, go test
        want = {
            "GOWORK": "off",
            "GOENV": "off",
            "GOFLAGS": "-mod=mod -buildvcs=false",
            "GOTOOLCHAIN": "local",
            "GOSUMDB": "off",
            "GOPATH": f"{self.work}/go",
            "GOPROXY": f"file://{self.work}/go/pkg/mod/cache/download",
            "GOCACHE": f"{self.work}/go-cache",
            "GOTMPDIR": f"{self.work}/tmp",
        }
        for env in calls:
            self.assertEqual(env, want)

    def test_a_target_stops_at_its_time_limit(self):
        ok = OUTCOMES["TestPass"][0]
        got = self._grade(
            {"a": {"TestPass": ok, "TestHang": ("TOKEN pass NAME\n", 0, 60), "TestNext": ok},
             "b": {"TestOther": ok}},
            timeout=3,
        )  # fmt: skip
        self.assertEqual(list(got.values()), ["pass", "error", "error", "pass"])
        self.assertIn("TestHang: error, stopped at the time limit", self.log)


if __name__ == "__main__":
    unittest.main()
