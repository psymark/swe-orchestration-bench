"""Arm files: one workflow configuration under test (DESIGN §2, §11)."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path

from bench.data import Fields, load_yaml_hashed
from bench.errors import FormatError, UnsafePathError
from bench.paths import REPO_ROOT, tree_files, tree_sha256, tree_size

ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\[\]-]{0,99}$")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
RUNNERS = ("claude-code", "codex", "command", "fake")
PROBES = ("super_team",)
MAX_COMMAND_BYTES = 8192
MAX_INSTALL_BYTES = 20 << 20

# Never copy these into a trial, whatever an arm file says. Paths are relative to $HOME.
_SECRET_DIRS = (
    ".ssh",
    ".gnupg",
    ".aws",
    ".azure",
    ".kube",
    ".docker",
    ".config/gcloud",
    ".netrc",
    ".git-credentials",
    ".password-store",
    ".local/share/keyrings",
)
# Agent homes: only their skills/ subdirectories may be installed from.
_AGENT_HOMES = (".claude", ".codex")
# Never installed from a skill directory: its git metadata can hold remote credentials (M2).
INSTALL_SKIP = (".git",)


@dataclass(frozen=True)
class ModelCfg:
    model: str
    effort: str | None


@dataclass(frozen=True)
class Install:
    skills: tuple[Path, ...] = ()
    claude_md: Path | None = None
    agents_md: Path | None = None

    def items(self) -> list[tuple[str, Path]]:
        """(name in the trial, source path) pairs, in a stable order."""
        out = [(f"skills/{p.name}", p) for p in self.skills]
        if self.claude_md:
            out.append(("CLAUDE.md", self.claude_md))
        if self.agents_md:
            out.append(("AGENTS.md", self.agents_md))
        return out


@dataclass(frozen=True)
class Arm:
    id: str
    runner: str
    source: Path
    claude: ModelCfg | None = None
    codex: ModelCfg | None = None
    install: Install = field(default_factory=Install)
    invoke: str = ""
    fake_script: Path | None = None
    probes: tuple[str, ...] = ()
    command: tuple[str, ...] = ()  # runner command: argv run in /work/repo, prompt on stdin
    file_sha256: str | None = None  # of the arm file as parsed; None for an arm made in code

    @property
    def uses_codex(self) -> bool:
        """True if `codex` is usable in the trial: such arms get the Codex seccomp profile."""
        return self.runner == "codex" or self.codex is not None

    @property
    def effort(self) -> dict[str, str | None]:
        """The effort of each model block in the arm file, None where the block sets none."""
        blocks = {"claude": self.claude, "codex": self.codex}
        return {name: cfg.effort for name, cfg in blocks.items() if cfg is not None}

    def install_hash(self) -> str:
        h = hashlib.sha256()
        for name, src in self.install.items():
            digest = (
                tree_sha256(src, INSTALL_SKIP)
                if src.is_dir()
                else hashlib.sha256(src.read_bytes()).hexdigest()
            )
            h.update(f"{name}\0{digest}\n".encode())
        return h.hexdigest()


def _model(f: Fields | None) -> ModelCfg | None:
    if f is None:
        return None
    model = f.str("model")
    effort = f.str("effort", required=False)
    f.done()
    if not MODEL_RE.match(model):
        raise FormatError(f"{f.where}.model: not a model name: {model!r}")
    if effort is not None and effort not in EFFORTS:
        raise FormatError(f"{f.where}.effort: must be one of {', '.join(EFFORTS)}")
    return ModelCfg(model, effort)


def check_install_source(p: Path, home: Path | None = None) -> None:
    """Refuse install sources that could carry the user's secrets into a container."""
    home = (home or Path.home()).resolve()
    r = p.resolve()
    if r == Path("/") or r == home or r in home.parents:
        raise UnsafePathError(f"refusing to install {p}: it is / or contains your home directory")
    secrets = REPO_ROOT / "local" / "secrets"
    if r.is_relative_to(secrets) or secrets.is_relative_to(r):
        raise UnsafePathError(f"refusing to install {p}: overlaps local/secrets")
    for d in _SECRET_DIRS:
        s = home / d
        if r.is_relative_to(s) or s.is_relative_to(r):
            raise UnsafePathError(f"refusing to install {p}: overlaps ~/{d}")
    for d in _AGENT_HOMES:
        base = home / d
        if r == base or base in r.parents:
            skills = base / "skills"
            if skills not in r.parents:
                raise UnsafePathError(
                    f"refusing to install {p}: only ~/{d}/skills/<name> is allowed"
                )


def _install_path(where: str, arm_dir: Path, raw: str) -> Path:
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = arm_dir / p
    if p.is_symlink():
        raise UnsafePathError(f"{where}: {raw} is a symlink")
    if not p.exists():
        raise FormatError(f"{where}: {raw} does not exist")
    check_install_source(p)
    return p.resolve()


def load_arm(path: Path) -> Arm:
    path = path.resolve()
    doc, file_sha256 = load_yaml_hashed(path)
    f = Fields(str(path), doc)
    arm_id = f.str("id")
    runner = f.str("runner")
    if not ID_RE.match(arm_id):
        raise FormatError(f"{path}: id must match {ID_RE.pattern}")
    if runner not in RUNNERS:
        raise FormatError(f"{path}: runner must be one of {', '.join(RUNNERS)} (got {runner!r})")
    claude = _model(f.sub("claude", required=False))
    codex = _model(f.sub("codex", required=False))
    invoke = f.str("invoke", required=False, default="")
    probes = tuple(f.str_list("probes", required=False))
    unknown = sorted(set(probes) - set(PROBES))
    if unknown:
        raise FormatError(f"{path}: unknown probe(s) {unknown}; known: {', '.join(PROBES)}")
    command = tuple(f.str_list("command", required=False))
    if command and (
        not command[0]
        or any("\x00" in a or "\n" in a or "\r" in a for a in command)
        or sum(len(a.encode()) for a in command) > MAX_COMMAND_BYTES
    ):
        raise FormatError(f"{path}: command must be a short argument list without line breaks")
    arm_dir = path.parent

    install = Install()
    inst = f.sub("install", required=False)
    if inst is not None:
        skills = []
        for raw in inst.str_list("skills", required=False):
            p = _install_path(f"{inst.where}.skills", arm_dir, raw)
            if not (p.is_dir() and (p / "SKILL.md").is_file()):
                raise FormatError(
                    f"{inst.where}.skills: {raw} is not a skill directory (no SKILL.md)"
                )
            skills.append(p)
        names = [p.name for p in skills]
        if len(set(names)) != len(names):
            raise FormatError(f"{inst.where}.skills: two skills share a directory name")
        md = {}
        for key in ("claude_md", "agents_md"):
            raw = inst.str(key, required=False)
            if raw is not None:
                p = _install_path(f"{inst.where}.{key}", arm_dir, raw)
                if not p.is_file():
                    raise FormatError(f"{inst.where}.{key}: {raw} is not a file")
                md[key] = p
        inst.done()
        install = Install(tuple(skills), md.get("claude_md"), md.get("agents_md"))
        total = 0
        for _, src in install.items():
            total += tree_size(src, INSTALL_SKIP) if src.is_dir() else src.stat().st_size
            if src.is_dir():
                tree_files(src, INSTALL_SKIP)  # refuses symlinks and special files
        if total > MAX_INSTALL_BYTES:
            raise FormatError(
                f"{path}: installed files total {total} bytes (limit {MAX_INSTALL_BYTES})"
            )

    fake_script = None
    fk = f.sub("fake", required=False)
    if fk is not None:
        raw = fk.str("script")
        fk.done()
        fake_script = _install_path(f"{fk.where}.script", arm_dir, raw)
        if not fake_script.is_file():
            raise FormatError(f"{fk.where}.script: {raw} is not a file")
    f.done()

    if runner == "claude-code" and claude is None:
        raise FormatError(f"{path}: runner claude-code needs a claude: {{model: …}} block")
    if runner == "codex" and (codex is None or claude is not None):
        raise FormatError(f"{path}: runner codex needs a codex: {{model: …}} block and no claude:")
    if runner == "fake" and fake_script is None:
        raise FormatError(f"{path}: runner fake needs fake: {{script: …}}")
    if runner != "fake" and fake_script is not None:
        raise FormatError(f"{path}: fake: is only for runner fake")
    if (runner == "command") != bool(command):
        raise FormatError(f"{path}: runner command needs command: [argv…], and only it takes one")
    return Arm(
        arm_id,
        runner,
        path,
        claude,
        codex,
        install,
        invoke,
        fake_script,
        probes,
        command,
        file_sha256,
    )


def find_arm(ref: str) -> Path:
    """An arm by path, or by id from local/arms/, arms/ and examples/arms/ (in that order)."""
    p = Path(ref)
    if p.suffix in (".yaml", ".yml") and p.exists():
        return p
    if not ID_RE.match(ref):
        raise FormatError(f"no arm file {ref!r}")
    for d in ("local/arms", "arms", "examples/arms"):
        cand = REPO_ROOT / d / f"{ref}.yaml"
        if cand.is_file():
            return cand
    raise FormatError(f"no arm named {ref!r} in local/arms/, arms/ or examples/arms/")
