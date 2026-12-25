"""`bench arm new`: write an arm file for a skill, for the user to edit (DESIGN §11, §12)."""

from __future__ import annotations

import json
import os
from pathlib import Path

from bench.arm import ID_RE, Arm, check_install_source, load_arm
from bench.errors import BenchError, FormatError
from bench.paths import REPO_ROOT

# Runner → the model block it needs and the built-in arm whose model and effort a new arm copies,
# so that it differs from its baseline only in the workflow.
BASELINES = {"claude-code": ("claude", "solo-claude"), "codex": ("codex", "solo-codex")}


def _shown(path: Path) -> str:
    """`~/…` for a path in the home directory: shorter, and it doesn't name the user."""
    home = Path.home().resolve()
    return f"~/{path.relative_to(home)}" if path.is_relative_to(home) else str(path)


def _quoted(text: str) -> str:
    # A JSON string is also a YAML double-quoted scalar. The new file is loaded before it's kept.
    return json.dumps(text, ensure_ascii=False)


def _block(name: str, arm_id: str) -> str:
    arm = load_arm(REPO_ROOT / "arms" / f"{arm_id}.yaml")
    cfg = getattr(arm, name)
    effort = f", effort: {cfg.effort}" if cfg.effort else ""
    return f"{name}: {{ model: {_quoted(cfg.model)}{effort} }}"


def _skill_dir(raw: Path) -> Path:
    """The skill's real directory. Skills are often linked into ~/.claude/skills, and the loader
    refuses a link, so the arm file names the directory the link points to."""
    path = raw.expanduser().resolve()
    check_install_source(path)
    if not (path / "SKILL.md").is_file():
        raise FormatError(f"{raw} is not a skill directory (no SKILL.md)")
    return path


def create(arm_id: str, skill: Path, runner: str = "claude-code") -> Arm:
    """Write local/arms/<arm_id>.yaml and return it loaded. Never overwrites a file."""
    try:
        return _create(arm_id, skill, runner)
    except (OSError, RuntimeError, UnicodeError) as e:  # an unreadable path, a link loop, ~nobody
        raise BenchError(f"cannot create arm {arm_id!r}: {e}") from None


def _create(arm_id: str, skill: Path, runner: str) -> Arm:
    if not ID_RE.fullmatch(arm_id):
        raise FormatError(f"arm id {arm_id!r} must match {ID_RE.pattern}")
    if (REPO_ROOT / "arms" / f"{arm_id}.yaml").exists():
        raise BenchError(f"{arm_id} is a built-in arm: choose another id")
    src = _skill_dir(skill)
    lines = [
        "# Written by `bench arm new`. Check the model, the effort and the invoke line, which goes",
        "# above the task's spec in the prompt.",
        f"id: {_quoted(arm_id)}",
        f"runner: {runner}",
        _block(*BASELINES[runner]),
    ]
    if runner == "claude-code":
        lines += [
            "# If the workflow starts Codex workers, it needs a Codex login and this block too:",
            f"# {_block(*BASELINES['codex'])}",
        ]
    lines += [
        "install:",
        f"  skills: [{_quoted(_shown(src))}]",
        f"invoke: {_quoted(f'Use the {src.name} skill to implement the spec below.')}",
    ]
    data = ("\n".join(lines) + "\n").encode()

    dest = REPO_ROOT / "local" / "arms" / f"{arm_id}.yaml"
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        raise BenchError(f"{dest} already exists: edit it, or choose another id") from None
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        return load_arm(dest)  # the checks `bench run` makes, such as links inside the skill
    except BaseException:
        dest.unlink()
        raise
