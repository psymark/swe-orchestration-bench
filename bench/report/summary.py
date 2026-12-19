"""The report's numbers (DESIGN §9, §10), as plain data: rendering is bench/report/html.py.

Scores use scored trials only. A trial that ended `quota_stop`, `window_full`, `audit_failed`,
`watchdog_error`, `harness_error`, `setup_error` or `collect_error` is unscored (§5.2, §6): it is
counted per arm by exit reason, with quota stops on their own, and its spend counts. The ones the
arm's agent caused or may have caused (`TrialRow.agent_caused`) are counted apart, with the arm's
score if they had failed, and put a reliability warning on the arm in the headline. A kill
(`timeout`, `dollar_limit`, `window_budget`, `stall`, `disk`, `output_limit`) is scored: it cannot
resolve (§7), and its features accepted and tests passed keep what the tests accepted.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from itertools import combinations

from bench.report import stats
from bench.report.records import LIMITS, LINT_TOOLS, TrialRow
from bench.report.timeline import Timeline

# The built-in arms (§2), in the order the report prefers one as the default baseline.
BUILT_IN_ARMS = ("solo-claude", "solo-codex")


@dataclass(frozen=True)
class Options:
    draws: int = 2000
    seed: int = 20261213
    baseline: str | None = None


def _sum(values) -> float:
    return sum(v for v in values if v is not None)


def common_k(trials: list[TrialRow]) -> int | None:
    """One k for every arm, so pass@k compares: the median number of scored trials per task and
    arm (the lower one of two). Cells with fewer are left out of pass@k and counted."""
    cells = Counter((t.arm, t.task) for t in trials if t.scored)
    if not cells:
        return None
    counts = sorted(cells.values())
    return max(1, counts[(len(counts) - 1) // 2])


def pass_k(scored: list[TrialRow], k: int | None) -> dict | None:
    """pass@k and pass^k (§9) at k, averaged over the tasks with at least k scored trials."""
    per_task: dict[str, list[bool]] = defaultdict(list)
    for t in scored:
        per_task[t.task].append(t.resolved)
    if not per_task or k is None:
        return None
    kept = [v for v in per_task.values() if len(v) >= k]
    at = [stats.pass_at_k(len(v), sum(v), k) for v in kept]
    hat = [stats.pass_hat_k(len(v), sum(v), k) for v in kept]
    return {
        "k": k,
        "tasks": len(kept),
        "dropped": len(per_task) - len(kept),
        "pass_at_k": stats.mean([x for x in at if x is not None]),
        "pass_hat_k": stats.mean([x for x in hat if x is not None]),
    }


def lint_summary(scored: list[TrialRow], bars: dict[str, dict[str, int]]) -> dict:
    out: dict = {}
    for tool in LINT_TOOLS:
        ok = [t for t in scored if (t.lint.get(tool) or {}).get("status") == "ok"]
        new = [t.lint[tool]["new"] for t in ok if t.lint[tool]["new"] is not None]
        with_bar = [t for t in ok if tool in bars.get(t.task, {})]
        above = [t for t in with_bar if (t.lint[tool]["new"] or 0) > bars[t.task][tool]]
        codes: Counter = Counter()
        for t in ok:
            codes.update(t.lint[tool]["by_code"])
        out[tool] = {
            "checked": len(ok),
            "mean_new": stats.mean(new),
            "with_bar": len(with_bar),
            "above_bar": len(above),
            "not_ok": dict(
                Counter(
                    (t.lint.get(tool) or {}).get("status", "missing")
                    for t in scored
                    if (t.lint.get(tool) or {}).get("status") != "ok"
                )
            ),
            "top_codes": codes.most_common(5),
        }
    out["suppressions"] = sum(t.suppressions or 0 for t in scored)
    return out


def arm_summary(
    arm: str,
    trials: list[TrialRow],
    bars: dict[str, dict[str, int]],
    k: int | None = None,
    opts: Options | None = None,
    index: int = 0,
) -> dict:
    opts = opts or Options()
    scored = [t for t in trials if t.scored]
    per_task: dict[str, list[float]] = defaultdict(list)
    for t in scored:
        per_task[t.task].append(t.score)
    # The score weighs each task the same (§10), with a two-stage bootstrap interval.
    score = stats.task_mean(per_task, opts.draws, opts.seed - 1 - index)
    resolved = sum(t.resolved for t in scored)
    feat = [t for t in scored if t.feature_graded]
    feat_shares = [t.features_accepted or 0.0 for t in feat]
    costs = [t.usd for t in scored if t.usd is not None]
    walls = [t.wall_s for t in scored if t.wall_s is not None]
    agent = [t.agent_s for t in scored if t.agent_s is not None]
    judged = [t for t in scored if t.overclaim is not None]
    spend = _sum(t.usd for t in trials)
    by_model: dict[tuple[str, str], dict] = {}
    for t in trials:
        for vendor, toks in t.tokens.items():
            for model, bands in toks.items():
                slot = by_model.setdefault((vendor, model), {"usd": 0.0, "tokens": Counter()})
                for counts in bands.values():
                    slot["tokens"].update(counts)
                slot["usd"] += t.usd_model.get((vendor, model), 0.0)
    exits = Counter(t.exit_reason for t in trials)
    unscored = Counter(t.exit_reason for t in trials if not t.scored)
    caused = [t for t in trials if t.agent_caused]
    if_failed = None
    if caused:
        with_failures = {task: list(v) for task, v in per_task.items()}
        for t in caused:
            with_failures.setdefault(t.task, []).append(0.0)
        if_failed = stats.task_mean(with_failures, 0, 0)[0]
    return {
        "arm": arm,
        "trials": len(trials),
        "scored": len(scored),
        "tasks": len({t.task for t in scored}),
        "resolved": resolved,
        "resolved_share": resolved / len(scored) if scored else None,
        "resolved_ci": stats.wilson(resolved, len(scored)),
        "score": score[0] if score else None,
        "score_ci": (score[1], score[2]) if score and score[1] is not None else None,
        "feature_trials": len(feat),
        "features_accepted": stats.mean(feat_shares),
        "features_accepted_range": (min(feat_shares), max(feat_shares)) if feat_shares else None,
        "tests_passed": stats.mean([t.tests_passed for t in scored if t.tests_passed is not None]),
        "pass_k": pass_k(scored, k),
        "cost_mean": stats.mean(costs),
        "cost_median": stats.median(costs),
        "spend": spend,
        "spend_vendor": {
            v: _sum(t.usd_vendor.get(v) for t in trials) for v in ("anthropic", "openai")
        },
        "cost_per_resolved": spend / resolved if resolved else None,
        "by_model": by_model,
        "wall_mean": stats.mean(walls),
        "wall_median": stats.median(walls),
        "agent_mean": stats.mean(agent),
        "claims_complete": sum(t.claim == "complete" for t in scored),
        "overclaims": sum(t.overclaim is True for t in judged),
        "overclaim_judged": len(judged),
        "overclaim_rate": sum(t.overclaim is True for t in judged) / len(judged)
        if judged
        else None,
        "killed": sum(t.killed for t in scored),
        "tampered": sum(bool(t.tamper_flags) for t in scored),
        "exits": dict(exits),
        "unscored": dict(unscored),
        # A window-mode quota stop after the start counts as agent-caused, not here.
        "quota_stops": sum(t.exit_reason == "quota_stop" and not t.agent_caused for t in trials),
        "agent_caused": len(caused),
        "other_unscored": sum(
            not t.scored and not t.agent_caused and t.exit_reason != "quota_stop" for t in trials
        ),
        # The score if those trials had failed: a bound, not a score.
        "score_if_failed": if_failed,
        # The resolved share if every unscored trial had counted as a failure: a bound.
        "resolved_share_all": resolved / len(trials) if trials else None,
        "lint": lint_summary(scored, bars),
    }


def grid(trials: list[TrialRow], tasks: list[str], arms: list[str]) -> dict:
    cells: dict[tuple[str, str], dict] = {}
    for task in tasks:
        for arm in arms:
            mine = [t for t in trials if t.task == task and t.arm == arm]
            scored = [t for t in mine if t.scored]
            feat = [t.features_accepted or 0.0 for t in scored if t.feature_graded]
            cells[(task, arm)] = {
                "trials": len(mine),
                "scored": len(scored),
                "resolved": sum(t.resolved for t in scored),
                "unscored": len(mine) - len(scored),
                "score": stats.mean([t.score for t in scored]),
                "features_accepted": stats.mean(feat),
            }
    return cells


def pareto(arms: list[dict]) -> set[str]:
    """Arms no other arm beats: at least as high a score for no more cost, better on one. An arm
    with a score of 0 is never on the frontier, however cheap."""
    rows = [(a["arm"], a["cost_mean"], a["score"]) for a in arms]
    rows = [(n, c, s) for n, c, s in rows if c is not None and s is not None]
    front = set()
    for name, c, s in rows:
        if s <= 0:
            continue
        if not any(
            (c2 <= c and s2 >= s) and (c2 < c or s2 > s) for n2, c2, s2 in rows if n2 != name
        ):
            front.add(name)
    return front


METRICS = (
    # key, label, how to read a trial, comparison
    ("score", "score", lambda t: t.score, "difference"),
    ("resolved", "resolved share", lambda t: 1.0 if t.resolved else 0.0, "difference"),
    ("usd", "cost per trial", lambda t: t.usd, "ratio"),
    ("wall", "wall time", lambda t: t.wall_s, "ratio"),
    ("claude_usd", "Claude cost", lambda t: t.usd_vendor.get("anthropic", 0.0), "ratio"),
)


def pick_baseline(
    arms: list[dict], requested: str | None, front: set[str] | None = None
) -> tuple[str | None, str]:
    """(the arm the others are compared with, why it was picked): --baseline, else a built-in
    arm that ran, else the cheapest arm on the frontier (one with a score above 0)."""
    names = [a["arm"] for a in arms]
    if requested is not None and requested in names:
        return requested, "chosen with --baseline"
    scored = {a["arm"] for a in arms if a["scored"]}
    for b in BUILT_IN_ARMS:
        if b in scored:  # a built-in arm with only unscored trials compares with nothing
            return b, "a built-in arm (§2); pick another with --baseline"
    for pool, why in (
        ([a for a in arms if a["arm"] in (front or set())], "the cheapest arm on the frontier"),
        (arms, "the cheapest arm"),
    ):
        costed = [a for a in pool if a["cost_mean"] is not None and a["scored"]]
        if costed:
            cheapest = min(costed, key=lambda a: (a["cost_mean"], a["arm"]))["arm"]
            return cheapest, why + "; pick another with --baseline"
    return (names[0], "the first arm") if names else (None, "")


def comparisons(
    by_arm: dict[str, list[TrialRow]],
    opts: Options,
    baseline: str | None = None,
    cost: dict[str, float | None] | None = None,
) -> list[dict]:
    """Paired comparisons over shared tasks with a bootstrap over tasks (§10), for every pair.
    A is the baseline in its pairs and the cheaper arm in the others, so a difference reads as
    what B gains over A and a ratio as what it costs."""
    cost = cost or {}
    out = []
    for i, pair in enumerate(combinations(sorted(by_arm), 2)):
        if baseline in pair:
            a, b = (baseline, pair[1] if pair[0] == baseline else pair[0])
        else:
            a, b = sorted(pair, key=lambda n: (cost.get(n) is None, cost.get(n) or 0.0, n))
        uses_codex = any("openai" in t.usd_vendor for t in by_arm[a] + by_arm[b])
        row: dict = {"a": a, "b": b, "baseline": baseline in pair, "metrics": {}}
        for j, (key, label, read, kind) in enumerate(METRICS):
            if key == "claude_usd" and not uses_codex:
                continue
            per_task: dict[str, tuple[list[float], list[float]]] = defaultdict(lambda: ([], []))
            for side, arm in enumerate((a, b)):
                for t in by_arm[arm]:
                    v = read(t) if t.scored else None
                    if v is not None:
                        per_task[t.task][side].append(float(v))
            stat = stats.difference if kind == "difference" else stats.ratio
            res = stats.paired_bootstrap(per_task, stat, opts.draws, opts.seed + 1000 * i + j)
            if res is not None:
                row["metrics"][key] = res | {"label": label, "kind": kind}
        if row["metrics"]:
            out.append(row)
    return out


def process_row(t: TrialRow, tl: Timeline | None) -> dict:
    total = sum(t.role_tokens.values())
    st_runs = (t.probe or {}).get("runs") or {}
    roles: Counter = Counter()
    kinds: Counter = Counter()
    findings = fixed = lanes = 0
    # Rounds and superseded attempts come from version 1 checkpoints, checks from version 2; a
    # count no checkpoint of the trial records is None, not 0 (DESIGN §9).
    ver = rev = superseded = checks = None
    for m in st_runs.values():
        roles.update(m["attempts_by_role"])
        kinds.update(m["checks_by_kind"])
        findings += m["findings"]
        fixed += m["findings_by_disposition"].get("fixed", 0)
        lanes += m["lanes"]
        if m["version"] == 2:
            checks = (checks or 0) + m["checks"]
        else:
            ver = max(ver or 0, m["verification_rounds"])
            rev = max(rev or 0, m["review_rounds"])
            superseded = (superseded or 0) + m["attempts_superseded"]
    overhead = None
    if t.runner != "codex" and total:
        overhead = t.role_tokens.get("main", 0) / total
    return {
        "trial": t,
        "workers": tl.workers if tl else None,
        "subagent_types": dict(tl.subagent_types) if tl else {},
        "codex_turns": tl.codex_turns if tl else 0,
        "peak": tl.peak if tl else None,
        "mean_concurrency": tl.mean_concurrency if tl else None,
        "span_s": tl.span_s if tl else None,
        "worker_s": tl.worker_s if tl else None,
        "takeovers": tl.takeovers if tl else None,
        "overhead": overhead,
        "tokens": dict(t.role_tokens),
        "usd_split": dict(t.role_usd),
        "probe": bool(st_runs),
        "unreadable": (t.probe or {}).get("unreadable") or 0,
        "lanes": lanes,
        "attempts_by_role": dict(roles),
        "checks": checks,
        "checks_by_kind": dict(kinds),
        "superseded": superseded,
        "verification_rounds": ver,
        "review_rounds": rev,
        "findings": findings,
        "findings_fixed": fixed,
    }


def process_by_arm(rows: list[dict]) -> dict[str, dict]:
    by: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        if r["trial"].scored:
            by[r["trial"].arm].append(r)
    out = {}
    for arm, rs in by.items():

        def m(key: str, rs: list[dict] = rs) -> float | None:
            return stats.mean([r[key] for r in rs if r[key] is not None])

        out[arm] = {
            "trials": len(rs),
            "workers": m("workers"),
            "peak": m("peak"),
            "mean_concurrency": m("mean_concurrency"),
            "overhead": m("overhead"),
            "takeovers": m("takeovers"),
            "findings": stats.mean([r["findings"] for r in rs if r["probe"]])
            if any(r["probe"] for r in rs)
            else None,
        }
    return out


# What gate 2 of the decision rule freezes (§10.1): {key in TrialRow.setup: label}. The limits are
# compared besides these, each on its own.
ARM_SETUP = {
    "arm_file": "Arm file",
    "effort": "Effort in the arm file",
    "install": "Installed files",
    "install_commits": "Installed files' commits",
    "claude_model": "Claude Code's model",
    "claude_cli": "Claude Code version",
    "codex_cli": "Codex version",
    "models": "Models that ran",
    "bench": "Bench commit",
}
TASK_SETUP = {
    "task_file": "Task file",
    "spec": "Spec",
    "hidden": "Hidden tests",
    "base": "Repository base",
    "image": "Task image",
    "grade_image": "Grading image",
}
# The models that ran can differ with no change to the setup: an agent picks its subagents' models,
# and a trial that ends early may not have used them all yet.
AGENT_CHOSEN = "models"
# The limits a task file sets (watchdog.Limits.for_task). The others come from the options of
# `bench run` or from the bench itself, so they are the same for every task.
TASK_LIMITS = ("usd", "wall_s", "stall_s", "disk_bytes")


def distinct(
    label: str,
    trials: list[TrialRow],
    read: Callable[[TrialRow], str | None],
    none: list[TrialRow] | None = None,
) -> dict:
    """One setup item's distinct values over some trials, the most common first, the trials whose
    record doesn't hold it (never a difference), and the ones it doesn't apply to (`none`)."""
    values: dict[str, list[TrialRow]] = defaultdict(list)
    missing = []
    for t in trials:
        v = read(t)
        if v is None:
            missing.append(t)
        else:
            values[v].append(t)
    return {
        "label": label,
        "values": sorted(values.items(), key=lambda kv: (-len(kv[1]), kv[0])),
        "missing": missing,
        "none": none or [],
        "differs": len(values) > 1,
        "agent_chosen": False,
    }


def setup_items(trials: list[TrialRow], items: dict[str, str]) -> list[dict]:
    out = []
    for key, label in items.items():
        on = [t for t in trials if key in t.setup]
        if on:
            none = [t for t in trials if key not in t.setup]
            x = distinct(label, on, lambda t, k=key: t.setup[k], none)
            out.append(x | {"agent_chosen": key == AGENT_CHOSEN})
    return out


def limit_items(trials: list[TrialRow], label: str, names: list[str]) -> list[dict]:
    """The named limits that every trial recorded with one value, as one item, then each of the
    others. An older record lacks the limits added since: not recorded, so not a difference."""
    unrecorded = sum(t.limits is None for t in trials)
    same, apart = [], []
    for n in names:
        if not any(n in (t.limits or {}) for t in trials):
            continue
        x = distinct(f"Limit {n}", trials, lambda t, n=n: (t.limits or {}).get(n))
        if x["differs"] or len(x["missing"]) > unrecorded:
            apart.append(x)
        else:
            same.append(f"{n} {x['values'][0][0]}")
    text = ", ".join(same) or "none the same in every trial"
    return [distinct(label, trials, lambda t: text if t.limits is not None else None), *apart]


def setup_summary(by_arm: dict[str, list[TrialRow]], tasks: list[str]) -> dict:
    """Did an arm's trials all run the same setup (§10.1, gate 2)? The arm's own items and the
    run's limits are compared over all its trials, and a task's items, the prompt included, only
    among the arm's trials on that task. `across` then compares each task's items, every limit and
    the bench commit over every arm's trials on the task, because two arms that each kept to one
    setup may have had two."""
    run_limits = [n for n in LIMITS if n not in TASK_LIMITS]
    arms = {}
    across: dict[str, list[dict]] = {}
    for arm, mine in by_arm.items():
        per_task = {}
        for task in tasks:
            on = [t for t in mine if t.task == task]
            if on:
                items = setup_items(on, TASK_SETUP | {"prompt": "Prompt"})
                per_task[task] = items + limit_items(on, "Task's limits", list(TASK_LIMITS))
        arms[arm] = {
            "items": setup_items(mine, ARM_SETUP) + limit_items(mine, "Run's limits", run_limits),
            "tasks": per_task,
            "bench_dirty": sum(t.bench_dirty for t in mine),
        }
    for task in tasks:
        on = [t for mine in by_arm.values() for t in mine if t.task == task]
        if len({t.arm for t in on}) > 1:
            items = setup_items(on, {"bench": ARM_SETUP["bench"]} | TASK_SETUP)
            items += limit_items(on, "Limits", list(LIMITS))
            across[task] = [x for x in items if x["differs"]]
    return {"arms": arms, "across": {task: x for task, x in across.items() if x}}


def summarize(
    trials: list[TrialRow],
    bars: dict[str, dict[str, int]],
    timelines: dict[tuple[str, str], Timeline | None],
    opts: Options,
) -> dict:
    by_arm: dict[str, list[TrialRow]] = defaultdict(list)
    for t in trials:
        by_arm[t.arm].append(t)
    arms = sorted(by_arm)
    tasks = sorted({t.task for t in trials})
    k = common_k(trials)
    summaries = [arm_summary(a, by_arm[a], bars, k, opts, i) for i, a in enumerate(arms)]
    front = pareto(summaries)
    baseline, why = pick_baseline(summaries, opts.baseline, front)
    cost = {a["arm"]: a["cost_mean"] for a in summaries}
    proc = [process_row(t, timelines.get(t.key)) for t in trials]
    return {
        "arms": summaries,
        "arm_names": arms,
        "tasks": tasks,
        "feature_tasks": sorted({t.task for t in trials if t.feature_graded}),
        "grid": grid(trials, tasks, arms),
        "pareto": front,
        "baseline": baseline,
        "baseline_why": why,
        "k": k,
        "comparisons": comparisons(by_arm, opts, baseline, cost),
        "setup": setup_summary(by_arm, tasks),
        "process": proc,
        "process_by_arm": process_by_arm(proc),
        "to_read": [t for t in trials if t.failed or t.overclaim is True or not t.scored],
        "bars": bars,
        "exit_reasons": sorted({t.exit_reason for t in trials}),
        "draws": opts.draws,
    }
