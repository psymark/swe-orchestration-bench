"""`bench task validate`: validation, the part of DESIGN §3.6 that needs no model.

The task's reference solution is graded --tries times, and an empty patch once. A usable task
resolves, or for a feature-graded task accepts every feature, under the reference solution;
scores nothing under the empty patch, which leaves the repository untouched; and gives every test
the same outcome on every try of the reference solution.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime

from bench.arm import load_arm
from bench.paths import REPO_ROOT
from bench.task import Task
from bench.trial import Trial, TrialOptions, new_run_id

NOOP_ARM = REPO_ROOT / "tasks" / "security" / "arms" / "fake-noop.yaml"


def _summary(out: dict) -> dict:
    g = out["grade"]
    feats = g.get("features") or {}
    return {
        "resolved": g["resolved"],
        "tests_passed": g["tests_passed"],
        "features_accepted": feats.get("score"),
        "features_failed": feats.get("failed"),
        "apply": g["apply"],
        "timed_out": g["timed_out"],
        "grader_seconds": g.get("grader_seconds"),
        "f2p": {k: g["fail_to_pass"][k] for k in ("total", "passed")},
        "f2p_unmatched": len(g["fail_to_pass"]["unmatched_selectors"]),
        "lint": {
            t: {k: (out.get("lint") or {}).get(t, {}).get(k) for k in ("status", "new_total")}
            for t in ("ruff", "mypy")
        },
    }


def _outcomes(g: dict) -> dict[str, str]:
    """Each graded test that didn't pass, and each selector nothing matched."""
    out: dict[str, str] = {}
    for kind in ("fail_to_pass", "pass_to_pass"):
        out |= {f"{kind}:{t}": s for t, s in g[kind]["failed_statuses"].items()}
        out |= {f"{kind}:{t}": "unmatched" for t in g[kind]["unmatched_selectors"]}
    return out


def _passes(g: dict) -> bool:
    """Resolved, or for a feature-graded task every feature accepted."""
    return bool(g["resolved"] or (g.get("features") or {}).get("score") == 1.0)


def _counts(g: dict) -> dict:
    return {
        kind: (g[kind]["total"], g[kind]["passed"]) for kind in ("fail_to_pass", "pass_to_pass")
    }


def validate(task: Task, tries: int = 2, keep_raw: bool = False) -> dict:
    run_id = "validate-" + new_run_id()
    arm = load_arm(NOOP_ARM)
    patch = (task.solution_dir / "solution.patch").read_bytes()
    report: dict = {"task": task.ref, "run_id": run_id, "started_at": datetime.now(UTC).isoformat()}
    reference_tries = []
    for i in range(tries):
        t0 = time.time()
        trial = Trial(arm, task, run_id=run_id, opts=TrialOptions(keep_raw=keep_raw))
        out = trial.grade_only(patch)
        reference_tries.append(out)
        print(f"reference solution {i + 1}/{tries}: {json.dumps(_summary(out))[:600]} "
              f"({time.time() - t0:.0f} s)", flush=True)  # fmt: skip
    t0 = time.time()
    untouched = Trial(arm, task, run_id=run_id, opts=TrialOptions(keep_raw=keep_raw)).grade_only(
        b""
    )
    print(
        f"untouched: {json.dumps(_summary(untouched))[:600]} ({time.time() - t0:.0f} s)", flush=True
    )
    first = reference_tries[0]["grade"]
    failing = sorted(
        t for t in first["fail_to_pass"]["failed"] + first["fail_to_pass"]["unmatched_selectors"]
    )
    # Every try must agree on every test it graded, fail-to-pass and pass-to-pass alike.
    outcomes = [_outcomes(o["grade"]) for o in reference_tries]
    flaky: set[str] = set()
    for other in outcomes[1:]:
        flaky |= {t for t in set(outcomes[0]) | set(other) if outcomes[0].get(t) != other.get(t)}
    report.update(
        {
            "reference": [_summary(o) for o in reference_tries],
            "untouched": _summary(untouched),
            "reference_failing_sample": failing[:200],
            "flaky_sample": sorted(flaky)[:200],
            "results": {
                "reference_passes": all(_passes(o["grade"]) for o in reference_tries),
                "untouched_fails": not untouched["grade"]["resolved"]
                and (untouched["grade"].get("features") or {}).get("accepted", 0) == 0,
                "no_flakes": not flaky
                and len({json.dumps(_counts(o["grade"])) for o in reference_tries}) == 1,
            },
        }
    )
    out_dir = REPO_ROOT / "local" / "validation"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{task.suite}-{task.id}-{run_id}.json"
    path.write_text(json.dumps(report, indent=1))
    report["path"] = str(path)
    return report
