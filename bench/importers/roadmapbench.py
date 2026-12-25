"""Hand-convert a RoadmapBench task, in Python or Go, into the §3.4 format (DESIGN §3.3.3, M3).

Input: one task directory of the dataset (`<name>-roadmap/`: instruction.md, task.toml, tests/,
solution/changes.patch) at a pinned revision, and the task's image pinned by digest. Everything
in them is untrusted data: read as TOML and text, paths confined, nothing run on the host.

The base tree is the image's /app, copied out with `docker create` and `docker cp`, which run
nothing from the image. The language follows from the names of the target test files, and each has
a function in PARTS that writes what grades it into hidden/. A Python task's import roots are the
image's own PYTHONPATH entries under /app, read from its config. Where the source's spec leaves out
something its tests need, roadmap_specs/<name>.md holds the bench's additions, appended to it
(DESIGN §3.1). Output goes to local/tasks/<suite>/<name>/ (gitignored).
"""

from __future__ import annotations

import io
import json
import re
import shutil
import tarfile
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from bench import sandbox
from bench.arm import ID_RE
from bench.errors import FormatError
from bench.importers import roadmap_go
from bench.paths import REPO_ROOT, regular_file, safe_join, tree_sha256
from bench.task import IMAGE_RE, MAX_PYTHON_PATH, PYTHON_PATH_RE

HERE = Path(__file__).resolve().parent
SPECS = HERE / "roadmap_specs"
TEST_RES = {
    "python": re.compile(r"^test_\d{2}_[a-z0-9_]{1,80}\.py$"),
    "go": roadmap_go.TEST_RE,
}
PACKAGE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,99}$")
MAX_BASE_BYTES = 512 << 20


def _base_tree(image: str, dest: Path, name: str = "app") -> None:
    """Copy the image's /app (or another directory of its root) out without starting a container:
    regular files and directories only, no .git (§3.4: a fresh single-commit repo), extraction
    filtered as data."""
    cp = sandbox.docker(
        "create", "--pull", "never", "--network", "none", image, "true", timeout=120
    )
    ctr = cp.stdout.decode().strip()
    try:
        data = sandbox.docker("cp", f"{ctr}:/{name}", "-", timeout=600).stdout
    finally:
        sandbox.docker("rm", "-v", ctr, check=False)
    if len(data) > MAX_BASE_BYTES:
        raise FormatError(f"{image}: /{name} is larger than {MAX_BASE_BYTES} bytes")
    with tarfile.open(fileobj=io.BytesIO(data)) as tf:
        members = []
        for m in tf.getmembers():
            parts = Path(m.name).parts
            if parts[:1] != (name,) or ".git" in parts or not (m.isfile() or m.isdir()):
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


@dataclass(frozen=True)
class Source:
    """What a language's part of the conversion works from. `repo` and `hidden` are the converted
    task's directories, already holding the base tree and the targets' test files."""

    image: str
    env: list[str]
    files: list[str]
    test_sh: str
    repo: Path
    hidden: Path
    package: str | None
    file_timeout_s: int


@dataclass(frozen=True)
class Part:
    """A language's part of task.yaml. `tests` maps each test file to its fail_to_pass selectors."""

    run_config: dict
    runner: str
    tests: dict[str, list[str]]
    fields: dict = field(default_factory=dict)
    header: str = ""
    spec_must_name: tuple[str, ...] = ()


def _python_part(s: Source) -> Part:
    """One selector per test file: pytest collects its tests at grading time."""
    roots = import_roots(s.image, s.env)
    dirs = [safe_join(s.repo, r) for r in roots]
    if not all(d.is_dir() for d in dirs):
        raise FormatError(f"{s.image}: a PYTHONPATH entry of {roots} is not a directory of /app")
    if not any((d / s.package / "__init__.py").is_file() or (d / f"{s.package}.py").is_file()
               for d in dirs):  # fmt: skip
        raise FormatError(f"{s.image}: package {s.package!r} is under none of {roots}")
    (s.hidden / "pytest.ini").write_text("[pytest]\n")
    return Part(
        {
            "files": s.files,
            "package": s.package,
            "python_path": roots,
            "file_timeout_s": s.file_timeout_s,
        },
        "roadmap_run_tests.py",
        {f: [f] for f in s.files},
        {"python_path": roots},
        "# python_path: the image's PYTHONPATH entries under /app, moved to the tree.",
    )


def _go_part(s: Source) -> Part:
    """One selector per test function. They are known here, so a target that doesn't compile
    still counts every one of its tests."""
    texts = {f: (s.hidden / f).read_text() for f in s.files}
    cfg = roadmap_go.runner_config(texts, s.test_sh, roadmap_go.read_go_mod(s.repo))
    return Part(
        {**cfg, "file_timeout_s": s.file_timeout_s},
        "roadmap_run_go_tests.py",
        {t["file"]: [f"{t['file']}::{n}" for n in t["tests"]] for t in cfg["targets"]},
        {"env_path": roadmap_go.env_path(s.image, s.env)},
        "# env_path: the image's own PATH entries, which hold the Go toolchain.",
        (cfg["module"],),
    )


PARTS: dict[str, Callable[[Source], Part]] = {"python": _python_part, "go": _go_part}


def _targets(src: Path) -> tuple[str, dict[str, Path]]:
    """The task's language and its target test files, by name."""
    tests_dir = safe_join(src, "tests")
    names = sorted(p.name for p in tests_dir.iterdir())
    found = {lang: [n for n in names if rx.match(n)] for lang, rx in TEST_RES.items()}
    langs = [lang for lang, files in found.items() if files]
    if len(langs) != 1:
        raise FormatError(f"{src}: needs test_NN_* files of one language under tests/: {langs}")
    return langs[0], {f: regular_file(tests_dir, f) for f in found[langs[0]]}  # no links out


def convert(
    src: Path,
    *,
    image: str,
    package: str | None = None,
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
    if package is not None and not PACKAGE_RE.match(package):
        raise FormatError(f"{package!r} is not a Python package name")
    if not IMAGE_RE.match(image) or image == "base":
        raise FormatError(f"{image}: the task image must be pinned by digest")
    expected = meta["environment"]["docker_image"]
    if image.split("@")[0].removeprefix("docker.io/") != expected:
        raise FormatError(f"{image} is not the task's image {expected}")
    language, sources = _targets(src)
    files = list(sources)
    if (package is not None) != (language == "python"):
        raise FormatError(f"--package is needed for a Python task, and only there ({language})")

    dest = (dest_root or REPO_ROOT / "local" / "tasks") / suite / name
    if dest.exists():
        shutil.rmtree(dest)
    for d in ("repo", "hidden", "solution"):
        (dest / d).mkdir(parents=True)
    _base_tree(image, dest / "repo")
    for f in files:
        shutil.copyfile(sources[f], dest / "hidden" / f)
    part = PARTS[language](
        Source(
            image, _image_env(image), files, safe_join(src, "tests/test.sh").read_text(),
            dest / "repo", dest / "hidden", package, file_timeout_s,
        )
    )  # fmt: skip
    shutil.copy2(HERE / part.runner, dest / "hidden" / "run_tests.py")
    (dest / "hidden" / "run_tests.json").write_text(json.dumps(part.run_config, indent=1))
    features: dict[str, list[str]] = {}
    for f in files:  # a target with two test files is one feature
        features.setdefault(f"target-{f[5:7]}", []).extend(part.tests[f])
    (dest / "hidden" / "features.json").write_text(json.dumps({"features": features}, indent=1))
    shutil.copyfile(safe_join(src, "solution/changes.patch"), dest / "solution" / "solution.patch")
    spec = safe_join(src, "instruction.md").read_text()
    additions = SPECS / f"{name}.md"
    spec_note = "instruction.md unchanged"
    if additions.is_file():
        spec = spec.rstrip() + "\n\n" + additions.read_text()
        spec_note = "instruction.md with additions"
    if missing := [x for x in part.spec_must_name if x not in spec]:
        raise FormatError(
            f"the hidden tests import {missing[0]}, which the spec doesn't name: "
            f"add it in {additions} (DESIGN §3.1)"
        )
    (dest / "spec.md").write_text(spec)
    header = [
        f"# Converted by bench/importers/roadmapbench.py from RoadmapBench {full}.",
        f"# Base: the image's /app without .git. Spec: {spec_note}. Each target's",
        "# hidden test file is one feature; the source weights them, the bench's score doesn't.",
        part.header,
    ]
    if additions.is_file():
        header.append(f"# Spec additions: bench/importers/roadmap_specs/{name}.md.")
    doc = {
        "id": name,
        "tier": "L",
        "language": language,
        "source": f"roadmapbench/{full}",
        "split": "dev",
        "image": image,
        "base_sha256": tree_sha256(dest / "repo"),
        "limits": {"wall_minutes": wall_minutes},
        **part.fields,
        "grade": {
            "command": ["python3", "-I", "/work/hidden/run_tests.py"],
            "timeout_s": grade_timeout_s,
            "features": "features.json",
            "fail_to_pass": [t for f in files for t in part.tests[f]],
        },
        "protected_paths": [],
        "tags": ["roadmapbench"],
    }
    (dest / "task.yaml").write_text("\n".join(header) + "\n" + json.dumps(doc, indent=1) + "\n")
    return dest
