"""Grade runner for a RoadmapBench Go task (DESIGN §3.3.3). Copied into the task's hidden/.

Runs in the grading container as the bench user, from the patched tree (cwd). Like the source's
tests/test.sh, it pins the modules the tests need, then copies each target's test file into its
package alone, compiles it and removes it, so a compile error in one target can't sink another.
Modules come from the image's module cache: there is no network.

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
import json
import os
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path

# The tests run the agent's code as this same user. Without this, a process they start could
# reopen the report fd through /proc/<pid>/fd and rewrite the outcomes (DESIGN §6).
if ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE to 0
    raise OSError(ctypes.get_errno(), "cannot protect the grade runner")
fd = int(sys.argv[-1])
os.set_inheritable(fd, False)
hidden = Path(os.environ["BENCH_HIDDEN"])
cfg = json.loads((hidden / "run_tests.json").read_text())
repo = Path.cwd()
work = repo.parent
tmp = work / "tmp"
PROOF_FD = 100
WRAPPER_FILE = "zz_bench_grade_test.go"
WRAPPER = """\
package {package}

import (
	benchos "os"
	benchtesting "testing"
)

func TestBenchGrade(t *benchtesting.T) {{
	tests := map[string]func(*benchtesting.T){{
{table}
	}}
	name := benchos.Getenv("BENCH_TEST")
	t.Run(name, func(t *benchtesting.T) {{
		returned := false
		t.Cleanup(func() {{
			state := "error"
			if t.Failed() {{
				state = "fail"
			}} else if t.Skipped() {{
				state = "skip"
			}} else if returned {{
				state = "pass"
			}}
			proof := "{token} " + state + " " + name + "\\n"
			_, _ = benchos.NewFile({fd}, "proof").WriteString(proof)
		}})
		tests[name](t)
		returned = true
	}})
}}
"""
# Set here rather than taken from the image, so the agent's tree has no say: no workspace file, no
# go env file, no other toolchain. -mod=mod ignores a vendor directory and adds a requirement the
# agent forgot, if the cache has it, which stands in for the source's `go mod tidy`: that needs
# modules the image doesn't have. The profile mounts /tmp noexec, so test binaries are built under
# /work.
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
    "GOFLAGS": "-mod=mod",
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


def run(argv: list[str], cwd: Path, timeout: float, **kw) -> tuple[int | None, str]:
    """Exit code (None when stopped at the time limit) and output, with the whole process group
    gone afterwards. Output goes to a file, so a process left behind can't hold it open."""
    log = tmp / "output"
    with log.open("wb") as out:
        proc = subprocess.Popen(
            argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
            start_new_session=True, **{"env": env, **kw},
        )  # fmt: skip
        try:
            code = proc.wait(timeout=max(timeout, 0.1))
        except subprocess.TimeoutExpired:
            code = None
        try:
            os.killpg(proc.pid, 9)
        except ProcessLookupError:
            pass
        proc.wait()
    with log.open("rb") as f:
        f.seek(max(0, log.stat().st_size - 100_000))
        return code, f.read().decode(errors="replace")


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


def located(package: str) -> tuple[str | None, str]:
    """The directory Go takes a package from, and go's output. Quoted and on the last line,
    so neither a notice on stderr nor an odd directory name can pass for it."""
    code, out = run(["go", "list", "-f", '{{printf "%q" .Dir}}', package], repo, 120)
    out = out.strip()
    try:
        found = json.loads(out.splitlines()[-1]) if code == 0 and out else None
    except ValueError:
        found = None
    return (found if isinstance(found, str) else None), out[-500:]


def from_cache(package: str) -> str | None:
    """Why a package the tests rely on isn't the image's own copy, or None. A `replace`, or a
    module renamed to its path, would let the agent's tree supply it."""
    where, out = located(package)
    if where and where.startswith(f"{cfg['gopath']}/pkg/mod/"):
        return None
    return f"{package} is not from the module cache: {out}"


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


def run_target(target: dict) -> str:
    deadline = time.monotonic() + cfg["file_timeout_s"]
    where = package_dir(target["dir"])
    source = (hidden / target["file"]).read_text()
    token = secrets.token_hex(16)
    placed = {
        where / target["file"]: source,
        where / WRAPPER_FILE: WRAPPER.format(
            package=target["package"], fd=PROOF_FD, token=token,
            table="\n".join(f'\t\t"{n}": {n},' for n in target["tests"]),
        ),
    }  # fmt: skip
    binary = tmp / f"{target['file']}.bin"
    try:
        for path, text in placed.items():
            path.write_text(text)
        # -vet=off: vet is static analysis, which a Go task doesn't have yet (DESIGN §6 step 4b).
        code, out = run(
            ["go", "test", "-c", "-vet=off", "-o", str(binary), "."], where, cfg["file_timeout_s"]
        )
    finally:
        for path in placed:
            path.unlink(missing_ok=True)
    if code != 0 or not binary.is_file():
        print(f"{target['file']} does not compile in {target['dir']}:\n{out[-1500:]}", flush=True)
        return "does not compile"
    for name in target["tests"]:
        left = deadline - time.monotonic()
        if left > 0:
            results[f"{target['file']}::{name}"] = run_test(binary, where, name, token, left)
    binary.unlink()
    passed = sum(results[f"{target['file']}::{n}"] == "pass" for n in target["tests"])
    return f"{passed}/{len(target['tests'])} passed"


tmp.mkdir(exist_ok=True)
save()
summary = []
# As in the source, one by one, and a failure is left to show in the tests.
for module in cfg["modules"]:
    code, out = run(["go", "get", module], repo, 120)
    if code != 0:
        print(f"go get {module}: exit {code}\n{out[-500:]}", flush=True)
where, out = located(cfg["module"])
summary.append(f"{cfg['module']} is at: {where or out}")
refused = [why for p in cfg["support"] if (why := from_cache(p))]
summary += refused
for target in cfg["targets"]:
    t0 = time.monotonic()
    outcome = "not run" if refused else run_target(target)
    summary.append(f"{target['file']}: {outcome} ({time.monotonic() - t0:.1f} s)")
    save()
# Last: the grade record keeps only the tail of this output, which failures fill.
print("\n".join(summary), flush=True)
os.close(fd)
