"""The report's numbers (DESIGN §9, §10), as plain data: rendering is bench/report/html.py.

Scores use scored trials only. A trial that ended `quota`, `rate_limited`, `audit_failed`,
`watchdog_error`, `harness_error`, `setup_error` or `collect_error` says nothing about the arm
(§5.2, §6): it is counted per arm by exit reason, with quota stops on their own, and its spend
counts. A watchdog kill (`timeout`, `budget`, `stall`, `disk`, `output_limit`) is scored: it
cannot resolve (§7), and its feature and partial scores keep what the tests accepted.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from itertools import combinations

from bench.report import stats
from bench.report.records import LINT_TOOLS, UNSCORED, TrialRow
from bench.report.timeline import Timeline


@dataclass(frozen=True)
class Options:
    draws: int = 2000
    seed: int = 20261213
    baseline: str | None = None


def _sum(values) -> float:
    return sum(v for v in values if v is not None)


def pass_k(scored: list[TrialRow]) -> dict | None:
    """pass@k and pass^k (§9), averaged over tasks, at the largest k every task reaches."""
    per_task: dict[str, list[bool]] = defaultdict(list)
    for t in scored:
        per_task[t.task].append(t.resolved)
    if not per_task:
        return None
    k = min(len(v) for v in per_task.values())
    at = [stats.pass_at_k(len(v), sum(v), k) for v in per_task.values()]
    hat = [stats.pass_hat_k(len(v), sum(v), k) for v in per_task.values()]
    return {
        "k": k,
        "tasks": len(per_task),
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


def arm_summary(arm: str, trials: list[TrialRow], bars: dict[str, dict[str, int]]) -> dict:
    scored = [t for t in trials if t.scored]
    resolved = sum(t.resolved for t in scored)
    feat = [t for t in scored if t.feature_graded]
    feat_scores = [t.feature_score or 0.0 for t in feat]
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
    return {
        "arm": arm,
        "trials": len(trials),
        "scored": len(scored),
        "tasks": len({t.task for t in scored}),
        "resolved": resolved,
        "resolve_rate": resolved / len(scored) if scored else None,
        "resolve_ci": stats.wilson(resolved, len(scored)),
        "success": stats.mean([t.success for t in scored]),
        "feature_trials": len(feat),
        "feature_score": stats.mean(feat_scores),
        "feature_range": (min(feat_scores), max(feat_scores)) if feat_scores else None,
        "partial": stats.mean([t.partial for t in scored if t.partial is not None]),
        "pass_k": pass_k(scored),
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
        "quota_stops": unscored.get("quota", 0),
        # If every unscored trial had counted as a failure: a bound, not a score.
        "resolve_rate_all": resolved / len(trials) if trials else None,
        "lint": lint_summary(scored, bars),
    }


def grid(trials: list[TrialRow], tasks: list[str], arms: list[str]) -> dict:
    cells: dict[tuple[str, str], dict] = {}
    for task in tasks:
        for arm in arms:
            mine = [t for t in trials if t.task == task and t.arm == arm]
            scored = [t for t in mine if t.scored]
            feat = [t.feature_score or 0.0 for t in scored if t.feature_graded]
            cells[(task, arm)] = {
                "trials": len(mine),
                "scored": len(scored),
                "resolved": sum(t.resolved for t in scored),
                "unscored": len(mine) - len(scored),
                "success": stats.mean([t.success for t in scored]),
                "feature_score": stats.mean(feat),
            }
    return cells


def pareto(arms: list[dict]) -> set[str]:
    """Arms no other arm beats: at least as successful for no more cost, better on one."""
    pts = [(a["arm"], a["cost_mean"], a["success"]) for a in arms]
    pts = [(n, c, s) for n, c, s in pts if c is not None and s is not None]
    front = set()
    for name, c, s in pts:
        if not any(
            (c2 <= c and s2 >= s) and (c2 < c or s2 > s) for n2, c2, s2 in pts if n2 != name
        ):
            front.add(name)
    return front


METRICS = (
    # key, label, how to read a trial, comparison
    ("success", "primary success", lambda t: t.success, "difference"),
    ("resolved", "resolve rate", lambda t: 1.0 if t.resolved else 0.0, "difference"),
    ("usd", "cost per trial", lambda t: t.usd, "ratio"),
    ("wall", "wall time", lambda t: t.wall_s, "ratio"),
    ("claude_usd", "Claude cost", lambda t: t.usd_vendor.get("anthropic", 0.0), "ratio"),
)


def comparisons(by_arm: dict[str, list[TrialRow]], opts: Options) -> list[dict]:
    """Paired comparisons over shared tasks with a bootstrap over tasks (§10)."""
    arms = sorted(by_arm)
    if opts.baseline is not None and opts.baseline in by_arm:
        pairs = [(opts.baseline, b) for b in arms if b != opts.baseline]
    else:
        pairs = list(combinations(arms, 2))
    out = []
    for i, (a, b) in enumerate(pairs):
        uses_codex = any("openai" in t.usd_vendor for t in by_arm[a] + by_arm[b])
        row: dict = {"a": a, "b": b, "metrics": {}}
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
    findings = fixed = lanes = ver = rev = superseded = 0
    for m in st_runs.values():
        roles.update(m["attempts_by_role"])
        findings += m["findings"]
        fixed += m["findings_by_disposition"].get("fixed", 0)
        lanes += m["lanes"]
        ver = max(ver, m["verification_rounds"])
        rev = max(rev, m["review_rounds"])
        superseded += m["attempts_superseded"]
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
        "lanes": lanes,
        "attempts_by_role": dict(roles),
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
            "findings": m("findings") if any(r["probe"] for r in rs) else None,
        }
    return out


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
    summaries = [arm_summary(a, by_arm[a], bars) for a in arms]
    proc = [process_row(t, timelines.get(t.key)) for t in trials]
    return {
        "arms": summaries,
        "arm_names": arms,
        "tasks": tasks,
        "feature_tasks": sorted({t.task for t in trials if t.feature_graded}),
        "grid": grid(trials, tasks, arms),
        "pareto": pareto(summaries),
        "comparisons": comparisons(by_arm, opts),
        "process": proc,
        "process_by_arm": process_by_arm(proc),
        "to_read": [t for t in trials if t.failed or t.overclaim is True or not t.scored],
        "unscored_reasons": sorted({t.exit_reason for t in trials if not t.scored}),
        "known_unscored": UNSCORED,
        "bars": bars,
        "exit_reasons": sorted({t.exit_reason for t in trials}),
        "draws": opts.draws,
    }
