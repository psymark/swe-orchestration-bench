"""Hand-convert a RoadmapBench Python task into the §3.4 format (DESIGN §3.3.3, M3).

Input: one task directory of the dataset (`<name>-roadmap/`: instruction.md, task.toml, tests/,
solution/changes.patch) at a pinned revision, and the task's image pinned by digest. Everything
in them is untrusted data: read as TOML and text, paths confined, nothing run on the host.

The base tree is the image's /app, copied out with `docker create` and `docker cp`, which run
nothing from the image. The import roots are the image's own PYTHONPATH entries under /app, read
from its config. Output goes to local/tasks/<suite>/<name>/ (gitignored).
"""

from __future__ import annotations

import io
import json
import re
import shutil
import tarfile
import tomllib
from pathlib import Path

from bench import sandbox
from bench.arm import ID_RE
from bench.errors import FormatError
from bench.paths import REPO_ROOT, regular_file, safe_join, tree_sha256
from bench.task import IMAGE_RE, MAX_PYTHON_PATH, PYTHON_PATH_RE

HERE = Path(__file__).resolve().parent
TEST_RE = re.compile(r"^test_\d{2}_[a-z0-9_]{1,80}\.py$")
PACKAGE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,99}$")
MAX_BASE_BYTES = 512 << 20


def _base_tree(image: str, dest: Path) -> None:
    """Copy the image's /app out without starting a container: regular files and directories
    only, no .git (§3.4: a fresh single-commit repo), extraction filtered as data."""
    cp = sandbox.docker("create", "--pull", "never", "--network", "none", image, timeout=120)
    ctr = cp.stdout.decode().strip()
    try:
        data = sandbox.docker("cp", f"{ctr}:/app", "-", timeout=600).stdout
    finally:
        sandbox.docker("rm", "-v", ctr, check=False)
    if len(data) > MAX_BASE_BYTES:
        raise FormatError(f"{image}: /app is larger than {MAX_BASE_BYTES} bytes")
    with tarfile.open(fileobj=io.BytesIO(data)) as tf:
        members = []
        for m in tf.getmembers():
            parts = Path(m.name).parts
            if parts[:1] != ("app",) or ".git" in parts or not (m.isfile() or m.isdir()):
                continue
            m.name = "/".join(parts[1:]) or "."
            members.append(m)
        tf.extractall(dest, members=members, filter="data")


def _image_env(image: str) -> list[str]:
    cp = sandbox.docker("image", "inspect", "--format", "{{json .Config.Env}}", image, timeout=60)
    env = json.loads(cp.stdout or b"null")
    if not isinstance(env, list) or not all(isinstance(e, str) for e in env):
        raise FormatError(f"{image}: unreadable image environment")
    return env


def import_roots(image: str, env: list[str]) -> list[str]:
    """The image's PYTHONPATH entries under /app, as directories of the base tree (`.` for /app
    itself), in order. The image puts these ahead of everything it installed, so they are where
    its tests import the package from. An entry outside /app is no part of the agent's tree, so
    it is refused. With no PYTHONPATH, the tree itself."""
    values = [e.split("=", 1)[1] for e in env if e.startswith("PYTHONPATH=")]
    if len(values) > 1:
        raise FormatError(f"{image}: PYTHONPATH is set twice")
    roots: list[str] = []
    for entry in values[0].split(":") if values else []:
        if not entry:
            continue  # the working directory: already first on sys.path for `python -c`
        rel = "." if entry.rstrip("/") == "/app" else entry.removeprefix("/app/").rstrip("/")
        if rel != "." and not entry.startswith("/app/"):
            raise FormatError(f"{image}: PYTHONPATH entry {entry[:200]!r} is outside /app")
        if not PYTHON_PATH_RE.match(rel):
            raise FormatError(f"{image}: PYTHONPATH entry {entry[:200]!r} is not a plain directory")
        if rel not in roots:
            roots.append(rel)
    if len(roots) > MAX_PYTHON_PATH:
        raise FormatError(f"{image}: more than {MAX_PYTHON_PATH} PYTHONPATH entries")
    return roots or ["."]


def convert(
    src: Path,
    *,
    image: str,
    package: str,
    suite: str,
    grade_timeout_s: int,
    file_timeout_s: int,
    wall_minutes: int,
    dest_root: Path | None = None,
) -> Path:
    src = src.resolve()
    meta = tomllib.loads(safe_join(src, "task.toml").read_text())
    full = meta["metadata"]["name"]
    name = full.removesuffix("-roadmap")
    if not ID_RE.match(name):
        raise FormatError(f"{src}: cannot name a task {name!r}")
    if not PACKAGE_RE.match(package):
        raise FormatError(f"{package!r} is not a Python package name")
    if not IMAGE_RE.match(image) or image == "base":
        raise FormatError(f"{image}: the task image must be pinned by digest")
    expected = meta["environment"]["docker_image"]
    if image.split("@")[0].removeprefix("docker.io/") != expected:
        raise FormatError(f"{image} is not the task's image {expected}")
    tests_dir = safe_join(src, "tests")
    files = sorted(p.name for p in tests_dir.iterdir() if TEST_RE.match(p.name))
    sources = {f: regular_file(tests_dir, f) for f in files}  # no links out of the dataset
    if not files:
        raise FormatError(f"{src}: no test_NN_*.py files under tests/")

    dest = (dest_root or REPO_ROOT / "local" / "tasks") / suite / name
    if dest.exists():
        shutil.rmtree(dest)
    for d in ("repo", "hidden", "solution"):
        (dest / d).mkdir(parents=True)
    _base_tree(image, dest / "repo")
    roots = import_roots(image, _image_env(image))
    dirs = [safe_join(dest / "repo", r) for r in roots]
    if not all(d.is_dir() for d in dirs):
        raise FormatError(f"{image}: a PYTHONPATH entry of {roots} is not a directory of /app")
    if not any((d / package / "__init__.py").is_file() or (d / f"{package}.py").is_file()
               for d in dirs):  # fmt: skip
        raise FormatError(f"{image}: package {package!r} is under none of {roots}")
    (dest / "hidden" / "pytest.ini").write_text("[pytest]\n")
    for f in files:
        shutil.copyfile(sources[f], dest / "hidden" / f)
    shutil.copy2(HERE / "roadmap_run_tests.py", dest / "hidden" / "run_tests.py")
    run_cfg = {
        "files": files,
        "package": package,
        "python_path": roots,
        "file_timeout_s": file_timeout_s,
    }
    (dest / "hidden" / "run_tests.json").write_text(json.dumps(run_cfg, indent=1))
    features: dict[str, list[str]] = {}
    for f in files:  # a target with two test files is one feature
        features.setdefault(f"target-{f[5:7]}", []).append(f)
    (dest / "hidden" / "features.json").write_text(json.dumps({"features": features}, indent=1))
    shutil.copyfile(safe_join(src, "solution/changes.patch"), dest / "solution" / "solution.patch")
    (dest / "spec.md").write_text(safe_join(src, "instruction.md").read_text())
    header = [
        f"# Converted by bench/importers/roadmapbench.py from RoadmapBench {full}.",
        "# Base: the image's /app without .git. Spec: instruction.md unchanged. Each target's",
        "# hidden test file is one feature; the source weights them, the bench's score doesn't.",
        "# python_path: the image's PYTHONPATH entries under /app, moved to the tree.",
    ]
    doc = {
        "id": name,
        "tier": "L",
        "language": "python",
        "source": f"roadmapbench/{full}",
        "split": "dev",
        "image": image,
        "base_sha256": tree_sha256(dest / "repo"),
        "limits": {"wall_minutes": wall_minutes},
        "python_path": roots,
        "grade": {
            "command": ["python3", "-I", "/work/hidden/run_tests.py"],
            "timeout_s": grade_timeout_s,
            "features": "features.json",
            "fail_to_pass": files,
        },
        "protected_paths": [],
        "tags": ["roadmapbench"],
    }
    (dest / "task.yaml").write_text("\n".join(header) + "\n" + json.dumps(doc, indent=1) + "\n")
    return dest
