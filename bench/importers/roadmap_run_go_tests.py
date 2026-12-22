"""Grade runner for a RoadmapBench Go task (DESIGN §3.3.3). Copied into the task's hidden/.

Runs in the grading container as the bench user, from the patched tree (cwd). Like the source's
tests/test.sh, it pins the modules the tests need, then copies each target's test file into its
package alone, compiles it and removes it, so a compile error in one target can't sink another.
Modules come from the image's module cache: there is no network. Every target is compiled before
any test runs, since a test runs the agent's code, which can write wherever this runner can: to
the tree, the build cache and the go.mod files. hidden/ itself is mounted read-only. Compiling a
package runs none of its code. After each test the runner kills every process it left behind, in
whatever session, and waits until all of them are gone, and only then checks that the next test's
binary is still the one it compiled. If some process won't end, no further test runs.

A Go test shares a process with the agent's code, so nothing that process prints or returns proves
a pass. Each test runs in a process of its own, through a wrapper this runner writes beside the
hidden file. After the test has returned, the wrapper writes the test's name, its state and a token
to a pipe. Without that line the test is an error, whatever was printed and whatever the exit code.
Only this parent holds the report fd, in the last argument, and it is not dumpable, so no child can
reopen the fd through /proc.

The agent's own _test.go files in a tested package are deleted first: they would be compiled with
the hidden ones, so one that is broken, clashes or has a TestMain would decide the result.
"""

import ctypes
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import NamedTuple

# The tests run the agent's code as this same user. Without this, a process they start could
# reopen the report fd through /proc/<pid>/fd and rewrite the outcomes (DESIGN §6).
libc = ctypes.CDLL(None, use_errno=True)
if libc.prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE to 0
    raise OSError(ctypes.get_errno(), "cannot protect the grade runner")
# A process whose parent dies becomes this runner's child, not PID 1's, so end_all can find it.
if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER to 1
    raise OSError(ctypes.get_errno(), "cannot adopt the processes the tests leave behind")
fd = int(sys.argv[-1])
os.set_inheritable(fd, False)
hidden = Path(os.environ["BENCH_HIDDEN"])
cfg = json.loads((hidden / "run_tests.json").read_text())
repo = Path.cwd()
work = repo.parent
tmp = work / "tmp"
PROOF_FD = 100
WRAPPER_FILE = "zz_bench_grade_test.go"
# No predeclared name such as `false` or `string` in here: the agent's package can redefine them.
WRAPPER = """\
package {package}

import (
	benchos "os"
	benchtesting "testing"
)

func TestBenchGrade(t *benchtesting.T) {{
	name := benchos.Getenv("BENCH_TEST")
	t.Run(name, func(t *benchtesting.T) {{
		returned := 0
		t.Cleanup(func() {{
			state := "error"
			if t.Failed() {{
				state = "fail"
			}} else if t.Skipped() {{
				state = "skip"
			}} else if returned == 1 {{
				state = "pass"
			}}
			proof := "{token} " + state + " " + name + "\\n"
			_, _ = benchos.NewFile({fd}, "proof").WriteString(proof)
		}})
		switch name {{
{cases}
		default:
			return
		}}
		returned = 1
	}})
}}
"""
# Set here rather than taken from the image, so the agent's tree has no say: no workspace file, no
# go env file, no other toolchain. -mod=mod ignores a vendor directory and adds a requirement the
# agent forgot, if the cache has it, which stands in for the source's `go mod tidy`: that needs
# modules the image doesn't have. -buildvcs=false: no test needs a revision stamp, and
# go list would run git over the agent's tree for one. The profile mounts /tmp noexec, so test
# binaries are built under /work.
env = {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    "HOME": os.environ.get("HOME", str(work)),
    "LANG": "C.UTF-8",
    "TMPDIR": str(tmp),
    "GOTMPDIR": str(tmp),
    "GOCACHE": str(work / "go-cache"),
    "GOPATH": cfg["gopath"],
    "GOPROXY": f"file://{cfg['gopath']}/pkg/mod/cache/download",
    "GOSUMDB": "off",
    "GOFLAGS": "-mod=mod -buildvcs=false",
    "GOWORK": "off",
    "GOENV": "off",
    "GOTOOLCHAIN": "local",
}
results = {f"{t['file']}::{n}": "error" for t in cfg["targets"] for n in t["tests"]}


def save() -> None:
    """Rewrite the report, so a grading timeout keeps the targets finished so far."""
    data = json.dumps({"tests": results}).encode()
    os.lseek(fd, 0, os.SEEK_SET)
    os.truncate(fd, 0)
    while data:
        data = data[os.write(fd, data) :]


def children() -> list[int]:
    found = []
    for entry in os.scandir("/proc"):
        if entry.name.isdigit():
            try:
                stat = Path(entry.path, "stat").read_bytes()
            except OSError:
                continue  # gone since the listing
            # "pid (name) state ppid ...", and the name can hold any bytes, ")" included.
            if int(stat.rpartition(b")")[2].split()[1]) == os.getpid():
                found.append(int(entry.name))
    return found


def end_all(timeout_s: float = 10) -> bool:
    """Kill what the agent's code left running, until this runner has no child, dead or alive.
    Then there is no descendant either: each one becomes a child here once its parents are gone.
    Killing a process group isn't enough, because a process can leave its group."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        for pid in children():
            os.kill(pid, 9)  # not reaped yet, so the id can't belong to another process
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            return True
        time.sleep(0.001)
    return False


class LeftBehind(Exception):
    """A process that a command started won't end, so nothing more can be graded beside it."""


def run(
    argv: list[str], cwd: Path, timeout: float, *, tail: int = 100_000, **kw
) -> tuple[int | None, str]:
    """Exit code (None when stopped at the time limit) and the end of the output, with everything
    the command started gone afterwards. Output goes to a file, so a process left behind can't
    hold it open. The file has no name: a test could put a link to this runner's own report fd
    there, and the runner would open it for the next test (§6)."""
    with tempfile.TemporaryFile(dir=work) as out:
        proc = subprocess.Popen(
            argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=out, start_new_session=True,
            **{"env": env, "stderr": subprocess.STDOUT, **kw},
        )  # fmt: skip
        try:
            code = proc.wait(timeout=max(timeout, 0.1))
        except subprocess.TimeoutExpired:
            code = None
            os.killpg(proc.pid, 9)
            proc.wait()
        if not end_all():
            raise LeftBehind
        out.seek(max(0, out.seek(0, os.SEEK_END) - tail))
        return code, out.read().decode(errors="replace")


def package_dir(rel: str) -> Path:
    """The target's package, as a real directory of the tree, without the agent's test files."""
    path = repo
    for part in Path(rel).parts:
        path /= part
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            path.unlink()
        path.mkdir(exist_ok=True)
    for f in path.glob("*_test.go"):
        if f.is_symlink() or not f.is_dir():
            f.unlink()
    return path


def planted(where: Path) -> list[str] | None:
    """The packages in this target's tests that should be the image's own copy and aren't: what
    the hidden files import from other modules, and all that those are built from. None if Go
    can't say. A `replace`, or a module named like one of them, lets the agent's tree supply it.

    Ask only once go.mod is complete, and of the package itself with the hidden file in place, as
    the compiler will. Go loads modules lazily: asked about one import before that, it can name
    another copy than the one it then compiles."""
    code, out = run(
        ["go", "list", "-mod=readonly", "-test", "-deps",
         "-json=ImportPath,Dir,Standard,Deps", "."],
        where, 120, stderr=subprocess.DEVNULL, tail=1 << 26,
    )  # fmt: skip
    if code != 0:
        return None
    # One object after another. A string in JSON holds no line break, so this can't split one.
    built = json.loads("[" + out.replace("\n}\n{", "\n},\n{") + "]")
    needed = set()
    for p in built:
        # A package recompiled for a test is listed as "path [path.test]".
        if p["ImportPath"].split(" ")[0] in cfg["support"]:
            needed |= {p["ImportPath"], *p.get("Deps", [])}
    cache = f"{cfg['gopath']}/pkg/mod/"
    return [
        p["ImportPath"]
        for p in built
        if p["ImportPath"] in needed
        and not p.get("Standard")
        and not p.get("Dir", "").startswith(cache)
    ]


def run_test(binary: Path, cwd: Path, name: str, token: str, timeout: float) -> str:
    r, w = os.pipe()
    os.dup2(w, PROOF_FD)
    os.close(w)
    args = ["-test.run=^TestBenchGrade$", "-test.v", "-test.count=1", "-test.paniconexit0"]
    code, out = run(
        [str(binary), *args], cwd, timeout, env={**env, "BENCH_TEST": name}, pass_fds=(PROOF_FD,)
    )
    os.close(PROOF_FD)
    os.set_blocking(r, False)
    with os.fdopen(r, "rb") as pipe:
        proof = (pipe.read(1 << 16) or b"").decode(errors="replace")
    m = re.fullmatch(rf"{token} (pass|fail|skip|error) {name}\n", proof)
    state = m.group(1) if m else "error"
    if state in ("pass", "skip") and code != 0:
        state = "error"
    if state != "pass":
        why = "stopped at the time limit" if code is None else f"exit {code}"
        print(f"--- {name}: {state}, {why}\n{out[-1500:]}", flush=True)
    return state


class Build(NamedTuple):
    """A target's test binary, or in `failed` why it has none."""

    where: Path
    binary: Path
    token: str
    took: float
    sha256: str = ""
    failed: str = ""


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else ""


def build(target: dict) -> Build:
    t0 = time.monotonic()
    where = package_dir(target["dir"])
    token = secrets.token_hex(16)
    binary = tmp / f"{target['file']}.bin"

    def done(**kw) -> Build:
        return Build(where, binary, token, time.monotonic() - t0, **kw)

    placed = {
        where / target["file"]: (hidden / target["file"]).read_text(),
        where / WRAPPER_FILE: WRAPPER.format(
            package=target["package"], fd=PROOF_FD, token=token,
            cases="\n".join(f'\t\tcase "{n}":\n\t\t\t{n}(t)' for n in target["tests"]),
        ),
    }  # fmt: skip
    try:
        for path, text in placed.items():
            path.write_text(text)
        # Let Go complete go.mod first. From there on it is read-only, so that what is checked is
        # what is compiled. -vet=off: vet is static analysis, which a Go task doesn't have yet
        # (DESIGN §6 step 4b).
        code, out = run(["go", "list", "-test", "-deps", "."], where, 120)
        if code == 0:
            strange = planted(where)
            if strange is None or strange:
                print(f"{target['file']}: not the image's own: {strange}", flush=True)
                return done(failed="not run, the tests' own libraries are not the image's")
            code, out = run(
                ["go", "test", "-c", "-mod=readonly", "-vet=off", "-o", str(binary), "."],
                where, cfg["file_timeout_s"],
            )  # fmt: skip
    finally:
        for path in placed:
            path.unlink(missing_ok=True)
    if code != 0 or not binary.is_file():
        print(f"{target['file']} does not compile in {target['dir']}:\n{out[-1500:]}", flush=True)
        return done(failed="does not compile")
    return done(sha256=digest(binary))


def run_tests(target: dict, built: Build) -> str:
    """Run a target's tests in what its build left of the time limit."""
    if built.failed:
        return built.failed
    deadline = time.monotonic() + cfg["file_timeout_s"] - built.took
    for name in target["tests"]:
        left = deadline - time.monotonic()
        if digest(built.binary) != built.sha256:
            return f"stopped before {name}, an earlier test changed its binary"
        if left > 0:
            results[f"{target['file']}::{name}"] = run_test(
                built.binary, built.where, name, built.token, left
            )
    built.binary.unlink(missing_ok=True)
    passed = sum(results[f"{target['file']}::{n}"] == "pass" for n in target["tests"])
    return f"{passed}/{len(target['tests'])} passed"


tmp.mkdir(exist_ok=True)
save()
summary = []
try:
    # As in the source, one by one, and a failure is left to show in the tests.
    for module in cfg["modules"]:
        code, out = run(["go", "get", module], repo, 120)
        if code != 0:
            print(f"go get {module}: exit {code}\n{out[-500:]}", flush=True)
    _, out = run(["go", "list", "-f", "{{.Dir}}", cfg["module"]], repo, 120)
    summary.append(f"{cfg['module']} is at: {out.strip()[-500:]}")
    builds = [build(t) for t in cfg["targets"]]  # all of them before the first test
    for target, built in zip(cfg["targets"], builds, strict=True):
        t0 = time.monotonic()
        outcome = run_tests(target, built)
        took = built.took + time.monotonic() - t0
        summary.append(f"{target['file']}: {outcome} ({took:.1f} s)")
        save()
except LeftBehind:
    summary.append("stopped, and no later test run: processes left behind won't end")
    save()
# Last: the grade record keeps only the tail of this output, which failures fill.
print("\n".join(summary), flush=True)
os.close(fd)
