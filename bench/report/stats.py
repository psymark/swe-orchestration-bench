"""Statistics for the report (DESIGN §9, §10): standard library only."""

from __future__ import annotations

import math
import random
from collections.abc import Callable, Sequence

Z95 = 1.959963984540054


def wilson(successes: int, n: int, z: float = Z95) -> tuple[float, float] | None:
    """The Wilson score interval for a binomial proportion, or None when n is 0. It stays inside
    [0, 1] and is sensible at 0 and n successes, where the normal approximation collapses."""
    if n <= 0:
        return None
    p = successes / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def pass_at_k(n: int, c: int, k: int) -> float | None:
    """The chance that at least one of k trials drawn from n (c of them passing) passes: the
    unbiased estimator of Chen et al. (2021)."""
    if k < 1 or n < k:
        return None
    if n - c < k:
        return 1.0
    return 1.0 - math.comb(n - c, k) / math.comb(n, k)


def pass_hat_k(n: int, c: int, k: int) -> float | None:
    """pass^k: the chance that all of k trials drawn from n (c passing) pass (τ-bench)."""
    if k < 1 or n < k:
        return None
    return math.comb(c, k) / math.comb(n, k)


def mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


def median(values: Sequence[float]) -> float | None:
    if not values:
        return None
    s = sorted(values)
    mid = len(s) // 2
    return s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2


def percentile(sorted_values: Sequence[float], q: float) -> float:
    """Linear interpolation between the closest ranks of already sorted values."""
    if not sorted_values:
        raise ValueError("no values")
    pos = (len(sorted_values) - 1) * q
    lo = math.floor(pos)
    hi = min(lo + 1, len(sorted_values) - 1)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (pos - lo)


def paired_bootstrap(
    per_task: dict[str, tuple[Sequence[float], Sequence[float]]],
    stat: Callable[[float, float], float | None],
    draws: int,
    seed: int,
) -> dict | None:
    """A paired comparison of arms A and B over the tasks both ran (DESIGN §10).

    per_task maps each task to (A's values, B's values), one value per scored trial. The point
    estimate is stat(mean over tasks of A's task means, the same for B), so every task weighs the
    same however many trials it has. The interval is a two-stage percentile bootstrap: draw the
    tasks with replacement, the unit of §10, then each arm's trials within each drawn task, so the
    spread between repetitions counts too. With one task only the second stage varies.
    """
    tasks = sorted(t for t, (a, b) in per_task.items() if a and b)
    if not tasks:
        return None
    a_means = {t: sum(per_task[t][0]) / len(per_task[t][0]) for t in tasks}
    b_means = {t: sum(per_task[t][1]) / len(per_task[t][1]) for t in tasks}
    point = stat(
        sum(a_means.values()) / len(tasks),
        sum(b_means.values()) / len(tasks),
    )
    rng = random.Random(seed)  # noqa: S311 - a reproducible resample, not a secret
    values: list[float] = []
    for _ in range(draws):
        a_sum = b_sum = 0.0
        for _ in tasks:
            a, b = per_task[tasks[rng.randrange(len(tasks))]]
            a_sum += sum(a[rng.randrange(len(a))] for _ in a) / len(a)
            b_sum += sum(b[rng.randrange(len(b))] for _ in b) / len(b)
        v = stat(a_sum / len(tasks), b_sum / len(tasks))
        if v is not None and math.isfinite(v):
            values.append(v)
    values.sort()
    lo = percentile(values, 0.025) if values else None
    hi = percentile(values, 0.975) if values else None
    return {
        "point": point,
        "low": lo,
        "high": hi,
        "tasks": len(tasks),
        "trials_a": sum(len(per_task[t][0]) for t in tasks),
        "trials_b": sum(len(per_task[t][1]) for t in tasks),
        "draws": len(values),
    }


def task_mean(
    per_task: dict[str, Sequence[float]], draws: int, seed: int
) -> tuple[float, float | None, float | None] | None:
    """One arm's mean over tasks (each task's mean weighs the same) with the same two-stage
    percentile bootstrap as paired_bootstrap: tasks with replacement, then trials within each.
    Returns (point, low, high), or None without values."""
    tasks = sorted(t for t, v in per_task.items() if v)
    if not tasks:
        return None
    point = sum(sum(per_task[t]) / len(per_task[t]) for t in tasks) / len(tasks)
    rng = random.Random(seed)  # noqa: S311 - a reproducible resample, not a secret
    values = []
    for _ in range(draws):
        total = 0.0
        for _ in tasks:
            v = per_task[tasks[rng.randrange(len(tasks))]]
            total += sum(v[rng.randrange(len(v))] for _ in v) / len(v)
        values.append(total / len(tasks))
    values.sort()
    if not values:
        return point, None, None
    return point, percentile(values, 0.025), percentile(values, 0.975)


def difference(a: float, b: float) -> float:
    return b - a


def ratio(a: float, b: float) -> float | None:
    return b / a if a > 0 else None
