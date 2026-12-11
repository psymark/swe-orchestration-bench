"""Grade a patch in a fresh container (DESIGN §6 step 4). No network, Docker's default seccomp.

Mounts: /task/repo, /task/hidden, /task/patch.diff and /task/grade.json (all ro), /work (a fresh
grading volume). Applies the patch to a clean base, resets protected paths, copies the hidden
tests in and runs the grade command. Prints one JSON object on stdout.

The grade command writes {"tests": {"<id>": "pass|fail|error|skip"}} to $BENCH_RESULTS.
"""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, "/bench")
from _common import copy_tree, git, rm_rf

STATUSES = {"pass", "fail", "error", "skip"}
RESULTS = Path("/work/.bench-results.json")


def tail(p: Path, n: int = 4000) -> str:
    try:
        data = p.read_bytes()
    except OSError:
        return ""
    return data[-n:].decode(errors="replace")


def main() -> None:
    cfg = json.loads(Path("/task/grade.json").read_text())
    out: dict = {"apply": None}
    repo = Path("/work/repo")
    copy_tree(Path("/task/repo"), repo)
    git("init", "-q", "-b", "main", cwd=repo)
    git("add", "-A", cwd=repo)
    git("commit", "-q", "--allow-empty", "-m", "base", cwd=repo)
    patch = Path("/task/patch.diff")
    if patch.stat().st_size == 0:
        out["apply"] = "empty"
    else:
        cp = git("apply", "--binary", "--whitespace=nowarn", str(patch), cwd=repo, check=False)
        out["apply"] = "ok" if cp.returncode == 0 else "failed"
        if cp.returncode:
            out["apply_error"] = cp.stderr.decode(errors="replace")[-2000:]
    # Protected paths go back to their base versions, whatever the patch did (DESIGN §6).
    for rel in cfg["protected_paths"]:
        dst = repo / rel
        src = Path("/task/repo") / rel
        if dst.is_symlink() or dst.exists():
            rm_rf(dst)
        if src.is_dir():
            copy_tree(src, dst)
        elif src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(src.read_bytes())
    copy_tree(Path("/task/hidden"), Path("/work/hidden"))
    rm_rf(RESULTS)
    home = Path("/work/grade-home")
    home.mkdir(exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "BENCH_RESULTS": str(RESULTS),
        "BENCH_HIDDEN": "/work/hidden",
    }
    so, se = Path("/work/.grade-stdout"), Path("/work/.grade-stderr")
    t0 = time.monotonic()
    with so.open("wb") as fo, se.open("wb") as fe:
        proc = subprocess.Popen(
            cfg["command"],
            cwd=repo,
            env=env,
            stdout=fo,
            stderr=fe,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            code = proc.wait(timeout=cfg["timeout_s"])
            out["timed_out"] = False
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            code = proc.wait()
            out["timed_out"] = True
    out["exit_code"] = code
    out["seconds"] = round(time.monotonic() - t0, 2)
    out["stdout_tail"] = tail(so)
    out["stderr_tail"] = tail(se)
    tests: dict = {}
    try:
        if RESULTS.is_file() and not RESULTS.is_symlink() and RESULTS.stat().st_size < (8 << 20):
            raw = json.loads(RESULTS.read_text())
            for k, v in (raw.get("tests") or {}).items():
                if isinstance(k, str) and len(k) < 500 and v in STATUSES:
                    tests[k] = v
    except (OSError, ValueError, AttributeError):
        out["results_error"] = "unreadable results file"
    out["tests"] = tests
    print(json.dumps(out, sort_keys=True))


if __name__ == "__main__":
    main()
