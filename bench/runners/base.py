"""What a runner tells the trial: egress allowlist, environment, seeds and preflight checks."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class RunnerSpec:
    allowlist: list[str]
    env: dict[str, str]
    secrets: list[str] = field(default_factory=list)  # values to redact from every artifact
    preflight: list[str] = field(default_factory=lambda: ["env"])
    seed_claude: dict[str, Path] = field(default_factory=dict)  # name in CLAUDE_CONFIG_DIR → src
    seed_codex: dict[str, Path] = field(default_factory=dict)
    fake_script: bytes | None = None
    command: tuple[str, ...] = ()  # the command runner's argv (DESIGN §2)
    # The Codex bench login (DESIGN §5.1): files written into the trial's CODEX_HOME, and the
    # master a refreshed auth.json may replace.
    codex_files: dict[str, bytes] = field(default_factory=dict)
    codex_master: Path | None = None


def install_seeds(install_items: list[tuple[str, Path]]) -> dict[str, Path]:
    return dict(install_items)
