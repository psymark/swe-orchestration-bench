"""The `super_team` probe (DESIGN §9): process metrics from `.super-team/<run>/state.yaml`.

The state file is the implementation super team's checkpoint: lanes, attempts (builders,
verifiers, reviewers, with `superseded_by`) and findings. The agent writes it, so it is parsed as
untrusted YAML: size-limited, safe_load semantics, and no anchors or aliases, which keeps a small
document from expanding into a huge one when its values are walked.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import yaml

MAX_FILE = 1 << 20
MAX_FILES = 20
MAX_NODES = 200_000


class _NoAliasLoader(yaml.SafeLoader):
    nodes = 0

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent) or getattr(self.peek_event(), "anchor", None):
            raise yaml.YAMLError("anchors and aliases are not allowed in state files")
        self.nodes += 1
        if self.nodes > MAX_NODES:
            raise yaml.YAMLError("state file has too many nodes")
        return super().compose_node(parent, index)


def load(path: Path) -> dict | None:
    if not path.is_file() or path.is_symlink() or path.stat().st_size > MAX_FILE:
        return None
    try:
        loader = _NoAliasLoader(path.read_text(encoding="utf-8"))  # a SafeLoader subclass
        try:
            doc = loader.get_single_data()
        finally:
            loader.dispose()
    except (yaml.YAMLError, UnicodeDecodeError, RecursionError, ValueError, OverflowError):
        # SafeLoader raises plain ValueError for bad implicit dates and tagged scalars (!!int x).
        return None
    return doc if isinstance(doc, dict) else None


def _items(doc: dict, key: str) -> list[dict]:
    value = doc.get(key)
    return [x for x in value if isinstance(x, dict)] if isinstance(value, list) else []


def _label(value: object) -> str:
    return value[:40] if isinstance(value, str) else "unknown"


def _int(value: object) -> int:
    return value if type(value) is int and 0 <= value < 1 << 31 else 0


def run_metrics(doc: dict) -> dict:
    lanes, attempts, findings = (
        _items(doc, "lanes"),
        _items(doc, "attempts"),
        _items(doc, "findings"),
    )
    review = doc.get("review") if isinstance(doc.get("review"), dict) else {}
    return {
        "phase": _label(doc.get("phase")),
        "blocked": doc.get("blocker") not in (None, "", {}),
        "lanes": len(lanes),
        "lanes_by_status": dict(Counter(_label(x.get("status")) for x in lanes)),
        "verification_rounds": max((_int(x.get("verification_round")) for x in lanes), default=0),
        "review_rounds": _int(review.get("round")),
        "attempts": len(attempts),
        "attempts_by_role": dict(Counter(_label(x.get("role")) for x in attempts)),
        "attempts_superseded": sum(1 for x in attempts if x.get("superseded_by") not in (None, "")),
        "findings": len(findings),
        "findings_by_disposition": dict(Counter(_label(x.get("disposition")) for x in findings)),
    }


def attempt_agents(doc: dict, limit: int = 2000) -> dict[str, str]:
    """agent_id → "role lane" for the attempts that name their agent, to label the report's
    Gantt bars (DESIGN §9). Labels are bounded; the report escapes them."""
    out = {}
    for att in _items(doc, "attempts")[:limit]:
        agent = att.get("agent_id")
        if isinstance(agent, str) and 0 < len(agent) <= 100:
            lane = att.get("lane_or_lens")
            role = _label(att.get("role"))
            out[agent] = f"{role} {_label(lane)}" if isinstance(lane, str) else role
    return out


def metrics(collected: Path) -> dict:
    """Metrics for each collected state file (collect.py copies them under probes/super-team)."""
    root = collected / "probes" / "super-team"
    runs, unreadable = {}, 0
    paths = sorted(root.glob("*/state.yaml")) if root.is_dir() else []
    for path in paths[:MAX_FILES]:
        doc = load(path)
        if doc is None:
            unreadable += 1
            continue
        runs[path.parent.name[:80]] = run_metrics(doc)
    return {"runs": runs, "unreadable": unreadable, "found": len(paths)}
