"""The `super_team` probe (DESIGN §9): process metrics from `.super-team/<run>/state.yaml`.

The state file is the implementation super team's checkpoint, in one of two formats (DESIGN §9):

- **Version 1** (the skill until 2026-12-14): lanes, attempts (builders, verifiers, reviewers, with
  `superseded_by`), review rounds and findings with a `disposition`.
- **Version 2** (`version: 2`, the skill since): `work` items (one per deliverable, with an owner),
  `checks` (lane verification, integration, review, automated) and findings with a free-text
  `status`. It records no attempts or rounds, so those counts are None, not 0.

The agent writes it, so it is parsed as untrusted YAML: size-limited, safe_load semantics, and no
anchors or aliases, which keeps a small document from expanding into a huge one when its values
are walked.
"""

from __future__ import annotations

import re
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


def _word(value: object) -> str:
    """A version 2 status as its leading word: "fixed+rechecked" and "fixed by lead" are "fixed"."""
    if not isinstance(value, str):
        return "unknown"
    m = re.match(r"[a-z]+", value[:200].strip().lower())
    return m.group()[:40] if m else "unknown"


# A version 2 check's free-text kind, by the first of these its text contains (DESIGN §9).
CHECK_KINDS = (
    ("integrat", "integration"),
    ("review", "review"),
    ("verif", "lane verification"),
    ("automat", "automated"),
)


# A version 2 check with one of these status words hasn't run: checks are recorded when they are
# selected, as pending, and an omitted one as skipped or blocked (the skill's checkpoints.md).
NOT_RUN = ("pending", "skipped", "blocked")


def check_kind(value: object) -> str:
    text = value[:200].lower() if isinstance(value, str) else ""
    return next((kind for key, kind in CHECK_KINDS if key in text), "other")


def version(doc: dict) -> int:
    """2 for the skill's current format, 1 for its first. A file without `version` is read by its
    shape: `work` without `lanes` is version 2."""
    v = doc.get("version")
    if type(v) is int and v in (1, 2):
        return v
    return 2 if "work" in doc and "lanes" not in doc else 1


def run_metrics(doc: dict) -> dict:
    if version(doc) == 2:
        return _v2_metrics(doc)
    lanes, attempts, findings = (
        _items(doc, "lanes"),
        _items(doc, "attempts"),
        _items(doc, "findings"),
    )
    review = doc.get("review") if isinstance(doc.get("review"), dict) else {}
    return {
        "version": 1,
        "phase": _label(doc.get("phase")),
        "blocked": doc.get("blocker") not in (None, "", {}),
        "lanes": len(lanes),
        "lanes_by_status": dict(Counter(_label(x.get("status")) for x in lanes)),
        "verification_rounds": max((_int(x.get("verification_round")) for x in lanes), default=0),
        "review_rounds": _int(review.get("round")),
        "attempts": len(attempts),
        "attempts_by_role": dict(Counter(_label(x.get("role")) for x in attempts)),
        "attempts_superseded": sum(1 for x in attempts if x.get("superseded_by") not in (None, "")),
        "checks": None,
        "checks_by_status": {},
        "checks_by_kind": {},
        "findings": len(findings),
        "findings_by_disposition": dict(Counter(_label(x.get("disposition")) for x in findings)),
    }


def _v2_metrics(doc: dict) -> dict:
    """A version 2 checkpoint in version 1's terms where they match: a work item is a lane and a
    finding's status word is its disposition. Checks count by kind once they have run. Attempts
    and rounds aren't recorded: None."""
    work, checks, findings = _items(doc, "work"), _items(doc, "checks"), _items(doc, "findings")
    status = _word(doc.get("status"))
    return {
        "version": 2,
        "phase": status,
        "blocked": status == "blocked" or doc.get("blocker") not in (None, "", {}),
        "lanes": len(work),
        "lanes_by_status": dict(Counter(_word(x.get("status")) for x in work)),
        "verification_rounds": None,
        "review_rounds": None,
        "attempts": None,
        "attempts_by_role": {},
        "attempts_superseded": None,
        "checks": len(checks),
        "checks_by_status": dict(Counter(_word(x.get("status")) for x in checks)),
        "checks_by_kind": dict(
            Counter(
                check_kind(x.get("kind")) for x in checks if _word(x.get("status")) not in NOT_RUN
            )
        ),
        "findings": len(findings),
        "findings_by_disposition": dict(Counter(_word(x.get("status")) for x in findings)),
    }


def _agent(item: dict) -> str | None:
    """The agent an item names: `agent_id` (version 1), or `agent_id`, `agent` or `agent ID`, which
    version 2's template leaves to the writer."""
    for key in ("agent_id", "agent", "agent ID"):
        agent = item.get(key)
        if isinstance(agent, str) and 0 < len(agent) <= 100:
            return agent
    return None


def attempt_agents(doc: dict, limit: int = 2000) -> dict[str, str]:
    """agent_id → a label for the workers the checkpoint names, to label the report's Gantt bars
    (DESIGN §9): "role lane" for a version 1 attempt, "owner id" for a version 2 work item and
    "kind requirement" for a version 2 check. Labels are bounded; the report escapes them."""
    out = {}
    if version(doc) == 2:
        for item in _items(doc, "work")[:limit]:
            agent = _agent(item)
            if agent:
                out[agent] = _join(_label(item.get("owner")), item.get("id"))
        for item in _items(doc, "checks")[:limit]:
            agent = _agent(item)
            if agent:
                target = item.get("requirement") or item.get("id")
                out[agent] = _join(check_kind(item.get("kind")), target)
        return out
    for att in _items(doc, "attempts")[:limit]:
        agent = att.get("agent_id")
        if isinstance(agent, str) and 0 < len(agent) <= 100:
            lane = att.get("lane_or_lens")
            role = _label(att.get("role"))
            out[agent] = f"{role} {_label(lane)}" if isinstance(lane, str) else role
    return out


def _join(first: str, second: object) -> str:
    return f"{first} {_label(second)}" if isinstance(second, str) else first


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
