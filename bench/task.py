"""Task directories (DESIGN §3.4). Everything here is untrusted data, parsed as data only."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from bench.arm import ID_RE
from bench.data import Fields, load_json, load_yaml_hashed
from bench.errors import FormatError, UnsafePathError
from bench.paths import REPO_ROOT, check_relative, safe_join, tree_files, tree_sha256

TIERS = ("S", "M", "L", "XL")
SPLITS = ("dev", "holdout")
# `base` is the bench's own base image (authored toy tasks). Anything else must be pinned by digest.
IMAGE_RE = re.compile(r"^(base|[a-z0-9][a-z0-9._/:-]{0,200}@sha256:[0-9a-f]{64})$")
# Printable ASCII with no space at either end, because pytest ids carry parameters such as
# `[1 MB-<lambda>]`.
# Selectors are compared with test ids. The NL2Repo runner also passes their file parts to pytest
# in the grading container, so its importer refuses any id that starts with `-`.
SELECTOR_RE = re.compile(r"^[!-~]([ -~]{0,498}[!-~])?$")
FEATURE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
ENV_PATH_RE = re.compile(r"^/[A-Za-z0-9_./-]{1,200}$")
# A directory of repo/, relative to it, or `.` for repo/ itself. No part may start with a dot, so
# no `..`, and the characters are safe in a Dockerfile ENV line and a PYTHONPATH.
_PART = r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}"
PYTHON_PATH_RE = re.compile(rf"^(\.|{_PART}(/{_PART}){{0,9}})\Z")
MAX_PYTHON_PATH = 8
MAX_SPEC_BYTES = 256 << 10
MAX_FEATURES_BYTES = 16 << 20
MAX_FEATURES = 5000
MAX_FEATURE_SELECTORS = 200_000


@dataclass(frozen=True)
class GradeCfg:
    command: tuple[str, ...]
    timeout_s: int
    fail_to_pass: tuple[str, ...]
    pass_to_pass: tuple[str, ...]
    # Feature id -> its test selectors, from grade.features (DESIGN §3.4). Empty when not graded
    # by feature.
    features: tuple[tuple[str, tuple[str, ...]], ...] = ()
    # A separate grading image, such as a source's verifier image. None: the task image.
    image: str | None = None


@dataclass(frozen=True)
class TaskLimits:
    """Per-trial limits (DESIGN §7). Unset values take the watchdog's defaults."""

    usd_equiv: float | None = None  # the dollar limit: Claude + Codex, API-equivalent dollars
    stall_minutes: int | None = None
    disk_gb: float | None = None


@dataclass(frozen=True)
class Task:
    id: str
    suite: str
    root: Path
    tier: str
    language: str
    source: str
    split: str
    image: str
    base_sha256: str
    file_sha256: str  # of task.yaml as parsed
    hidden_sha256: str  # of hidden/, taken before its features file is read
    spec_sha256: str  # of spec.md as read
    wall_minutes: int
    grade: GradeCfg
    protected_paths: tuple[str, ...]
    tags: tuple[str, ...]
    spec: str
    limits: TaskLimits = TaskLimits()
    # Directories put on PATH in the image derived from a task's own image (DESIGN §4.1).
    env_path: tuple[str, ...] = ()
    # The import roots: directories of repo/ that make up PYTHONPATH in the derived images, and
    # that lint looks in for packages (DESIGN §3.4, §4.1). `.` is the repository itself.
    python_path: tuple[str, ...] = (".",)

    @property
    def ref(self) -> str:
        return f"{self.suite}/{self.id}"

    @property
    def repo_dir(self) -> Path:
        return self.root / "repo"

    @property
    def hidden_dir(self) -> Path:
        return self.root / "hidden"

    @property
    def solution_dir(self) -> Path:
        return self.root / "solution"


def load_task(root: Path, *, verify_hash: bool = True) -> Task:
    root = root.resolve()
    # Check the original entries before resolving them. A link can cross the repo/hidden
    # boundary without ever leaving the task directory.
    for name in ("task.yaml", "spec.md", "repo", "hidden"):
        entry = root / name
        if entry.is_symlink():
            raise UnsafePathError(f"symlinked task entry: {entry}")
        if name in ("task.yaml", "spec.md") and not entry.is_file():
            raise FormatError(f"{entry}: expected a regular file")
    doc, file_sha256 = load_yaml_hashed(safe_join(root, "task.yaml"))
    f = Fields(str(root / "task.yaml"), doc)
    task_id = f.str("id")
    if not ID_RE.match(task_id):
        raise FormatError(f"{f.where}: id must match {ID_RE.pattern}")
    if task_id != root.name:
        raise FormatError(f"{f.where}: id {task_id!r} must equal the directory name {root.name!r}")
    tier = f.str("tier")
    if tier not in TIERS:
        raise FormatError(f"{f.where}: tier must be one of {', '.join(TIERS)}")
    language = f.str("language")
    source = f.str("source")
    split = f.str("split", required=False, default="dev")
    if split not in SPLITS:
        raise FormatError(f"{f.where}: split must be dev or holdout")
    image = f.str("image")
    if not IMAGE_RE.match(image):
        raise FormatError(f"{f.where}: image must be 'base' or name@sha256:<digest>")
    base_sha256 = f.str("base_sha256")
    if not re.fullmatch(r"[0-9a-f]{64}", base_sha256):
        raise FormatError(f"{f.where}: base_sha256 must be 64 hex digits")
    # `limits` was called `budgets` before the glossary; older task files still load.
    b = f.sub("budgets" if "budgets" in f.doc and "limits" not in f.doc else "limits")
    wall = b.int("wall_minutes")
    limits = TaskLimits(
        b.num("usd_equiv", required=False),
        b.int("stall_minutes", required=False),
        b.num("disk_gb", required=False),
    )
    b.done()
    if not 1 <= wall <= 24 * 60:
        raise FormatError(f"{f.where}: limits.wall_minutes out of range")
    if limits.usd_equiv is not None and not 0 < limits.usd_equiv <= 10_000:
        raise FormatError(f"{f.where}: limits.usd_equiv out of range")
    if limits.stall_minutes is not None and not 1 <= limits.stall_minutes <= 24 * 60:
        raise FormatError(f"{f.where}: limits.stall_minutes out of range")
    if limits.disk_gb is not None and not 0 < limits.disk_gb <= 1000:
        raise FormatError(f"{f.where}: limits.disk_gb out of range")

    g = f.sub("grade")
    command = g.str_list("command")
    timeout_s = g.int("timeout_s")
    f2p = g.str_list("fail_to_pass")
    p2p = g.str_list("pass_to_pass", required=False)
    features_rel = g.str("features", required=False)
    grade_image = g.str("image", required=False)
    g.done()
    if grade_image is not None and not IMAGE_RE.match(grade_image):
        raise FormatError(f"{g.where}.image must be 'base' or name@sha256:<digest>")
    env_path = tuple(f.str_list("env_path", required=False))
    for d in env_path:
        if not ENV_PATH_RE.match(d) or ".." in d.split("/"):
            raise FormatError(f"{f.where}: env_path entries must be absolute directories")
    python_path = tuple(f.str_list("python_path", required=False)) or (".",)
    if len(python_path) > MAX_PYTHON_PATH or len(set(python_path)) != len(python_path):
        raise FormatError(f"{f.where}: python_path needs 1 to {MAX_PYTHON_PATH} distinct entries")
    for d in python_path:
        if not PYTHON_PATH_RE.match(d):
            raise FormatError(f"{f.where}: python_path entries must be directories of repo/")
    if python_path != (".",) and image == "base":
        raise FormatError(f"{f.where}: python_path needs the task's own image (DESIGN §4.1)")
    if python_path != (".",) and language != "python":
        raise FormatError(f"{f.where}: python_path is for Python tasks (DESIGN §3.4)")
    if not command or any("\x00" in c or "\n" in c for c in command):
        raise FormatError(f"{g.where}.command: must be a non-empty argument list")
    if not 1 <= timeout_s <= 3600:
        raise FormatError(f"{g.where}.timeout_s out of range")
    if not f2p:
        raise FormatError(f"{g.where}.fail_to_pass must not be empty")
    for s in f2p + p2p:
        if not SELECTOR_RE.match(s):
            raise FormatError(f"{g.where}: bad test selector {s!r}")
    protected = tuple(check_relative(p) for p in f.str_list("protected_paths", required=False))
    tags = tuple(f.str_list("tags", required=False))
    f.done()

    for d in ("repo", "hidden"):
        p = safe_join(root, d)
        if not p.is_dir():
            raise FormatError(f"{root}: missing {d}/")
        tree_files(p)  # refuses symlinks and special files
    for d in python_path:  # after tree_files, so no part of the path is a link
        if not safe_join(root / "repo", d).is_dir():
            raise FormatError(f"{f.where}: python_path entry {d!r} is not a directory of repo/")
    hidden_sha256 = tree_sha256(root / "hidden")
    features = _load_features(root, features_rel) if features_rel is not None else ()
    spec_path = safe_join(root, "spec.md")
    if spec_path.stat().st_size > MAX_SPEC_BYTES:
        raise FormatError(f"{spec_path}: larger than {MAX_SPEC_BYTES} bytes")
    spec_bytes = spec_path.read_bytes()  # read once, so the hash is of the spec the agent gets
    spec = spec_bytes.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    if verify_hash:
        actual = tree_sha256(root / "repo")
        if actual != base_sha256:
            raise FormatError(
                f"{root}: repo/ hash {actual} does not match base_sha256 {base_sha256}"
            )
    return Task(
        task_id,
        root.parent.name,
        root,
        tier,
        language,
        source,
        split,
        image,
        base_sha256,
        file_sha256,
        hidden_sha256,
        hashlib.sha256(spec_bytes).hexdigest(),
        wall,
        GradeCfg(tuple(command), timeout_s, tuple(f2p), tuple(p2p), features, grade_image),
        protected,
        tags,
        spec,
        limits,
        env_path,
        python_path,
    )


def _load_features(root: Path, rel: str) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Read grade.features: a JSON file under hidden/ mapping feature ids to test selectors."""
    where = f"{root / 'task.yaml'}: grade.features"
    hidden = safe_join(root, "hidden")
    path = safe_join(hidden, check_relative(rel))
    if not path.is_file():
        raise FormatError(f"{where}: {rel!r} must be a regular file under hidden/")
    doc = load_json(path, MAX_FEATURES_BYTES)
    table = doc.get("features") if isinstance(doc, dict) and set(doc) == {"features"} else None
    if not isinstance(table, dict):
        raise FormatError(f'{where}: expected {{"features": {{"<id>": ["<selector>", ...]}}}}')
    if not 1 <= len(table) <= MAX_FEATURES:
        raise FormatError(f"{where}: needs 1 to {MAX_FEATURES} features")
    out, count = [], 0
    for fid, selectors in table.items():
        if not FEATURE_ID_RE.match(fid):
            raise FormatError(f"{where}: bad feature id {fid[:120]!r}")
        if not isinstance(selectors, list) or not selectors:
            raise FormatError(f"{where}: feature {fid!r} needs a non-empty list of selectors")
        count += len(selectors)
        if count > MAX_FEATURE_SELECTORS:
            raise FormatError(f"{where}: more than {MAX_FEATURE_SELECTORS} selectors")
        for s in selectors:
            if not isinstance(s, str) or not SELECTOR_RE.match(s):
                raise FormatError(f"{where}: feature {fid!r} has a bad selector {str(s)[:120]!r}")
        out.append((fid, tuple(selectors)))
    return tuple(out)


def find_task(ref: str) -> Path:
    """A task by directory path, or by <suite>/<id> under tasks/ or local/tasks/."""
    p = Path(ref)
    if (p / "task.yaml").is_file():
        return p
    parts = ref.split("/")
    if len(parts) != 2 or not all(ID_RE.match(x) for x in parts):
        raise FormatError(f"no task {ref!r} (use <suite>/<id> or a task directory)")
    for base in ("local/tasks", "tasks"):
        cand = REPO_ROOT / base / parts[0] / parts[1]
        if (cand / "task.yaml").is_file():
            return cand
    raise FormatError(f"no task {ref!r} under tasks/ or local/tasks/")
