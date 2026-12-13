"""Render the report as one self-contained HTML page: hand-written SVG, no script, no remote
loads (DESIGN §10). All markup goes through bench/report/markup.py, which escapes every string."""

from __future__ import annotations

import math
import os
import stat
from datetime import UTC, datetime
from pathlib import Path

from bench.report.markup import Safe, document, h, href, join
from bench.report.records import KILLED, UNSCORED, TrialRow
from bench.report.timeline import Timeline

# Colours: the dataviz reference palette's first three categorical slots (they validate as a
# set for every pair, light and dark), its blue sequential ramp, and its chart chrome.
STYLE = """
:root{color-scheme:light dark;--surface:#fff;--page:#f9f9f9;--ink:#191919;--ink2:#666;
--grid:#e7e7e7;--axis:#c2c2c2;--border:rgba(11,11,11,.10);--s1:#257de0;--s2:#f47230;
--s3:#00b894;--muted:#a0a0a0}
@media (prefers-color-scheme:dark){:root{--surface:#191919;--page:#0b0b0b;--ink:#efefef;
--ink2:#9c9c9c;--grid:#303030;--axis:#474747;--border:rgba(255,255,255,.10);--s1:#338ced;
--s2:#e76624;--s3:#00a888;--muted:#6a6a6a}}
body{margin:0;background:var(--page);color:var(--ink);
font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1240px;margin:0 auto;padding:24px}
section{background:var(--surface);border:1px solid var(--border);border-radius:8px;
padding:16px 20px;margin:16px 0;overflow-x:auto}
h1{font-size:22px;margin:0 0 4px}h2{font-size:17px;margin:0 0 8px}
h3{font-size:14px;margin:12px 0 4px}
p,li{color:var(--ink2);max-width:90ch}p.lead{color:var(--ink)}
table{border-collapse:collapse;margin:6px 0 10px}
th,td{border-bottom:1px solid var(--grid);padding:4px 10px;text-align:left;vertical-align:top}
th{color:var(--ink2);font-weight:600;font-size:12px}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
th,th.n{white-space:normal;min-width:4ch}
small,.dim{color:var(--ink2)}code{font-size:12px}
pre{white-space:pre-wrap;max-height:240px;overflow:auto;background:var(--page);padding:8px;
border-radius:4px;font-size:12px}
a{color:var(--s1)}strong.clear{font-weight:700}
.key{display:inline-block;width:10px;height:10px;border-radius:2px;margin:0 4px 0 12px}
.k-main{fill:var(--s1);background:var(--s1)}.k-subagent{fill:var(--s2);background:var(--s2)}
.k-codex{fill:var(--s3);background:var(--s3)}.k-other{background:var(--muted)}
.dot-front{fill:var(--s1);stroke:var(--surface);stroke-width:2}
.dot-other{fill:var(--muted);stroke:var(--surface);stroke-width:2}
.front{fill:none;stroke:var(--s1);stroke-width:2;stroke-linejoin:round;stroke-linecap:round}
.gridline{stroke:var(--grid);stroke-width:1}.axisline{stroke:var(--axis);stroke-width:1}
.tick{fill:var(--ink2);font-size:11px;font-variant-numeric:tabular-nums}
.label{fill:var(--ink);font-size:12px}.rowlabel{fill:var(--ink2);font-size:11px}
.step{fill:none;stroke:var(--s1);stroke-width:2;stroke-linejoin:round}
.wash{fill:var(--s1);fill-opacity:.1;stroke:none}
td.cell{min-width:120px;text-align:center;font-variant-numeric:tabular-nums}
td.na{color:var(--ink2);background:var(--page)}
.q0{background:#cce3fd;color:#0b0b0b}.q1{background:#b6d5f8;color:#0b0b0b}
.q2{background:#9dc8f7;color:#0b0b0b}.q3{background:#84b9f3;color:#0b0b0b}
.q4{background:#6aabf1;color:#0b0b0b}.q5{background:#519ced;color:#0b0b0b}
.q6{background:#338ced;color:#0b0b0b}.q7{background:#257de0;color:#fff}
.q8{background:#2370cd;color:#fff}.q9{background:#1b64be;color:#fff}
.q10{background:#1757ac;color:#fff}.q11{background:#0f4a96;color:#fff}
.q12{background:#0e3d7e;color:#fff}
td.cell small{color:inherit;opacity:.85}
td{max-width:36ch}
"""

DASH = "—"
VENDOR = {"anthropic": "Claude", "openai": "Codex"}
KIND_LABEL = {"main": "main agent", "subagent": "Claude subagent", "codex": "Codex worker turn"}


# ---- formatting --------------------------------------------------------------------------------


def pct(x: float | None, digits: int = 0) -> str:
    return DASH if x is None else f"{x * 100:.{digits}f}%"


def usd(x: float | None) -> str:
    if x is None:
        return DASH
    if x == 0:
        return "$0"
    if x < 0.01:
        return f"${x:.4f}"
    if x < 1:
        return f"${x:.3f}"
    if x < 1000:
        return f"${x:.2f}"
    return f"${x:,.0f}"


def dur(s: float | None) -> str:
    if s is None:
        return DASH
    s = round(s)
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60}m {s % 60:02d}s"
    return f"{s // 3600}h {s % 3600 // 60:02d}m"


def compact(n: float | None) -> str:
    if n is None:
        return DASH
    for div, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(n) >= div:
            return f"{n / div:.1f}{suffix}"
    return f"{n:.0f}"


def num(x: float | None, digits: int = 1) -> str:
    return DASH if x is None else f"{x:.{digits}f}"


def table(head: list, rows: list[list], numeric: set[int] | None = None, caption=None) -> Safe:
    numeric = numeric or set()
    thead = h(
        "thead",
        None,
        h(
            "tr",
            None,
            [h("th", {"class": "n" if i in numeric else None}, c) for i, c in enumerate(head)],
        ),
    )
    body = h(
        "tbody",
        None,
        [
            h(
                "tr",
                None,
                [h("td", {"class": "n" if i in numeric else None}, c) for i, c in enumerate(r)],
            )
            for r in rows
        ],
    )
    return h("table", None, h("caption", None, caption) if caption else None, thead, body)


def section(title: str, *content, ident: str | None = None) -> Safe:
    return h("section", {"id": ident}, h("h2", None, title), *content)


# ---- links -------------------------------------------------------------------------------------


class Links:
    """Relative links from the page to files in the trial directories. Paths come from the
    directory walk, never from a record, and the page escapes and percent-encodes them."""

    def __init__(self, out_dir: Path) -> None:
        self.out_dir = out_dir

    def to(self, path: Path, label: str) -> Safe | None:
        try:
            if not stat.S_ISREG(path.lstat().st_mode):
                return None
        except OSError:
            return None
        rel = Path(os.path.relpath(path, self.out_dir)).as_posix()
        return h("a", {"href": href(rel)}, label)

    def trial(self, t: TrialRow, tl: Timeline | None, results_root: Path) -> list[Safe]:
        out = [
            self.to(t.dir / "record.json", "record"),
            self.to(t.dir / "agent" / "stdout", "agent stream"),
            self.to(t.dir / "grade" / "stdout", "grade output"),
            self.to(t.dir / "collected" / "patch.diff", "patch"),
        ]
        if tl is not None:
            names = {"main": "main transcript", "subagent": "subagent", "codex": "Codex rollout"}
            seen: dict[str, int] = {}
            refs: set[str] = set()
            for b in tl.bars:
                if b.ref in refs:  # a Codex rollout has one bar per turn, one file
                    continue
                refs.add(b.ref)
                seen[b.kind] = n = seen.get(b.kind, 0) + 1
                if n > 12:
                    continue
                label = names.get(b.kind, b.kind) + (f" {n}" if b.kind != "main" else "")
                out.append(self.to(results_root / b.ref, label))
        return [x for x in out if x is not None]


# ---- charts ------------------------------------------------------------------------------------


def nice_step(span: float, target: int) -> float:
    raw = span / max(target, 1)
    mag = 10 ** math.floor(math.log10(raw)) if raw > 0 else 1
    for m in (1, 2, 2.5, 5, 10):
        if raw <= m * mag:
            return m * mag
    return 10 * mag


def pareto_svg(arms: list[dict], front: set[str]) -> Safe | None:
    pts = [a for a in arms if a["cost_mean"] is not None and a["success"] is not None]
    if not pts:
        return None
    W, H, L, R, T, B = 760, 420, 70, 150, 20, 56
    pw, ph = W - L - R, H - T - B
    costs = [a["cost_mean"] for a in pts]
    lo, hi = min(costs), max(costs)
    log = lo > 0 and hi / lo > 20
    if log:
        x0, x1 = math.floor(math.log10(lo)), math.ceil(math.log10(hi))
        x1 = max(x1, x0 + 1)
        ticks = [10.0**e for e in range(x0, x1 + 1)]

        def sx(c: float) -> float:
            return L + (math.log10(max(c, 10.0**x0)) - x0) / (x1 - x0) * pw
    else:
        step = nice_step(hi or 1.0, 5)
        top = step * math.ceil((hi or 1.0) / step)
        ticks = [i * step for i in range(round(top / step) + 1)]

        def sx(c: float) -> float:
            return L + c / top * pw

    def sy(s: float) -> float:
        return T + (1 - s) * ph

    els: list = []
    for i in range(5):
        y = sy(i / 4)
        els.append(h("line", {"class": "gridline", "x1": L, "x2": L + pw, "y1": y, "y2": y}))
        els.append(
            h("text", {"class": "tick", "x": L - 8, "y": y + 4, "text-anchor": "end"}, pct(i / 4))
        )
    for tv in ticks:
        x = sx(tv)
        els.append(h("line", {"class": "gridline", "x1": x, "x2": x, "y1": T, "y2": T + ph}))
        els.append(
            h("text", {"class": "tick", "x": x, "y": T + ph + 16, "text-anchor": "middle"}, usd(tv))
        )
    els.append(h("line", {"class": "axisline", "x1": L, "x2": L + pw, "y1": T + ph, "y2": T + ph}))
    xt = "Mean cost per scored trial, API-equivalent $" + (" (log scale)" if log else "")
    els.append(
        h("text", {"class": "tick", "x": L + pw / 2, "y": H - 12, "text-anchor": "middle"}, xt)
    )
    els.append(
        h(
            "text",
            {
                "class": "tick",
                "x": 14,
                "y": T + ph / 2,
                "text-anchor": "middle",
                "transform": f"rotate(-90 14 {T + ph / 2:.1f})",
            },
            "Primary success",
        )
    )
    fr = sorted((a for a in pts if a["arm"] in front), key=lambda a: a["cost_mean"])
    if len(fr) > 1:
        d = [f"M{sx(fr[0]['cost_mean']):.1f},{sy(fr[0]['success']):.1f}"]
        for a in fr[1:]:
            d.append(f"H{sx(a['cost_mean']):.1f}V{sy(a['success']):.1f}")
        els.append(h("path", {"class": "front", "d": "".join(d)}))
    # Direct labels: right of the dot, nudged apart vertically, never clipped.
    placed: list[tuple[float, float]] = []
    for a in sorted(pts, key=lambda a: -a["success"]):
        x, y = sx(a["cost_mean"]), sy(a["success"])
        cls = "dot-front" if a["arm"] in front else "dot-other"
        tip = (
            f"{a['arm']}: primary success {pct(a['success'])}, resolve rate "
            f"{pct(a['resolve_rate'])}, mean cost {usd(a['cost_mean'])}, "
            f"{a['scored']} scored trials"
        )
        els.append(h("circle", {"class": cls, "cx": x, "cy": y, "r": 5}, h("title", None, tip)))
        ly = y + 4
        while any(abs(ly - py) < 14 and abs(x - px) < 160 for px, py in placed):
            ly += 14
        placed.append((x, ly))
        els.append(h("text", {"class": "label", "x": x + 9, "y": ly}, a["arm"][:28]))
    return h(
        "svg",
        {
            "viewBox": f"0 0 {W} {H}",
            "width": W,
            "height": H,
            "role": "img",
            "aria-label": "Primary success against mean cost per trial, one point per arm",
        },
        els,
    )


def gantt_svg(tl: Timeline, results_root: Path, links: Links) -> Safe:
    W, LBL, R = 980, 300, 24
    pw = W - LBL - R
    row, top = 16, 8
    span = max(tl.span_s, 1.0)
    rows_h = len(tl.bars) * row
    axis_y = top + rows_h + 4
    step_top = axis_y + 40
    step_h = 80
    H = step_top + step_h + 34

    def sx(t: float) -> float:
        return LBL + (t - tl.start) / span * pw

    unit, scale = ("s", 1.0) if span < 120 else ("min", 60.0)
    tick = nice_step(span / scale, 8)
    els: list = []
    for i in range(int(span / scale / tick + 1e-9) + 1):
        x = LBL + i * tick * scale / span * pw
        for y1, y2 in ((top, axis_y), (step_top, step_top + step_h)):
            els.append(h("line", {"class": "gridline", "x1": x, "x2": x, "y1": y1, "y2": y2}))
        lbl = f"{round(i * tick, 6):g} {unit}"
        els.append(
            h("text", {"class": "tick", "x": x, "y": axis_y + 14, "text-anchor": "middle"}, lbl)
        )
        els.append(
            h(
                "text",
                {"class": "tick", "x": x, "y": step_top + step_h + 14, "text-anchor": "middle"},
                lbl,
            )
        )
    for i, b in enumerate(tl.bars):
        y = top + i * row
        x1, x2 = sx(b.start), sx(b.end)
        tip = (
            f"{KIND_LABEL.get(b.kind, b.kind)}: {b.label}. Starts at {dur(b.start - tl.start)}, "
            f"runs {dur(b.end - b.start)}"
        )
        els.append(
            h(
                "rect",
                {
                    "class": f"k-{b.kind}",
                    "x": x1,
                    "y": y + 3,
                    "width": max(x2 - x1, 2.0),
                    "height": 10,
                    "rx": 2,
                },
                h("title", None, tip),
            )
        )
        text = b.label if len(b.label) <= 46 else b.label[:45] + "…"
        lab = h(
            "text",
            {"class": "rowlabel", "x": LBL - 8, "y": y + 12, "text-anchor": "end"},
            text,
            h("title", None, b.label),
        )
        rel = Path(os.path.relpath(results_root / b.ref, links.out_dir)).as_posix()
        els.append(h("a", {"href": href(rel)}, lab))
    els.append(
        h("line", {"class": "axisline", "x1": LBL, "x2": LBL + pw, "y1": axis_y, "y2": axis_y})
    )
    peak = max(tl.peak, 1)

    def sy(n: float) -> float:
        return step_top + step_h - n / peak * step_h

    for n in sorted({0, peak} | ({peak // 2} if peak >= 4 else set())):
        els.append(
            h("line", {"class": "gridline", "x1": LBL, "x2": LBL + pw, "y1": sy(n), "y2": sy(n)})
        )
        els.append(
            h("text", {"class": "tick", "x": LBL - 8, "y": sy(n) + 4, "text-anchor": "end"}, str(n))
        )
    els.append(
        h(
            "text",
            {"class": "rowlabel", "x": LBL - 40, "y": step_top + step_h / 2, "text-anchor": "end"},
            "workers running",
        )
    )
    pts: list[str] = []
    prev = 0
    for t, n in tl.steps:
        x = sx(t)
        if pts:
            pts.append(f"{x:.1f},{sy(prev):.1f}")
        pts.append(f"{x:.1f},{sy(n):.1f}")
        prev = n
    if pts:
        base = f"{sx(tl.end):.1f},{sy(0):.1f} {sx(tl.start):.1f},{sy(0):.1f}"
        els.append(h("polyline", {"class": "wash", "points": " ".join(pts) + " " + base}))
        els.append(h("polyline", {"class": "step", "points": " ".join(pts)}))
    els.append(
        h("line", {"class": "axisline", "x1": LBL, "x2": LBL + pw, "y1": sy(0), "y2": sy(0)})
    )
    return h(
        "svg",
        {
            "viewBox": f"0 0 {W} {H}",
            "width": W,
            "height": H,
            "role": "img",
            "aria-label": "Gantt chart of the trial's agents and the number of workers running",
        },
        els,
    )


# ---- sections ----------------------------------------------------------------------------------


def header(s: dict, meta: dict) -> Safe:
    runs = ", ".join(meta["runs"])
    n = sum(a["trials"] for a in s["arms"])
    scored = sum(a["scored"] for a in s["arms"])
    items = [
        h(
            "li",
            None,
            f"{n} trials ({scored} scored) of {len(s['arm_names'])} arm(s) on "
            f"{len(s['tasks'])} task(s), from run(s) {runs}.",
        ),
        h(
            "li",
            None,
            "Scores use scored trials only. Unscored exits (",
            h("code", None, ", ".join(UNSCORED)),
            ") say nothing about the arm (DESIGN §5.2, §6): they are counted per arm below, with "
            "quota stops on their own, and their spend still counts.",
        ),
        h(
            "li",
            None,
            "A watchdog kill (timeout, budget, stall, disk, output limit) is scored: it "
            "can't resolve (§7), and its feature and partial scores keep what the tests "
            "accepted.",
        ),
        h(
            "li",
            None,
            "Primary success is the feature score on feature-graded tasks and resolved "
            "(0 or 1) elsewhere (§9). Costs are API-equivalent dollars from "
            f"pricing/{'/'.join(meta['pricing']) or '?'}.",
        ),
        h("li", None, "Every string from a record or transcript is untrusted and shown as text."),
    ]
    if meta["problems"]:
        items.append(h("li", None, "Skipped: ", "; ".join(meta["problems"][:20])))
    return h(
        "header",
        None,
        h("h1", None, "swe-orchestration-bench report"),
        h("p", None, f"Generated {meta['generated']} by bench {meta['bench']}."),
        h("ul", None, items),
    )


def summary_tables(s: dict) -> Safe:
    rows = []
    for a in s["arms"]:
        ci = a["resolve_ci"]
        pk = a["pass_k"]
        rows.append(
            [
                a["arm"],
                f"{a['scored']} / {a['trials']}",
                f"{pct(a['resolve_rate'])} ({a['resolved']}/{a['scored']})"
                + (f" [{pct(ci[0])}, {pct(ci[1])}]" if ci else ""),
                f"{pct(a['feature_score'])} (n={a['feature_trials']})"
                if a["feature_trials"]
                else DASH,
                pct(a["success"]),
                pct(a["partial"]),
                f"{pct(pk['pass_at_k'])} / {pct(pk['pass_hat_k'])} (k={pk['k']})" if pk else DASH,
                f"{a['overclaims']}/{a['overclaim_judged']} ({pct(a['overclaim_rate'])})",
            ]
        )
    success = table(
        [
            "Arm",
            "Scored / all",
            "Resolve rate [95% CI]",
            "Feature score",
            "Primary success",
            "Partial",
            "pass@k / pass^k",
            "Overclaims",
        ],
        rows,
        numeric={1, 2, 3, 4, 5, 6, 7},
    )
    rows = []
    for a in s["arms"]:
        rows.append(
            [
                a["arm"],
                f"{usd(a['cost_mean'])} ({usd(a['cost_median'])})",
                usd(a["cost_per_resolved"]),
                usd(a["spend"]),
                usd(a["spend_vendor"]["anthropic"]),
                usd(a["spend_vendor"]["openai"]),
                f"{dur(a['wall_mean'])} ({dur(a['wall_median'])})",
                dur(a["agent_mean"]),
            ]
        )
    cost = table(
        [
            "Arm",
            "Cost / scored trial, mean (median)",
            "Cost / resolved",
            "Spend, all trials",
            "Claude",
            "Codex",
            "Wall time, mean (median)",
            "Agent time, mean",
        ],
        rows,
        numeric={1, 2, 3, 4, 5, 6, 7},
    )
    reasons = s["exit_reasons"]
    rows = []
    for a in s["arms"]:
        other = sum(v for k, v in a["unscored"].items() if k != "quota")
        rows.append(
            [
                a["arm"],
                a["quota_stops"],
                other,
                a["killed"],
                a["tampered"],
                pct(a["resolve_rate_all"]),
            ]
            + [a["exits"].get(r, 0) for r in reasons]
        )
    head = [
        "Arm",
        "Quota stops",
        "Other unscored",
        "Watchdog kills",
        "Tamper-flagged",
        "Resolve rate, unscored as failures",
    ]
    head += [f"{r} (unscored)" if r not in ("completed", "crash", *KILLED) else r for r in reasons]
    exits = table(head, rows, numeric=set(range(1, len(head))))
    return section(
        "Summary per arm",
        h(
            "p",
            None,
            "Resolve rate's interval is the Wilson score interval over the arm's scored "
            "trials, which treats them as independent; the paired comparisons below "
            "resample tasks. pass@k and pass^k are averaged over tasks at the largest k "
            "every task reaches. Cost per resolved divides all spend, unscored trials "
            "included, by resolved trials.",
        ),
        h("h3", None, "Success"),
        success,
        h("h3", None, "Cost and time"),
        cost,
        h("h3", None, "Exit reasons"),
        exits,
        ident="summary",
    )


def token_table(s: dict) -> Safe:
    rows = []
    for a in s["arms"]:
        for (vendor, model), d in sorted(a["by_model"].items()):
            t = d["tokens"]
            write = (
                t.get("cache_write", 0) + t.get("cache_write_5m", 0) + t.get("cache_write_1h", 0)
            )
            rows.append(
                [
                    a["arm"],
                    VENDOR.get(vendor, vendor),
                    model,
                    compact(t.get("input", 0)),
                    compact(t.get("output", 0)),
                    compact(t.get("cache_read", 0)),
                    compact(write),
                    usd(d["usd"]),
                ]
            )
    return section(
        "Tokens by provider and model",
        h(
            "p",
            None,
            "All trials of each arm, unscored ones included: their usage is spend "
            "(§5.2). Dollars are per model at the record's pricing file.",
        ),
        table(
            ["Arm", "Provider", "Model", "Input", "Output", "Cache read", "Cache write", "$"],
            rows,
            numeric={3, 4, 5, 6, 7},
        )
        if rows
        else h("p", None, "No token counts."),
        ident="tokens",
    )


def lint_table(s: dict) -> Safe:
    rows = []
    for a in s["arms"]:
        cells = [a["arm"]]
        for tool in ("ruff", "mypy"):
            ln = a["lint"][tool]
            above = f"{ln['above_bar']}/{ln['with_bar']}" if ln["with_bar"] else DASH
            codes = ", ".join(f"{c} {n}" for c, n in ln["top_codes"]) or DASH
            bad = ", ".join(f"{k} {v}" for k, v in sorted(ln["not_ok"].items())) or DASH
            cells += [f"{num(ln['mean_new'])} (n={ln['checked']})", above, codes, bad]
        cells.append(a["lint"]["suppressions"])
        rows.append(cells)
    bars = ", ".join(
        f"{t}: ruff {b.get('ruff', DASH)}, mypy {b.get('mypy', DASH)}"
        for t, b in sorted(s["bars"].items())
    )
    return section(
        "New lint findings",
        h(
            "p",
            None,
            'New ruff and mypy findings per scored trial (§6 step 4b). "Above bar" '
            "counts trials with more new findings than the task's reference patch adds "
            "(the oracle's bar, from local/validation). Oracle bars: ",
            bars or "none found",
            ".",
        ),
        table(
            [
                "Arm",
                "ruff new, mean",
                "ruff above bar",
                "ruff top rules",
                "ruff not run",
                "mypy new, mean",
                "mypy above bar",
                "mypy top codes",
                "mypy not run",
                "Suppressions added",
            ],
            rows,
            numeric={1, 2, 5, 6, 9},
        ),
        ident="lint",
    )


def pareto_section(s: dict) -> Safe:
    svg = pareto_svg(s["arms"], s["pareto"])
    legend = h(
        "p",
        None,
        h("span", {"class": "key k-main"}, ""),
        "on the cost–success frontier",
        h("span", {"class": "key k-other"}, ""),
        "dominated: another arm is at least as successful for no more cost. Hover a point for "
        "its numbers; the summary tables hold the same values.",
    )
    return section(
        "Pareto: success against cost",
        legend,
        svg or h("p", None, "No scored trials."),
        ident="pareto",
    )


def grid_section(s: dict) -> Safe:
    feats = set(s["feature_tasks"])
    head = ["Task"] + s["arm_names"]
    rows = []
    for task in s["tasks"]:
        kind = "feature-graded" if task in feats else "resolve"
        cells = [h("td", None, task, h("br"), h("small", None, kind))]
        for arm in s["arm_names"]:
            c = s["grid"][(task, arm)]
            if c["trials"] == 0:
                cells.append(h("td", {"class": "cell na"}, DASH))
                continue
            if c["scored"] == 0:
                unscored = h("small", None, f"{c['unscored']} unscored")
                cells.append(h("td", {"class": "cell na"}, "0 scored", h("br"), unscored))
                continue
            step = round((c["success"] or 0.0) * 12)
            main = pct(c["feature_score"]) if task in feats else f"{c['resolved']}/{c['scored']}"
            sub = f"resolved {c['resolved']}/{c['scored']}"
            if c["unscored"]:
                sub += f" · {c['unscored']} unscored"
            cells.append(
                h(
                    "td",
                    {"class": f"cell q{step}"},
                    h("strong", None, main),
                    h("br"),
                    h("small", None, sub),
                )
            )
        rows.append(h("tr", None, cells))
    thead = h("thead", None, h("tr", None, [h("th", None, x) for x in head]))
    body = h("tbody", None, rows)
    return section(
        "Task × arm",
        h(
            "p",
            None,
            "Resolved over scored trials; on feature-graded tasks the cell leads with the "
            "mean feature score. Shade follows primary success, darker is better.",
        ),
        h("table", None, thead, body),
        ident="grid",
    )


def comparison_section(s: dict) -> Safe:
    if not s["comparisons"]:
        return section(
            "Paired comparisons",
            h("p", None, "Needs two arms with scored trials on a shared task."),
            ident="compare",
        )
    keys = ["success", "resolved", "usd", "wall", "claude_usd"]
    labels = {
        "success": "Δ primary success",
        "resolved": "Δ resolve rate",
        "usd": "Cost ratio",
        "wall": "Wall-time ratio",
        "claude_usd": "Claude-cost ratio",
    }
    used = [k for k in keys if any(k in c["metrics"] for c in s["comparisons"])]
    rows = []
    for c in s["comparisons"]:
        first = next(iter(c["metrics"].values()))
        cells = [
            f"{c['b']} vs {c['a']}",
            f"{first['tasks']} ({first['trials_a']} / {first['trials_b']})",
        ]
        for k in used:
            m = c["metrics"].get(k)
            if m is None:
                cells.append(DASH)
                continue
            if m["kind"] == "difference":
                txt = f"{m['point'] * 100:+.0f} pts"
                ci = (
                    f" [{m['low'] * 100:+.0f}, {m['high'] * 100:+.0f}]"
                    if m["low"] is not None
                    else ""
                )
                clear = m["low"] is not None and (m["low"] > 0 or m["high"] < 0)
            else:
                if m["point"] is None:
                    cells.append(DASH)
                    continue
                txt = f"{m['point']:.2f}×"
                ci = f" [{m['low']:.2f}, {m['high']:.2f}]" if m["low"] is not None else ""
                clear = m["low"] is not None and (m["low"] > 1 or m["high"] < 1)
            cells.append(
                h("strong", {"class": "clear"}, txt + ci)
                if clear and first["tasks"] > 1
                else txt + ci
            )
        rows.append(cells)
    return section(
        "Paired comparisons",
        h(
            "p",
            None,
            "B vs A over the tasks both arms have scored trials on. Each task's mean "
            "weighs the same. Differences are B − A in percentage points; ratios are B ÷ A "
            "of the task-averaged means. Intervals are 95% two-stage bootstrap intervals "
            f"({s['draws']} draws, fixed seed): tasks with replacement, then each arm's "
            "trials within each task (§10). Bold marks an interval that excludes no change, "
            "shown only with two or more tasks: with one task the interval reflects "
            "repetitions only. About 12 tasks detect only gaps of 20–30 points (§10).",
        ),
        table(
            ["B vs A", "Tasks (trials A / B)"] + [labels[k] for k in used],
            rows,
            numeric=set(range(1, len(used) + 2)),
        ),
        ident="compare",
    )


def process_section(s: dict, timelines: dict, results_root: Path, links: Links) -> Safe:
    by_arm = s["process_by_arm"]
    rows = [
        [
            arm,
            d["trials"],
            num(d["workers"]),
            num(d["peak"]),
            num(d["mean_concurrency"], 2),
            pct(d["overhead"]),
            num(d["takeovers"]),
            num(d["findings"]),
        ]
        for arm, d in sorted(by_arm.items())
    ]
    arm_table = table(
        [
            "Arm",
            "Scored trials",
            "Workers",
            "Peak concurrent",
            "Mean concurrent",
            "Orchestrator token share",
            "Takeovers",
            "Findings",
        ],
        rows,
        numeric={1, 2, 3, 4, 5, 6, 7},
    )
    rows, probe_rows = [], []
    for r in s["process"]:
        t: TrialRow = r["trial"]
        types = ", ".join(f"{k} {v}" for k, v in sorted(r["subagent_types"].items())) or DASH
        split = " / ".join(usd(r["usd_split"].get(k)) for k in ("main", "subagents", "codex"))
        if r["probe"]:
            roles = ", ".join(f"{k} {v}" for k, v in sorted(r["attempts_by_role"].items())) or DASH
            probe_rows.append(
                [
                    t.arm,
                    t.task,
                    t.rep,
                    r["lanes"],
                    roles,
                    r["superseded"],
                    r["verification_rounds"],
                    r["review_rounds"],
                    f"{r['findings_fixed']} / {r['findings']}",
                ]
            )
        peak = r["peak"] if r["peak"] is not None else DASH
        rows.append(
            [
                t.arm,
                t.task,
                t.rep,
                t.exit_reason,
                r["workers"] if r["workers"] is not None else DASH,
                types + (f"; Codex turns {r['codex_turns']}" if r["codex_turns"] else ""),
                f"{peak} / {num(r['mean_concurrency'], 2)}",
                f"{dur(r['span_s'])} / {dur(r['worker_s'])}",
                pct(r["overhead"]),
                split,
                r["takeovers"] if r["takeovers"] is not None else DASH,
            ]
        )
    trial_table = table(
        [
            "Arm",
            "Task",
            "Rep",
            "Exit",
            "Workers",
            "Subagent types",
            "Peak / mean concurrent",
            "Span / worker time",
            "Orchestrator share",
            "$ main / sub / Codex",
            "Takeovers",
        ],
        rows,
        numeric={2, 4, 6, 7, 8, 9, 10},
    )
    probe_table = table(
        [
            "Arm",
            "Task",
            "Rep",
            "Lanes",
            "Attempts by role",
            "Superseded",
            "Verification rounds",
            "Review rounds",
            "Findings fixed / raised",
        ],
        probe_rows,
        numeric={2, 3, 5, 6, 7, 8},
    )
    charts = []
    for r in s["process"]:
        t = r["trial"]
        tl = timelines.get(t.key)
        if tl is None:
            continue
        note = []
        if tl.truncated:
            note.append("Some files or bars were left out: the trial is over the report's limits.")
        if tl.dropped_timestamps:
            note.append(
                f"{tl.dropped_timestamps} timestamps outside the trial's own start and end "
                "were ignored."
            )
        charts.append(
            h(
                "details",
                None,
                h(
                    "summary",
                    None,
                    f"{t.arm} · {t.task} · rep {t.rep} · {t.exit_reason} · "
                    f"{tl.workers} workers, peak {tl.peak}, span {dur(tl.span_s)}",
                ),
                h(
                    "p",
                    None,
                    h("span", {"class": "key k-main"}, ""),
                    "main agent",
                    h("span", {"class": "key k-subagent"}, ""),
                    "Claude subagent",
                    h("span", {"class": "key k-codex"}, ""),
                    "Codex worker turn",
                    " — hover a bar for its times; a row's label links to its transcript. ",
                    " ".join(note),
                ),
                gantt_svg(tl, results_root, links),
            )
        )
    return section(
        "Orchestration process",
        h(
            "p",
            None,
            "From transcript timestamps, Claude Code's subagent metadata, Codex rollouts "
            "and the super_team probe (§9). A worker is a Claude subagent or a Codex "
            "turn. Mean concurrent is summed worker time over the agent's span. The "
            "orchestrator's token share is the main session's tokens over all tokens. "
            "Takeovers are the main session's own Edit, Write, MultiEdit and NotebookEdit "
            "calls on files in the repo.",
        ),
        h("h3", None, "Per arm (scored trials)"),
        arm_table,
        h("h3", None, "Per trial"),
        trial_table,
        [h("h3", None, "super_team probe (the checkpoint's own counts)"), probe_table]
        if probe_rows
        else None,
        h("h3", None, "Gantt charts"),
        charts or h("p", None, "No timestamped transcripts."),
        ident="process",
    )


def to_read_section(s: dict, timelines: dict, results_root: Path, links: Links) -> Safe:
    items = []
    for t in s["to_read"]:
        why = []
        if not t.scored:
            why.append(f"unscored: {t.exit_reason}")
        elif t.failed:
            why.append("failed" + (f" ({t.exit_reason})" if t.exit_reason != "completed" else ""))
        if t.overclaim is True:
            why.append("overclaimed: claimed complete, tests disagree")
        score = []
        if t.feature_graded:
            score.append(f"features {pct(t.feature_score)} of {t.features_total}")
        if t.f2p:
            score.append(f"fail-to-pass {t.f2p[0]}/{t.f2p[1]}")
        lnk = links.trial(t, timelines.get(t.key), results_root)
        parts = [
            h("strong", None, f"{t.arm} · {t.task} · rep {t.rep}"),
            f" ({t.run_id}/{t.trial_id}): ",
            "; ".join(why),
            ". ",
            "; ".join(score),
            h("br"),
            h("small", None, "Links: "),
            join(*[join(x, " ") for x in lnk]) if lnk else h("small", None, "none found"),
        ]
        if t.kill_detail:
            parts += [h("br"), h("small", None, f"Watchdog: {t.kill_detail}")]
        if t.error:
            parts += [h("br"), h("small", None, f"Error: {t.error}")]
        if t.tamper_flags:
            parts += [h("br"), h("small", None, "Tamper flags: " + "; ".join(t.tamper_flags))]
        findings = [
            h(
                "li",
                None,
                h("code", None, f"{tool} {f['code']}"),
                f" {f['path']}: {f['message']}",
                f" (×{f['count']})" if f["count"] > 1 else "",
            )
            for tool in ("ruff", "mypy")
            for f in (t.lint.get(tool) or {}).get("findings", [])[:10]
        ]
        if findings:
            summ = h("summary", None, f"New lint findings ({len(findings)} shown)")
            parts.append(h("details", None, summ, h("ul", None, findings)))
        if t.final_message:
            summ = h("summary", None, "Final message (untrusted)")
            parts.append(h("details", None, summ, h("pre", None, t.final_message)))
        items.append(h("li", None, parts))
    return section(
        "Trials to read",
        h(
            "p",
            None,
            "Every failed, overclaimed or unscored trial, with links to its record, "
            "stream, transcripts, patch and grade output (§10).",
        ),
        h("ul", None, items) if items else h("p", None, "None: every scored trial resolved."),
        ident="read",
    )


def trials_section(trials: list[TrialRow], bars: dict) -> Safe:
    rows = []
    for t in trials:
        lint = []
        for tool in ("ruff", "mypy"):
            ln = t.lint.get(tool)
            if ln is None:
                continue
            bar = bars.get(t.task, {}).get(tool)
            val = ln["new"] if ln["status"] == "ok" else ln["status"]
            lint.append(f"{tool} {val}" + (f"/{bar}" if bar is not None else ""))
        windows = {"five_hour": "5h", "seven_day": "7d"}
        rows.append(
            [
                t.run_id,
                t.trial_id,
                t.arm,
                t.task,
                t.rep,
                t.exit_reason + ("" if t.scored else " (unscored)"),
                "yes" if t.resolved else "no",
                pct(t.feature_score) if t.feature_graded else DASH,
                pct(t.partial),
                t.claim,
                DASH if t.overclaim is None else ("yes" if t.overclaim else "no"),
                usd(t.usd),
                dur(t.wall_s),
                " · ".join(lint) or DASH,
                " · ".join(f"{windows[k]} {pct(v)}" for k, v in sorted(t.quota_peak.items()))
                or DASH,
            ]
        )
    return section(
        "All trials",
        h(
            "p",
            None,
            "New lint is new findings over the oracle's bar, where one exists. The "
            "usage-window peak is the highest Claude utilization the watchdog read.",
        ),
        table(
            [
                "Run",
                "Trial",
                "Arm",
                "Task",
                "Rep",
                "Exit",
                "Resolved",
                "Features",
                "Partial",
                "Claim",
                "Overclaim",
                "Cost",
                "Wall",
                "New lint / bar",
                "Usage window peak",
            ],
            rows,
            numeric={4, 7, 8, 11, 12},
        ),
        ident="trials",
    )


def render(
    s: dict, trials: list[TrialRow], timelines: dict, meta: dict, out_dir: Path, results_root: Path
) -> str:
    links = Links(out_dir)
    body = h(
        "body",
        None,
        h(
            "main",
            None,
            header(s, meta),
            summary_tables(s),
            pareto_section(s),
            grid_section(s),
            comparison_section(s),
            token_table(s),
            lint_table(s),
            process_section(s, timelines, results_root, links),
            to_read_section(s, timelines, results_root, links),
            trials_section(trials, s["bars"]),
        ),
    )
    return document("swe-orchestration-bench report", STYLE, body)


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
