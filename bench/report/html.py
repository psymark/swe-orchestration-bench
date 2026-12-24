"""Render the report as one self-contained HTML page: hand-written SVG, no script, no remote
loads (DESIGN §10). All markup goes through bench/report/markup.py, which escapes every string.

The page leads with the answer (which arm, how much better than the baseline, at what cost)
and keeps the detail below it, folded where it grows with the number of trials.
"""

from __future__ import annotations

import math
import os
import re
from datetime import UTC, datetime
from pathlib import Path

from bench.report.markup import Safe, anchor, document, h, href, join
from bench.report.records import KILLED, UNSCORED, TrialRow, real_path
from bench.report.timeline import Timeline

# Colours: the dataviz reference palette's first three categorical slots (they validate as a
# set for every pair, light and dark), its blue sequential ramp, and its chart chrome. Dark mode
# gets its own ramp order (the weakest cell nearest the page) and a lighter link colour.
STYLE = """
:root{color-scheme:light dark;--surface:#fff;--page:#f9f9f9;--ink:#191919;--ink2:#666;
--grid:#e7e7e7;--axis:#c2c2c2;--border:rgba(11,11,11,.10);--s1:#257de0;--s2:#f47230;
--s3:#00b894;--muted:#a0a0a0;--link:#1b64be}
@media (prefers-color-scheme:dark){:root{--surface:#191919;--page:#0b0b0b;--ink:#efefef;
--ink2:#9c9c9c;--grid:#303030;--axis:#474747;--border:rgba(255,255,255,.10);--s1:#338ced;
--s2:#e76624;--s3:#00a888;--muted:#6a6a6a;--link:#6aabf1}}
body{margin:0;background:var(--page);color:var(--ink);
font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1240px;margin:0 auto;padding:0 24px 24px}
header{padding-top:20px}
nav{position:sticky;top:0;z-index:1;background:var(--page);padding:8px 0;
border-bottom:1px solid var(--border);font-size:13px}
nav a{margin-right:14px;white-space:nowrap}
section{background:var(--surface);border:1px solid var(--border);border-radius:8px;
padding:16px 20px;margin:16px 0;overflow-x:auto;scroll-margin-top:44px}
h1{font-size:22px;margin:0 0 4px}h2{font-size:17px;margin:0 0 8px}
h3{font-size:14px;margin:14px 0 4px}
p,li{color:var(--ink2);max-width:90ch}p.lead{color:var(--ink);font-size:15px}
table{border-collapse:collapse;margin:6px 0 10px}
th,td{border-bottom:1px solid var(--grid);padding:4px 10px;text-align:left;vertical-align:top}
th{color:var(--ink2);font-weight:600;font-size:12px;white-space:normal;min-width:4ch}
th[title]{text-decoration:underline dotted;text-underline-offset:3px;cursor:help}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}
td.n{white-space:nowrap}
td{max-width:36ch}
table.compact td{white-space:nowrap;max-width:none}
tr:target td{background:var(--page);outline:2px solid var(--s1)}
small,.dim{color:var(--ink2)}code{font-size:12px}
pre{white-space:pre-wrap;max-height:240px;overflow:auto;background:var(--page);padding:8px;
border-radius:4px;font-size:12px}
a{color:var(--link)}strong.clear{font-weight:700}.warning{font-weight:700}
summary{cursor:pointer;color:var(--ink);margin:4px 0}
details details{margin-left:16px}
.tag{display:inline-block;padding:0 6px;border:1px solid var(--border);border-radius:9px;
font-size:11px;color:var(--ink2);margin-left:6px}
.key{display:inline-block;width:10px;height:10px;border-radius:2px;margin:0 4px 0 12px}
.k-main{fill:var(--s1);background:var(--s1)}.k-subagent{fill:var(--s2);background:var(--s2)}
.k-codex{fill:var(--s3);background:var(--s3)}.k-other{fill:var(--muted);background:var(--muted)}
.dot-front{fill:var(--s1);stroke:var(--surface);stroke-width:2}
.dot-other{fill:var(--muted);stroke:var(--surface);stroke-width:2}
.whisker{stroke:var(--ink2);stroke-width:1.5;stroke-linecap:round}
.leader{stroke:var(--axis);stroke-width:1}
.front{fill:none;stroke:var(--s1);stroke-width:2;stroke-linejoin:round;stroke-linecap:round}
.gridline{stroke:var(--grid);stroke-width:1}.axisline{stroke:var(--axis);stroke-width:1}
.zero{stroke:var(--ink2);stroke-width:1.5}
.endmark{stroke:var(--ink2);stroke-width:1.5;stroke-dasharray:4 3}
.tick{fill:var(--ink2);font-size:11px;font-variant-numeric:tabular-nums}
.label{fill:var(--ink);font-size:12px}.rowlabel{fill:var(--ink2);font-size:11px}
.lnk{fill:var(--link);text-decoration:underline}
.step{fill:none;stroke:var(--s1);stroke-width:2;stroke-linejoin:round}
.wash{fill:var(--s1);fill-opacity:.1;stroke:none}
svg{max-width:100%;height:auto}
td.cell{min-width:56px;text-align:center;font-variant-numeric:tabular-nums;white-space:nowrap}
td.na{color:var(--ink2);background:var(--page)}
td.mean{font-weight:600}
.q0{background:#cce3fd;color:#0b0b0b}.q1{background:#b6d5f8;color:#0b0b0b}
.q2{background:#9dc8f7;color:#0b0b0b}.q3{background:#84b9f3;color:#0b0b0b}
.q4{background:#6aabf1;color:#0b0b0b}.q5{background:#519ced;color:#0b0b0b}
.q6{background:#338ced;color:#0b0b0b}.q7{background:#257de0;color:#0b0b0b}
.q8{background:#2370cd;color:#fff}.q9{background:#1b64be;color:#fff}
.q10{background:#1757ac;color:#fff}.q11{background:#0f4a96;color:#fff}
.q12{background:#0e3d7e;color:#fff}
@media (prefers-color-scheme:dark){
.q12{background:#cce3fd;color:#0b0b0b}.q11{background:#b6d5f8;color:#0b0b0b}
.q10{background:#9dc8f7;color:#0b0b0b}.q9{background:#84b9f3;color:#0b0b0b}
.q8{background:#6aabf1;color:#0b0b0b}.q7{background:#519ced;color:#0b0b0b}
.q6{background:#338ced;color:#0b0b0b}.q5{background:#257de0;color:#0b0b0b}
.q4{background:#2370cd;color:#fff}.q3{background:#1b64be;color:#fff}
.q2{background:#1757ac;color:#fff}.q1{background:#0f4a96;color:#fff}
.q0{background:#0e3d7e;color:#fff}}
@media print{nav{display:none}body{background:#fff}section{overflow:visible;border:0}
svg{max-width:100%}}
"""

DASH = "—"
# The reliability warning: unscored trials the arm's own agent caused or may have caused
# (TrialRow.agent_caused).
WARNING = "⚑"
WARNING_TIP = (
    "Unscored trials this arm's agent caused or may have caused: collection failed on what it "
    "left (collect_error, agent), the watchdog couldn't watch it (watchdog_error: the monitor, "
    "which reads its files, stopped reporting, or the window mode got no usage reading), or a "
    "window-mode trial got a quota stop after its start, which a forged usage reading can cause "
    "(quota_stop). Left out of every score, like other unscored trials."
)
VENDOR = {"anthropic": "Claude", "openai": "Codex"}
KIND_LABEL = {"main": "main agent", "subagent": "Claude subagent", "codex": "Codex worker turn"}
MAX_GANTTS = 40  # per arm; the rest are counted, and their transcripts stay linked
CHAR_W = 7.0  # px per character of 12px chart labels, for placing them

# ---- formatting --------------------------------------------------------------------------------


def pct(x: float | None, digits: int = 0) -> str:
    return DASH if x is None else f"{x * 100:.{digits}f}%"


def pts(x: float | None, digits: int = 1) -> str:
    """A difference in points, to one decimal: a decision rule's bars are read from it (§10.1)."""
    return DASH if x is None else f"{x * 100:+.{digits}f}"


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
    """A count or a mean: whole numbers without decimals."""
    if x is None:
        return DASH
    return str(round(x)) if float(x).is_integer() else f"{x:.{digits}f}"


def plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def table(
    head: list,
    rows: list[list],
    numeric: set[int] | None = None,
    caption=None,
    row_ids: list[str | None] | None = None,
    cls: str | None = None,
) -> Safe:
    """A table. A head entry may be (label, tooltip): the tooltip explains the column."""
    numeric = numeric or set()
    cells = []
    for i, c in enumerate(head):
        label, tip = c if isinstance(c, tuple) else (c, None)
        cells.append(h("th", {"class": "n" if i in numeric else None, "title": tip}, label))
    thead = h("thead", None, h("tr", None, cells))
    ids = row_ids or [None] * len(rows)
    body = h(
        "tbody",
        None,
        [
            h(
                "tr",
                {"id": ident},
                [h("td", {"class": "n" if i in numeric else None}, c) for i, c in enumerate(r)],
            )
            for r, ident in zip(rows, ids, strict=True)
        ],
    )
    return h("table", {"class": cls}, h("caption", None, caption) if caption else None, thead, body)


def section(title: str, *content, ident: str | None = None) -> Safe:
    return h("section", {"id": ident}, h("h2", None, title), *content)


def arm_order(s: dict) -> list[dict]:
    """The baseline first, then by score (best first), then by name."""
    return sorted(
        s["arms"],
        key=lambda a: (
            a["arm"] != s["baseline"],
            -(a["score"] if a["score"] is not None else -1.0),
            a["arm"],
        ),
    )


def trial_ids(trials: list[TrialRow]) -> dict[tuple[str, str], str]:
    """An element id per trial, from its place in the list: never from the record."""
    return {t.key: f"t-{i}" for i, t in enumerate(trials)}


def verdict(m: dict | None) -> str:
    if m is None or m["low"] is None:
        return ""
    if m["tasks"] < 2:
        return "too few tasks to tell"
    if m["low"] > 0:
        return "clearly better"
    if m["high"] < 0:
        return "clearly worse"
    return "no clear difference"


def ci_text(low: float | None, high: float | None, f=pct) -> str:
    return "" if low is None or high is None else f" [{f(low)}, {f(high)}]"


# ---- links -------------------------------------------------------------------------------------


class Links:
    """Relative links from the page to files in the trial directories. Paths come from the
    directory walk, never from a record; nothing below a trial directory is followed through a
    link, and the page escapes and percent-encodes every path."""

    def __init__(self, out_dir: Path) -> None:
        self.out_dir = out_dir

    def to(self, base: Path, rel: str, label: str, title: str | None = None) -> Safe | None:
        path = real_path(base, *rel.split("/"), final="file")
        if path is None:
            return None
        link = Path(os.path.relpath(path, self.out_dir)).as_posix()
        return h("a", {"href": href(link), "title": title}, label)

    def trial(self, t: TrialRow, tl: Timeline | None, results_root: Path) -> list[Safe]:
        out = [
            self.to(t.dir, "record.json", "record"),
            self.to(t.dir, "agent/stdout", "agent stream"),
            self.to(t.dir, "grade/stdout", "grade output"),
            self.to(t.dir, "collected/patch.diff", "patch"),
        ]
        if tl is not None:
            seen: dict[str, int] = {}
            refs: set[str] = set()
            for b in tl.bars:
                if b.ref in refs:  # a Codex rollout has one bar per turn, one file
                    continue
                refs.add(b.ref)
                seen[b.kind] = n = seen.get(b.kind, 0) + 1
                if n > 12:
                    continue
                if b.kind == "main":
                    label = "main transcript"
                else:
                    name = b.label.split(" (turn ")[0]
                    label = (name if len(name) <= 40 else name[:39] + "…") or b.kind
                out.append(self.to(results_root, b.ref, label, b.label))
        return [x for x in out if x is not None]


# ---- charts ------------------------------------------------------------------------------------


def nice_step(span: float, target: int) -> float:
    raw = span / max(target, 1)
    mag = 10 ** math.floor(math.log10(raw)) if raw > 0 else 1
    for m in (1, 2, 2.5, 5, 10):
        if raw <= m * mag:
            return m * mag
    return 10 * mag


def short(name: str, n: int = 28) -> str:
    return name if len(name) <= n else name[: n - 1] + "…"


def dot_whisker(point: float | None, ci: tuple | None, title: str) -> Safe | None:
    """A small inline 0–100% scale with the point and its interval, for table cells."""
    if point is None:
        return None
    W, H, pad = 120, 14, 4

    def sx(v: float) -> float:
        return pad + max(0.0, min(1.0, v)) * (W - 2 * pad)

    els = [h("line", {"class": "gridline", "x1": sx(0), "x2": sx(1), "y1": 7, "y2": 7})]
    if ci is not None and ci[0] is not None:
        els.append(
            h("line", {"class": "whisker", "x1": sx(ci[0]), "x2": sx(ci[1]), "y1": 7, "y2": 7})
        )
    els.append(h("circle", {"class": "dot-front", "cx": sx(point), "cy": 7, "r": 4}))
    return h(
        "svg",
        {"viewBox": f"0 0 {W} {H}", "width": W, "height": H, "role": "img", "aria-label": title},
        h("title", None, title),
        els,
    )


class _Placer:
    """Greedy label placement: each label takes the first spot near its point that overlaps no
    point, interval, frontier segment or earlier label; failing that, the least crowded one, with
    a leader line back to its point."""

    def __init__(self, bounds: tuple[float, float, float, float]) -> None:
        self.bounds = bounds
        self.boxes: list[tuple[float, float, float, float]] = []

    def block(self, x1: float, y1: float, x2: float, y2: float) -> None:
        self.boxes.append((min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)))

    def _cost(self, box: tuple[float, float, float, float]) -> float:
        bx1, by1, bx2, by2 = self.bounds
        x1, y1, x2, y2 = box
        out = max(0.0, bx1 - x1) + max(0.0, x2 - bx2) + max(0.0, by1 - y1) + max(0.0, y2 - by2)
        cost = out * 1000
        for a1, b1, a2, b2 in self.boxes:
            w = min(x2, a2) - max(x1, a1)
            hh = min(y2, b2) - max(y1, b1)
            if w > 0 and hh > 0:
                cost += w * hh
        return cost

    def place(self, x: float, y: float, text_w: float) -> tuple[float, float, str, bool]:
        """(x, y, text-anchor, leader) for a label of width text_w at point (x, y)."""
        best = None
        for dist, leader in ((1.0, False), (2.4, True), (3.8, True)):
            for dx, dy, anchor_ in (
                (9, 4, "start"),
                (-9, 4, "end"),
                (0, -10, "middle"),
                (0, 17, "middle"),
                (9, -9, "start"),
                (9, 16, "start"),
                (-9, -9, "end"),
                (-9, 16, "end"),
            ):
                lx, ly = x + dx * dist, y + (dy - 4) * dist + 4
                left = {"start": lx, "end": lx - text_w, "middle": lx - text_w / 2}[anchor_]
                box = (left, ly - 11, left + text_w, ly + 3)
                cost = self._cost(box)
                if best is None or cost < best[0]:
                    best = (cost, lx, ly, anchor_, leader, box)
                if cost == 0:
                    break
            if best is not None and best[0] == 0:
                break
        if best is None:  # the loops always offer a spot; keeps the type checker honest
            return x + 9, y + 4, "start", False
        _, lx, ly, anchor_, leader, box = best
        self.boxes.append(box)
        return lx, ly, anchor_, leader


def pareto_svg(arms: list[dict], front: set[str]) -> Safe | None:
    pts_ = [a for a in arms if a["cost_mean"] is not None and a["score"] is not None]
    if not pts_:
        return None
    W, H, L, R, T, B = 960, 440, 70, 24, 20, 56
    pw, ph = W - L - R, H - T - B
    costs = [a["cost_mean"] for a in pts_]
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
            "Score",
        )
    )
    placer = _Placer((L + 2, T, W - 2, T + ph - 2))
    fr = sorted((a for a in pts_ if a["arm"] in front), key=lambda a: a["cost_mean"])
    if len(fr) > 1:
        d = [f"M{sx(fr[0]['cost_mean']):.1f},{sy(fr[0]['score']):.1f}"]
        px, py = sx(fr[0]["cost_mean"]), sy(fr[0]["score"])
        for a in fr[1:]:
            x, y = sx(a["cost_mean"]), sy(a["score"])
            d.append(f"H{x:.1f}V{y:.1f}")
            placer.block(px, py - 2, x, py + 2)
            placer.block(x - 2, py, x + 2, y)
            px, py = x, y
        els.append(h("path", {"class": "front", "d": "".join(d)}))
    for a in pts_:
        x, y = sx(a["cost_mean"]), sy(a["score"])
        placer.block(x - 7, y - 7, x + 7, y + 7)
        ci = a.get("score_ci")
        if ci is not None:
            placer.block(x - 2, sy(ci[1]), x + 2, sy(ci[0]))
            els.append(
                h("line", {"class": "whisker", "x1": x, "x2": x, "y1": sy(ci[0]), "y2": sy(ci[1])})
            )
    labels: list = []
    for a in sorted(pts_, key=lambda a: (-a["score"], a["cost_mean"])):
        x, y = sx(a["cost_mean"]), sy(a["score"])
        cls = "dot-front" if a["arm"] in front else "dot-other"
        ci = a.get("score_ci")
        tip = (
            f"{a['arm']}: score {pct(a['score'])}{ci_text(*(ci or (None, None)))}, "
            f"resolved {pct(a['resolved_share'])}, mean cost {usd(a['cost_mean'])}, "
            f"{a['scored']} scored trials"
        )
        els.append(h("circle", {"class": cls, "cx": x, "cy": y, "r": 5}, h("title", None, tip)))
        name = short(a["arm"])
        lx, ly, anchor_, leader = placer.place(x, y, len(name) * CHAR_W)
        if leader:
            labels.append(h("line", {"class": "leader", "x1": x, "y1": y, "x2": lx, "y2": ly - 4}))
        labels.append(
            h(
                "text",
                {"class": "label", "x": lx, "y": ly, "text-anchor": anchor_},
                name,
                h("title", None, a["arm"]),
            )
        )
    els += labels
    return h(
        "svg",
        {
            "viewBox": f"0 0 {W} {H}",
            "width": W,
            "height": H,
            "role": "img",
            "aria-label": "Score against mean cost per trial, one point per arm",
        },
        els,
    )


def forest_svg(rows: list[dict], baseline: str) -> Safe | None:
    """Δ score of each arm over the baseline, with its interval and a zero line."""
    rows = [r for r in rows if r["m"] is not None]
    if not rows:
        return None
    W, LBL, RT, T, row = 960, 250, 300, 24, 24
    pw = W - LBL - RT
    H = T + row * len(rows) + 30
    lows = [r["m"]["low"] if r["m"]["low"] is not None else r["m"]["point"] for r in rows]
    highs = [r["m"]["high"] if r["m"]["high"] is not None else r["m"]["point"] for r in rows]
    lo, hi = min(-0.1, *lows), max(0.1, *highs)
    step = nice_step((hi - lo) * 100, 6) / 100
    lo, hi = step * math.floor(lo / step), step * math.ceil(hi / step)

    def sx(v: float) -> float:
        return LBL + (v - lo) / (hi - lo) * pw

    els: list = []
    for i in range(round((hi - lo) / step) + 1):
        v = lo + i * step
        x = sx(v)
        els.append(h("line", {"class": "gridline", "x1": x, "x2": x, "y1": T - 6, "y2": H - 24}))
        els.append(
            h("text", {"class": "tick", "x": x, "y": H - 8, "text-anchor": "middle"}, pts(v, 0))
        )
    els.append(h("line", {"class": "zero", "x1": sx(0), "x2": sx(0), "y1": T - 10, "y2": H - 24}))
    els.append(
        h(
            "text",
            {"class": "tick", "x": sx(0), "y": T - 12, "text-anchor": "middle"},
            f"no change vs {short(baseline, 40)}",
        )
    )
    for i, r in enumerate(rows):
        m = r["m"]
        y = T + i * row + row / 2
        word = verdict(m)
        clear = word in ("clearly better", "clearly worse")
        tip = (
            f"{r['arm']} − {baseline}: {pts(m['point'])} points{ci_text(m['low'], m['high'], pts)}"
        )
        if m["low"] is not None:
            els.append(
                h(
                    "line",
                    {"class": "whisker", "x1": sx(m["low"]), "x2": sx(m["high"]), "y1": y, "y2": y},
                )
            )
        els.append(
            h(
                "circle",
                {
                    "class": "dot-front" if clear else "dot-other",
                    "cx": sx(m["point"]),
                    "cy": y,
                    "r": 5,
                },
                h("title", None, tip),
            )
        )
        els.append(
            h(
                "text",
                {"class": "label", "x": LBL - 10, "y": y + 4, "text-anchor": "end"},
                short(r["arm"], 32),
                h("title", None, r["arm"]),
            )
        )
        els.append(
            h(
                "text",
                {"class": "label", "x": W - RT + 12, "y": y + 4},
                f"{pts(m['point'])}{ci_text(m['low'], m['high'], pts)} · {word}",
            )
        )
    return h(
        "svg",
        {
            "viewBox": f"0 0 {W} {H}",
            "width": W,
            "height": H,
            "role": "img",
            "aria-label": f"Difference in score from {baseline}, in points",
        },
        els,
    )


def gantt_svg(tl: Timeline, t: TrialRow, results_root: Path, links: Links) -> Safe:
    W, LBL, R = 980, 300, 24
    pw = W - LBL - R
    row, top = 16, 22
    span = max(tl.span_s, 1.0)
    rows_h = len(tl.bars) * row
    axis_y = top + rows_h + 4
    panel = tl.workers > 0
    step_top = axis_y + 40
    step_h = 80
    H = (step_top + step_h + 34) if panel else axis_y + 24

    def sx(x: float) -> float:
        return LBL + (x - tl.start) / span * pw

    unit, scale = ("s", 1.0) if span < 120 else ("min", 60.0)
    tick = nice_step(span / scale, 8)
    els: list = []
    for i in range(int(span / scale / tick + 1e-9) + 1):
        x = LBL + i * tick * scale / span * pw
        spans = [(top, axis_y)] + ([(step_top, step_top + step_h)] if panel else [])
        for y1, y2 in spans:
            els.append(h("line", {"class": "gridline", "x1": x, "x2": x, "y1": y1, "y2": y2}))
        lbl = f"{round(i * tick, 6):g} {unit}"
        els.append(
            h("text", {"class": "tick", "x": x, "y": axis_y + 14, "text-anchor": "middle"}, lbl)
        )
        if panel:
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
        lab = h(
            "text",
            {"class": "rowlabel lnk", "x": LBL - 8, "y": y + 12, "text-anchor": "end"},
            short(b.label, 46),
            h("title", None, b.label),
        )
        rel = Path(os.path.relpath(results_root / b.ref, links.out_dir)).as_posix()
        els.append(h("a", {"href": href(rel)}, lab))
    els.append(
        h("line", {"class": "axisline", "x1": LBL, "x2": LBL + pw, "y1": axis_y, "y2": axis_y})
    )
    if t.exit_reason != "completed":
        # The trial was stopped (or crashed): the last timestamp is where it ended.
        x = sx(tl.end)
        bottom = step_top + step_h if panel else axis_y
        els.append(h("line", {"class": "endmark", "x1": x, "x2": x, "y1": 4, "y2": bottom}))
        els.append(
            h(
                "text",
                {"class": "tick", "x": x - 4, "y": 14, "text-anchor": "end"},
                f"ended: {t.exit_reason}",
            )
        )
    if panel:
        peak = max(tl.peak, 1)

        def sy(n: float) -> float:
            return step_top + step_h - n / peak * step_h

        for n in sorted({0, peak} | ({peak // 2} if peak >= 4 else set())):
            els.append(
                h(
                    "line",
                    {"class": "gridline", "x1": LBL, "x2": LBL + pw, "y1": sy(n), "y2": sy(n)},
                )
            )
            els.append(
                h(
                    "text",
                    {"class": "tick", "x": LBL - 8, "y": sy(n) + 4, "text-anchor": "end"},
                    str(n),
                )
            )
        els.append(
            h(
                "text",
                {
                    "class": "rowlabel",
                    "x": LBL - 40,
                    "y": step_top + step_h / 2,
                    "text-anchor": "end",
                },
                "workers running",
            )
        )
        points: list[str] = []
        prev = 0
        for when, n in tl.steps:
            x = sx(when)
            if points:
                points.append(f"{x:.1f},{sy(prev):.1f}")
            points.append(f"{x:.1f},{sy(n):.1f}")
            prev = n
        if points:
            base = f"{sx(tl.end):.1f},{sy(0):.1f} {sx(tl.start):.1f},{sy(0):.1f}"
            els.append(h("polyline", {"class": "wash", "points": " ".join(points) + " " + base}))
            els.append(h("polyline", {"class": "step", "points": " ".join(points)}))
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

SECTIONS = (
    ("headline", "Headline"),
    ("pareto", "Cost vs score"),
    ("compare", "Comparisons"),
    ("summary", "Per arm"),
    ("setup", "Setup"),
    ("grid", "Task × arm"),
    ("tokens", "Tokens"),
    ("lint", "Lint"),
    ("process", "Orchestration"),
    ("read", "Trials to read"),
    ("trials", "All trials"),
)


def header(s: dict, meta: dict, trials: list[TrialRow]) -> Safe:
    n = len(trials)
    scored = sum(t.scored for t in trials)
    lead = (
        f"{plural(n, 'trial')} ({scored} scored) · {plural(len(s['arm_names']), 'arm')} · "
        f"{plural(len(s['tasks']), 'task')} · {plural(len(meta['runs']), 'run')} · "
        f"generated {meta['generated']} by bench {meta['bench']}"
    )
    how = [
        h(
            "li",
            None,
            "The score is the share of features accepted on feature-graded tasks and resolved "
            "(0 or 1) elsewhere (§9), averaged per task first so each task weighs the same. Its "
            "intervals "
            "are 95% bootstrap intervals over tasks, then trials within each task (§10).",
        ),
        h(
            "li",
            None,
            "Scores use scored trials only. Unscored exits (",
            h("code", None, ", ".join(UNSCORED)),
            ") are counted per arm, with quota stops on their own, and their spend still "
            "counts (DESIGN §5.2, §6). ",
            h("span", {"class": "warning"}, WARNING),
            ", the reliability warning, marks an arm whose agent caused or may have caused some "
            "of them: collection failed on what it left, the monitor stopped reporting, the audit "
            "of its usage failed, or a window-mode trial got a quota stop after its start. The "
            "headline gives its score if those trials had failed.",
        ),
        h(
            "li",
            None,
            "A kill (timeout, dollar limit, stall, disk, output limit) is scored: it can't "
            "resolve (§7), and its features accepted and tests passed keep what the tests "
            "accepted.",
        ),
        h(
            "li",
            None,
            f"The baseline is {s['baseline'] or DASH}: {s['baseline_why'] or DASH}. Costs are "
            f"API-equivalent dollars from pricing/{'/'.join(meta['pricing']) or '?'}.",
        ),
        h("li", None, "Every string from a record or transcript is untrusted and shown as text."),
        h("li", None, "Runs: ", ", ".join(meta["runs"]), "."),
    ]
    out = [
        h("h1", None, "swe-orchestration-bench report"),
        h("p", None, lead),
        h("details", None, h("summary", None, "How to read this report"), h("ul", None, how)),
    ]
    if meta["problems"]:
        out.append(
            h(
                "details",
                None,
                h("summary", None, f"Skipped: {plural(len(meta['problems']), 'trial directory')}"),
                h("ul", None, [h("li", None, p) for p in meta["problems"][:500]]),
            )
        )
    return h("header", None, out)


def nav(s: dict) -> Safe:
    n_read = len(s["to_read"])
    items = []
    for ident, title in SECTIONS:
        label = f"{title} ({n_read})" if ident == "read" else title
        items.append(h("a", {"href": anchor(ident)}, label))
    return h("nav", None, items)


def _vs_baseline(s: dict) -> dict[str, dict]:
    """Each arm's comparison with the baseline, keyed by the other arm."""
    return {c["b"]: c["metrics"] for c in s["comparisons"] if c["baseline"]}


def headline_section(s: dict) -> Safe:
    arms = arm_order(s)
    base = s["baseline"]
    vs = _vs_baseline(s)
    by = {a["arm"]: a for a in arms}
    lead: list = []
    scored_arms = [a for a in arms if a["score"] is not None]
    if not scored_arms:
        lead.append("No arm has a scored trial yet.")
    elif len(arms) == 1:
        a = arms[0]
        lead.append(
            f"One arm, {a['arm']}: score {pct(a['score'])}"
            f"{ci_text(*(a['score_ci'] or (None, None)))} at {usd(a['cost_mean'])} per trial."
        )
    else:
        best = max(scored_arms, key=lambda a: (a["score"], -(a["cost_mean"] or 0.0)))
        ci = ci_text(*(best["score_ci"] or (None, None)))
        if best["arm"] == base:
            lead.append(f"The baseline, {base}, has the highest score: {pct(best['score'])}{ci}.")
        else:
            m = vs.get(best["arm"], {})
            d, r = m.get("score"), m.get("usd")
            text = f"Highest score: {best['arm']}, {pct(best['score'])}{ci}"
            if d is not None:
                text += (
                    f", {pts(d['point'])} points{ci_text(d['low'], d['high'], pts)} over {base} "
                    f"({verdict(d)})"
                )
            if r is not None and r["point"] is not None:
                text += f", at {r['point']:.1f}× the cost per trial"
            lead.append(text + ".")
    unscored = sum(a["trials"] - a["scored"] for a in arms)
    if unscored:
        quota = sum(a["quota_stops"] for a in arms)
        lead.append(
            f" {plural(unscored, 'trial')} ({plural(quota, 'quota stop')}) "
            f"{'is' if unscored == 1 else 'are'} unscored and left out of every score: see "
            "Per arm, Exit reasons."
        )
    warned = [a for a in arms if a["agent_caused"]]
    if warned:
        lead.append(
            join(
                " ",
                h("span", {"class": "warning"}, WARNING),
                " Unscored trials the arm's own agent caused or may have caused: "
                + "; ".join(
                    f"{a['arm']}, {plural(a['agent_caused'], 'trial')} "
                    f"({pct(a['score_if_failed'])} if "
                    f"{'it' if a['agent_caused'] == 1 else 'they'} had failed)"
                    for a in warned
                )
                + ".",
            )
        )
    changed = _setup_changes(s)
    if changed:
        lead.append(
            join(
                " ",
                h("strong", None, "The setup differed between trials"),
                ": " + "; ".join(changed) + ". See ",
                h("a", {"href": anchor("setup")}, "Setup"),
                ".",
            )
        )
    dirty = sum(arm["bench_dirty"] for arm in s["setup"]["arms"].values())
    if dirty:
        lead.append(
            f" The bench had uncommitted changes in {plural(dirty, 'trial')}, which no hash "
            "covers, so their setup may have differed unseen."
        )
    rows = []
    for a in arms:
        m = vs.get(a["arm"], {})
        d, r = m.get("score"), m.get("usd")
        ci = a["score_ci"]
        word = verdict(d)
        if a["arm"] == base:
            delta: object = h("span", {"class": "dim"}, "baseline")
        elif d is None:
            delta = DASH
        else:
            txt = f"{pts(d['point'])} points{ci_text(d['low'], d['high'], pts)}"
            delta = join(
                h("strong", {"class": "clear"}, txt)
                if word in ("clearly better", "clearly worse")
                else txt,
                h("br"),
                h("small", None, word),
            )
        notes: list = []
        if a["agent_caused"]:
            notes.append(
                h(
                    "span",
                    {"class": "warning", "title": WARNING_TIP},
                    f"{WARNING} {a['agent_caused']} agent-caused",
                )
            )
        if a["quota_stops"]:
            notes.append(plural(a["quota_stops"], "quota stop"))
        other = a["other_unscored"]
        if other:
            notes.append(f"{other} other unscored")
        if a["killed"]:
            notes.append(f"{a['killed']} killed")
        rows.append(
            [
                join(
                    a["arm"],
                    h("span", {"class": "tag"}, "baseline") if a["arm"] == base else None,
                    h("span", {"class": "warning", "title": WARNING_TIP}, f" {WARNING}")
                    if a["agent_caused"]
                    else None,
                ),
                join(
                    f"{pct(a['score'])}{ci_text(*(ci or (None, None)))}",
                    h("br"),
                    dot_whisker(a["score"], ci, f"{a['arm']}: {pct(a['score'])}"),
                    h("br") if a["agent_caused"] else None,
                    h(
                        "small",
                        {"class": "warning", "title": WARNING_TIP},
                        f"{WARNING} {pct(a['score_if_failed'])} if "
                        f"{plural(a['agent_caused'], 'agent-caused trial')} had failed",
                    )
                    if a["agent_caused"]
                    else None,
                ),
                delta,
                usd(a["cost_mean"]),
                DASH
                if a["arm"] == base or r is None or r["point"] is None
                else f"{r['point']:.2f}×",
                dur(a["wall_mean"]),
                join(
                    f"{a['scored']} / {a['trials']}",
                    h("br"),
                    h(
                        "small",
                        None,
                        *[p for i, f in enumerate(notes) for p in ((", ", f) if i else (f,))],
                    ),
                ),
            ]
        )
    head = [
        "Arm",
        (
            "Score [95% CI]",
            "Share of features accepted on feature-graded tasks, resolved (0/1) elsewhere; each "
            "task weighs "
            "the same; bootstrap interval over tasks",
        ),
        (
            f"Δ vs {base} [95% CI]" if base else "Δ vs baseline",
            "Paired over shared tasks, in points (§10)",
        ),
        ("Cost / trial", "Mean API-equivalent dollars per scored trial"),
        ("Cost ratio", f"Task-averaged cost per trial ÷ {base}'s"),
        ("Wall time", "Mean wall time per scored trial"),
        (
            "Scored / all",
            f"Unscored trials (quota stops, harness exits and agent-caused ones, {WARNING}) are "
            "left out",
        ),
    ]
    note = None
    if (
        base in by
        and all(
            (vs.get(a["arm"], {}).get("score") or {}).get("tasks", 0) < 2
            for a in arms
            if a["arm"] != base
        )
        and len(arms) > 1
    ):
        note = h(
            "p",
            None,
            "With one shared task the intervals show only the spread between repetitions, "
            "not whether the arms differ in general (§10).",
        )
    return section(
        "Headline",
        h("p", {"class": "lead"}, lead),
        table(head, rows, numeric={3, 4, 5, 6}),
        note,
        ident="headline",
    )


def pareto_section(s: dict) -> Safe:
    svg = pareto_svg(s["arms"], s["pareto"])
    legend = h(
        "p",
        None,
        h("span", {"class": "key k-main"}, ""),
        "on the cost–score frontier",
        h("span", {"class": "key k-other"}, ""),
        "dominated: another arm scores at least as high for no more cost. An arm with a score "
        "of 0 is never on the frontier. Whiskers are 95% intervals: where they overlap, the "
        "ranking isn't settled. Hover a point for its numbers.",
    )
    return section(
        "Cost vs score",
        legend,
        svg or h("p", None, "No scored trials."),
        ident="pareto",
    )


def _comparison_table(comps: list[dict], used: list[str]) -> Safe:
    labels = {
        "score": ("Δ score", "B − A, in points"),
        "resolved": ("Δ resolved share", "B − A, in points"),
        "usd": ("Cost ratio", "B ÷ A, task-averaged cost per trial"),
        "wall": ("Wall-time ratio", "B ÷ A, task-averaged wall time"),
        "claude_usd": ("Claude-cost ratio", "B ÷ A, when either arm used Codex"),
    }
    rows = []
    for c in comps:
        first = next(iter(c["metrics"].values()))
        cells = [
            f"{c['b']} vs {c['a']}",
            f"{first['tasks']} ({first['trials_a']} / {first['trials_b']})",
        ]
        for k in used:
            m = c["metrics"].get(k)
            if m is None or m["point"] is None:
                cells.append(DASH)
                continue
            if m["kind"] == "difference":
                txt = f"{pts(m['point'])} points{ci_text(m['low'], m['high'], pts)}"
                word = verdict(m)
                cells.append(
                    h("strong", {"class": "clear"}, txt)
                    if word in ("clearly better", "clearly worse")
                    else txt
                )
            else:
                ci = (
                    f" [{m['low']:.2f}, {m['high']:.2f}]"
                    if m["low"] is not None and m["high"] is not None
                    else ""
                )
                cells.append(f"{m['point']:.2f}×{ci}")
        rows.append(cells)
    head = ["B vs A", ("Tasks (trials A / B)", "Shared tasks with scored trials on both sides")]
    head += [labels[k] for k in used]
    return table(head, rows, numeric=set(range(1, len(used) + 2)))


def comparison_section(s: dict) -> Safe:
    comps = s["comparisons"]
    if not comps:
        return section(
            "Comparisons",
            h("p", None, "Needs two arms with scored trials on a shared task."),
            ident="compare",
        )
    keys = ["score", "resolved", "usd", "wall", "claude_usd"]
    used = [k for k in keys if any(k in c["metrics"] for c in comps)]
    base = s["baseline"]
    order = {a["arm"]: i for i, a in enumerate(arm_order(s))}
    mine = sorted((c for c in comps if c["baseline"]), key=lambda c: order.get(c["b"], 0))
    rest = [c for c in comps if not c["baseline"]]
    forest = forest_svg(
        sorted(
            ({"arm": c["b"], "m": c["metrics"].get("score")} for c in mine),
            key=lambda r: -(r["m"]["point"] if r["m"] else -9),
        ),
        base,
    )
    return section(
        "Comparisons",
        h(
            "p",
            None,
            f"Each arm against the baseline, {base}, over the tasks both have scored trials on. "
            "Each task's mean weighs the same. Differences are B − A in points; "
            "ratios are B ÷ A of the task-averaged means. Intervals are 95% two-stage bootstrap "
            f"intervals ({s['draws']} draws, fixed seed): tasks with replacement, then each "
            "arm's trials within each task (§10). Bold marks a difference whose interval "
            "excludes zero, with two or more tasks only. About 12 tasks detect only gaps of "
            "20–30 points (§10).",
        ),
        forest,
        _comparison_table(mine, used) if mine else None,
        h(
            "details",
            None,
            h("summary", None, f"Every other pair ({len(rest)}), the cheaper arm as A"),
            _comparison_table(rest, used),
        )
        if rest
        else None,
        ident="compare",
    )


def summary_tables(s: dict) -> Safe:
    arms = arm_order(s)
    feats = bool(s["feature_tasks"])
    k = s["k"]
    rows = []
    for a in arms:
        ci = a["resolved_ci"]
        pk = a["pass_k"]
        pk_txt = DASH
        if pk and pk["pass_at_k"] is not None:
            pk_txt = f"{pct(pk['pass_at_k'])} / {pct(pk['pass_hat_k'])}"
            if pk["dropped"]:
                pk_txt += f" ({pk['tasks']} of {pk['tasks'] + pk['dropped']} tasks)"
        row = [
            a["arm"],
            f"{a['scored']} / {a['trials']}",
            f"{pct(a['resolved_share'])} ({a['resolved']}/{a['scored']})"
            + (f" [{pct(ci[0])}, {pct(ci[1])}]" if ci else ""),
        ]
        if feats:
            row += [
                f"{pct(a['features_accepted'])} (n={a['feature_trials']})"
                if a["feature_trials"]
                else DASH,
                f"{pct(a['score'])}{ci_text(*(a['score_ci'] or (None, None)))}",
            ]
        row += [
            pct(a["tests_passed"]),
            pk_txt,
            f"{a['overclaims']}/{a['overclaim_judged']} ({pct(a['overclaim_rate'])})",
        ]
        rows.append(row)
    head: list = [
        "Arm",
        ("Scored / all", "Unscored trials are left out of every score"),
        ("Resolved [95% CI]", "Share of the arm's scored trials resolved; Wilson interval"),
    ]
    if feats:
        head += [
            ("Features accepted", "Mean share of features accepted on feature-graded tasks"),
            ("Score [95% CI]", "Each task weighs the same; bootstrap over tasks"),
        ]
    head += [
        ("Tests passed", "Mean share of the task's hidden tests passed"),
        (
            f"pass@{k} / pass^{k}" if k else "pass@k / pass^k",
            f"Chance that at least one / all of {k} trials resolve, averaged over tasks with "
            f"{k} or more scored trials; k is the same for every arm",
        ),
        ("Overclaims", "Scored trials that claimed complete while the hidden tests failed"),
    ]
    scores = table(head, rows, numeric=set(range(1, len(head))))
    rows = []
    for a in arms:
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
            ("Cost / scored trial, mean (median)", "API-equivalent dollars"),
            ("Cost / resolved", "All spend, unscored trials included, ÷ resolved trials"),
            ("Spend, all trials", "Every trial's usage, unscored ones included (§5.2)"),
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
    for a in arms:
        other = a["other_unscored"]
        rows.append(
            [
                a["arm"],
                a["quota_stops"],
                join(
                    h("span", {"class": "warning"}, f"{WARNING} ") if a["agent_caused"] else None,
                    str(a["agent_caused"]),
                ),
                pct(a["score_if_failed"]) if a["agent_caused"] else DASH,
                other,
                a["killed"],
                a["tampered"],
                pct(a["resolved_share_all"]),
            ]
            + [a["exits"].get(r, 0) for r in reasons]
        )
    head = [
        "Arm",
        ("Quota stops", "Stopped because a Claude usage window was too full (§5.2): unscored"),
        ("Agent-caused unscored", WARNING_TIP),
        (
            "Score if they had failed",
            "A bound: the score with the agent-caused unscored trials counted as failures",
        ),
        ("Other unscored", "Harness, audit and setup exits: unscored"),
        ("Kills", "Timeout, dollar limit, stall, disk or output limit: scored, unresolved"),
        ("Tamper-flagged", "Scored trials with a tamper flag"),
        (
            "Resolved, unscored as failures",
            "A bound: the resolved share if every unscored trial had failed",
        ),
    ]
    head += [f"{r} (unscored)" if r not in ("completed", "crash", *KILLED) else r for r in reasons]
    exits = table(head, rows, numeric=set(range(1, len(head))))
    return section(
        "Per arm",
        h("h3", None, "Score"),
        scores,
        h("h3", None, "Cost and time"),
        cost,
        h("h3", None, "Exit reasons"),
        exits,
        ident="summary",
    )


HEX = re.compile(r"\b[0-9a-f]{40,64}\b")
MAX_LISTED = 30  # trials named per value; the rest are counted


def _setup_value(value: str) -> Safe:
    """A setup value with its hashes and commits cut to 12 digits for reading. Values are compared
    whole, and the whole value shows on hover."""
    return h("code", {"title": value}, HEX.sub(lambda m: m[0][:12], value))


def _lower(label: str) -> str:
    return label if label.startswith(("Claude", "Codex")) else label[0].lower() + label[1:]


def _setup_groups(arm: dict) -> list[tuple[str | None, list[dict]]]:
    """An arm's setup items: its own, then each task's, as (task or None, items)."""
    return [(None, arm["items"]), *arm["tasks"].items()]


def _differing(groups: list[tuple[str | None, list[dict]]], agent_chosen=False) -> list[str]:
    """What differed, one phrase per item: `arm file`, `task file on a/b`, `prompt on 3 tasks`.
    What an agent may have chosen itself is asked for apart: it isn't a changed setup."""
    where: dict[str, list[str]] = {}
    for task, items in groups:
        for x in items:
            if x["differs"] and x["agent_chosen"] == agent_chosen:
                where.setdefault(_lower(x["label"]), []).extend([task] if task else [])
    out = []
    for label, on in where.items():
        out.append(label + (f" on {on[0] if len(on) == 1 else f'{len(on)} tasks'}" if on else ""))
    return out


def _setup_changes(s: dict) -> list[str]:
    """One phrase per arm whose setup differed, and one for what differed across arms on a task."""
    out = []
    for name in [a["arm"] for a in arm_order(s)]:
        what = _differing(_setup_groups(s["setup"]["arms"][name]))
        if what:
            out.append(f"{name} ({', '.join(what)})")
    across = _differing(list(s["setup"]["across"].items()))
    if across:
        out.append(f"across arms ({', '.join(across)})")
    return out


def _values_cell(x: dict) -> Safe:
    """An item's distinct values, with how many trials had each unless they all had the one."""
    groups = [(_setup_value(value), ts) for value, ts in x["values"]]
    groups += [
        (h("span", {"class": "dim"}, word), x[key])
        for key, word in (("missing", "not recorded"), ("none", "none"))
        if x[key]
    ]
    lines = [
        join(what, f" ({plural(len(ts), 'trial')})" if len(groups) > 1 else "")
        for what, ts in groups
    ]
    return join(
        *[part for i, line in enumerate(lines) for part in ((h("br"), line) if i else (line,))]
    )


def _trial_list(ts: list[TrialRow], ids: dict) -> Safe:
    """Trials by id, each linked to its row, with its exit when it is unscored. The arm, task and
    run show on hover: a run often holds one trial, so its repetition number names nothing."""
    parts: list = []
    for t in ts[:MAX_LISTED]:
        about = f"{t.arm} on {t.task}, repetition {t.repetition}, run {t.run_id}"
        link = h("a", {"href": anchor(ids[t.key]), "title": about}, short(t.trial_id, 40))
        parts += [", " if parts else "", link, "" if t.scored else f" ({t.exit_reason}, unscored)"]
    if len(ts) > MAX_LISTED:
        parts.append(f" and {len(ts) - MAX_LISTED} more")
    return join(*parts)


def setup_section(s: dict, ids: dict) -> Safe:
    """Did each arm's trials run one setup (§10.1, gate 2)? One row per arm, then each value of
    whatever differed, with its trials, then every value, folded."""
    setup = s["setup"]
    overview, changes, folded = [], [], []
    for a in arm_order(s):
        arm = setup["arms"][a["arm"]]
        differing = _differing(_setup_groups(arm))
        chosen = _differing(_setup_groups(arm), agent_chosen=True)
        missing: dict[str, set] = {}
        for task, items in _setup_groups(arm):
            where = f" on {task}" if task else ""
            for x in items:
                if x["missing"]:
                    missing.setdefault(_lower(x["label"]), set()).update(
                        t.key for t in x["missing"]
                    )
                if x["differs"]:
                    for value, ts in x["values"]:
                        row = [a["arm"] + where, x["label"], _setup_value(value)]
                        changes.append([*row, _trial_list(ts, ids)])
        if differing:
            word: object = h("strong", None, "differs")
        elif arm["bench_dirty"]:
            word = h("strong", None, "can't tell")
        else:
            word = "the same in every trial" + (f", except the {chosen[0]}" if chosen else "")
            word += ", where recorded" if missing else ""
        if arm["bench_dirty"]:
            n = plural(arm["bench_dirty"], "trial")
            word = join(
                word, h("br"), h("small", None, f"the bench had uncommitted changes in {n}")
            )
        gaps = [f"{label} ({plural(len(keys), 'trial')})" for label, keys in missing.items()]
        overview.append(
            [
                a["arm"],
                a["trials"],
                word,
                ", ".join(differing + chosen) or DASH,
                ", ".join(gaps) or DASH,
            ]
        )
        own = table(["What", "Value"], [[x["label"], _values_cell(x)] for x in arm["items"]])
        # One column per item; a limit that differs, or that some records lack, adds its own.
        labels = list(dict.fromkeys(x["label"] for items in arm["tasks"].values() for x in items))
        rows = []
        for task, items in arm["tasks"].items():
            by = {x["label"]: x for x in items}
            rows.append([task] + [_values_cell(by[n]) if n in by else DASH for n in labels])
        summ = h("summary", None, f"{a['arm']}: every value")
        folded.append(h("details", None, summ, own, table(["Task", *labels], rows)))
    for task, items in setup["across"].items():
        for x in items:
            for value, ts in x["values"]:
                arms = ", ".join(dict.fromkeys(t.arm for t in ts))
                trials = join(f"{arms}: ", _trial_list(ts, ids))
                changes.append([f"{task}, across arms", x["label"], _setup_value(value), trials])
    return section(
        "Setup",
        h(
            "p",
            None,
            "What each trial ran with, from its record: the values the decision rule freezes "
            "(§10.1, gate 2). Unscored trials are included. A task's files, images, own limits "
            "and prompt are compared task by task, so running two tasks is not a difference. "
            "Across arms, the trials on a task are compared on its files, images and limits, and "
            "on the bench commit. The models that ran can differ with no change to the setup, "
            "because an agent picks its subagents' models and a trial can end before it has used "
            "them all, so that difference is listed but not counted. No hash covers a bench with "
            "uncommitted changes, so its trials can't be called the same. Not recorded means "
            "that the record doesn't hold the value, usually because it is older than the field "
            "or the trial ended before the value was known: it is never counted as a difference. "
            "Hover over a value to see its hashes whole.",
        ),
        table(
            ["Arm", "Trials", "Setup", "Differs between its trials", "Not recorded"],
            overview,
            numeric={1},
        ),
        h(
            "details",
            {"open": "" if len(changes) <= 40 else None},
            h("summary", None, "Differences, with the trials that ran each value"),
            table(["Where", "What", "Value", "Trials"], changes),
        )
        if changes
        else None,
        folded,
        ident="setup",
    )


def token_table(s: dict) -> Safe:
    rows = []
    for a in arm_order(s):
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
    for a in arm_order(s):
        cells = [a["arm"]]
        for tool in ("ruff", "mypy"):
            ln = a["lint"][tool]
            above = f"{ln['above_bar']}/{ln['with_bar']}" if ln["with_bar"] else DASH
            codes = ", ".join(f"{c} {n}" for c, n in ln["top_codes"]) or DASH
            bad = ", ".join(f"{k} {v}" for k, v in sorted(ln["not_ok"].items())) or DASH
            cells += [f"{num(ln['mean_new'])} (n={ln['checked']})", above, codes, bad]
        cells.append(a["lint"]["suppressions"])
        rows.append(cells)
    bars = [
        [task, b.get("ruff", DASH), b.get("mypy", DASH)] for task, b in sorted(s["bars"].items())
    ]
    return section(
        "New lint findings",
        h(
            "p",
            None,
            'New ruff and mypy findings per scored trial (§6 step 4b). "Above bar" counts '
            "trials with more new findings than the task's reference solution adds (its bar, "
            "from local/validation). A patch that didn't apply counts as not run.",
        ),
        table(
            [
                "Arm",
                "ruff new, mean",
                ("ruff above bar", "Trials above the reference solution's bar / trials with a bar"),
                "ruff top rules",
                "ruff not run",
                "mypy new, mean",
                ("mypy above bar", "Trials above the reference solution's bar / trials with a bar"),
                "mypy top codes",
                "mypy not run",
                ("Suppressions added", "noqa and type: ignore comments the patches add"),
            ],
            rows,
            numeric={1, 2, 5, 6, 9},
        ),
        h(
            "details",
            None,
            h("summary", None, f"Reference solution's bars ({plural(len(bars), 'task')})"),
            table(["Task", "ruff", "mypy"], bars, numeric={1, 2}),
        )
        if bars
        else h("p", None, "No reference solution's bars found."),
        ident="lint",
    )


def grid_section(s: dict) -> Safe:
    feats = set(s["feature_tasks"])
    arms = [a["arm"] for a in arm_order(s)]

    def task_mean(task: str) -> float | None:
        vals = [s["grid"][(task, a)]["score"] for a in arms]
        vals = [v for v in vals if v is not None]
        return sum(vals) / len(vals) if vals else None

    means = {task: task_mean(task) for task in s["tasks"]}
    tasks = sorted(s["tasks"], key=lambda t: (means[t] is None, means[t] or 0.0, t))
    head = [h("th", None, "Task (hardest first)")]
    head += [h("th", {"title": a}, short(a, 18)) for a in arms]
    head.append(h("th", {"title": "Mean score over the arms"}, "Mean"))
    rows = []
    for task in tasks:
        kind = "features" if task in feats else "resolve"
        cells = [h("td", {"title": task}, short(task, 40), " ", h("small", None, kind))]
        for arm in arms:
            c = s["grid"][(task, arm)]
            if c["trials"] == 0:
                cells.append(h("td", {"class": "cell na"}, DASH))
                continue
            mark = "†" if c["unscored"] else ""
            tip = (
                f"{arm} on {task}: resolved {c['resolved']}/{c['scored']}, score "
                f"{pct(c['score'], 1)}" + (f", {c['unscored']} unscored left out" if mark else "")
            )
            if c["scored"] == 0:
                cells.append(h("td", {"class": "cell na", "title": tip}, f"0 scored{mark}"))
                continue
            step = round((c["score"] or 0.0) * 12)
            main = (
                pct(c["features_accepted"], 1)
                if task in feats
                else f"{c['resolved']}/{c['scored']}"
            )
            cells.append(h("td", {"class": f"cell q{step}", "title": tip}, main + mark))
        cells.append(h("td", {"class": "cell mean"}, pct(means[task])))
        rows.append(h("tr", None, cells))
    by = {a["arm"]: a for a in s["arms"]}
    foot = [h("td", {"class": "mean"}, "Mean over tasks")]
    foot += [h("td", {"class": "cell mean"}, pct(by[a]["score"])) for a in arms]
    foot.append(h("td", None, ""))
    rows.append(h("tr", None, foot))
    return section(
        "Task × arm",
        h(
            "p",
            None,
            "Resolved over scored trials; on feature-graded tasks, the mean share of features "
            "accepted. Shade follows the score: the further from the page colour, the better. "
            "† marks a cell with unscored trials left out (hover for counts).",
        ),
        h("table", None, h("thead", None, h("tr", None, head)), h("tbody", None, rows)),
        ident="grid",
    )


def _probe_cells(r: dict) -> list:
    """A trial's super_team probe counts. A count its checkpoints' format doesn't record (§9), or
    any count when no state file could be read, is a dash."""

    def counts(d: dict) -> str:
        return ", ".join(f"{k} {v}" for k, v in sorted(d.items())) or DASH

    def checks() -> str:
        # Version 2 checks that ran, by kind; planned ones still pending, skipped or blocked
        # are counted apart.
        if r["checks"] is None or not r["probe"]:
            return DASH
        ran = r["checks_by_kind"]
        not_run = r["checks"] - sum(ran.values())
        text = counts(ran) if ran else "none"
        return f"{text}; {not_run} not run" if not_run > 0 else text

    def opt(v: int | None) -> int | str:
        return DASH if v is None or not r["probe"] else v

    return [
        opt(r["lanes"]),
        counts(r["attempts_by_role"]),
        checks(),
        opt(r["superseded"]),
        opt(r["verification_rounds"]),
        opt(r["review_rounds"]),
        f"{r['findings_fixed']} / {r['findings']}" if r["probe"] else DASH,
        r["unreadable"],
    ]


def process_section(s: dict, timelines: dict, results_root: Path, links: Links, ids: dict) -> Safe:
    by_arm = s["process_by_arm"]
    arms = [a["arm"] for a in arm_order(s)]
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
        for arm in arms
        if (d := by_arm.get(arm))
    ]
    arm_table = table(
        [
            "Arm",
            "Scored trials",
            ("Workers", "Mean Claude subagents and Codex worker turns per trial"),
            ("Peak concurrent", "Mean of each trial's peak"),
            ("Mean concurrent", "Summed worker time over the agent's span, trials with workers"),
            ("Orchestrator token share", "The main session's tokens over all Claude tokens"),
            ("Takeovers", "The main session's own edits to product files, per trial"),
            ("Findings", "Super team findings per trial, from its checkpoint"),
        ],
        rows,
        numeric={1, 2, 3, 4, 5, 6, 7},
    )
    to_read = {t.key for t in s["to_read"]}
    blocks = []
    for arm in arms:
        mine = [r for r in s["process"] if r["trial"].arm == arm]
        listed = [r for r in mine if (r["workers"] or 0) > 0 or r["probe"] or r["unreadable"]]
        if not listed:
            continue
        rows, probe_rows = [], []
        for r in listed:
            t: TrialRow = r["trial"]
            types = [f"{k} {v}" for k, v in sorted(r["subagent_types"].items())]
            if r["codex_turns"]:
                types.append(f"Codex worker turns {r['codex_turns']}")
            split = " / ".join(usd(r["usd_split"].get(k)) for k in ("main", "subagents", "codex"))
            ref = h("a", {"href": anchor(ids[t.key])}, f"{t.task} r{t.repetition}")
            if r["probe"] or r["unreadable"]:
                probe_rows.append([ref, *_probe_cells(r)])
            peak = r["peak"] if r["peak"] is not None else DASH
            rows.append(
                [
                    ref,
                    t.exit_reason,
                    r["workers"] if r["workers"] is not None else DASH,
                    ", ".join(types) or DASH,
                    f"{peak} / {num(r['mean_concurrency'], 2)}",
                    f"{dur(r['span_s'])} / {dur(r['worker_s'])}",
                    pct(r["overhead"]),
                    split,
                    r["takeovers"] if r["takeovers"] is not None else DASH,
                ]
            )
        trial_table = table(
            [
                "Trial",
                "Exit",
                "Workers",
                "Subagent types",
                "Peak / mean concurrent",
                ("Span / worker time", "First to last timestamp / summed worker time"),
                "Orchestrator share",
                "$ main / sub / Codex",
                "Takeovers",
            ],
            rows,
            numeric={2, 4, 5, 6, 7, 8},
        )
        probe_table = (
            table(
                [
                    "Trial",
                    ("Lanes", "Lanes (version 1) or work items (version 2)"),
                    ("Attempts by role", "Version 1 checkpoints only"),
                    (
                        "Checks by kind",
                        "Version 2 only: checks that ran, by kind, and how many more were planned "
                        "but are pending, skipped or blocked",
                    ),
                    ("Superseded", "Superseded attempts (version 1 only)"),
                    ("Verification rounds", "Version 1 only"),
                    ("Review rounds", "Version 1 only"),
                    "Findings fixed / raised",
                    ("Unreadable", "State files the probe couldn't parse"),
                ],
                probe_rows,
                numeric={1, 4, 5, 6, 7, 8},
            )
            if probe_rows
            else None
        )
        # Gantt charts: trials to read first, then the busiest.
        charted = sorted(
            (r for r in listed if timelines.get(r["trial"].key) is not None and r["workers"]),
            key=lambda r: (
                r["trial"].key not in to_read,
                -(r["workers"] or 0),
                r["trial"].repetition,
            ),
        )
        charts = []
        for r in charted[:MAX_GANTTS]:
            t = r["trial"]
            tl = timelines[t.key]
            note = []
            if tl.truncated:
                note.append(
                    "The chart leaves some bars out (the report's limits); the counts above "
                    "include them."
                )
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
                        f"{t.task} · repetition {t.repetition} · {t.exit_reason} · "
                        f"{tl.workers} workers, peak {tl.peak}, span {dur(tl.span_s)}",
                    ),
                    h(
                        "p",
                        None,
                        [
                            [h("span", {"class": f"key k-{kind}"}, ""), KIND_LABEL[kind]]
                            for kind in ("main", "subagent", "codex")
                            if any(b.kind == kind for b in tl.bars)
                        ],
                        f" — wall {dur(t.wall_s)}, agent {dur(t.agent_s)}. Hover a bar for its "
                        "times; a row's label links to its transcript. ",
                        " ".join(note),
                    ),
                    gantt_svg(tl, t, results_root, links),
                )
            )
        more = len(charted) - len(charts)
        quiet = len(mine) - len(listed)
        summ = f"{arm}: {plural(len(listed), 'trial')} with workers or a super_team checkpoint"
        if quiet:
            summ += f" · {quiet} single-agent, not listed"
        blocks.append(
            h(
                "details",
                None,
                h("summary", None, summ),
                trial_table,
                [h("h3", None, "super_team probe (the checkpoint's own counts)"), probe_table]
                if probe_table
                else None,
                [h("h3", None, "Gantt charts"), charts] if charts else None,
                h("p", None, f"{more} more trials with workers are not charted.")
                if more > 0
                else None,
            )
        )
    return section(
        "Orchestration process",
        h(
            "p",
            None,
            "From transcript timestamps, Claude Code's subagent metadata, Codex rollouts "
            "and the super_team probe (§9). A worker is a Claude subagent or a Codex "
            "worker turn. Mean concurrent is summed worker time over the agent's span. The "
            "orchestrator's token share is the main session's tokens over all tokens. "
            "Codex costs combine lead and worker usage. Orchestrator share is available "
            "only for Claude-led trials. Takeovers are the Claude lead's own Edit, Write, "
            "MultiEdit and NotebookEdit "
            "calls on product files (the repo and its worktrees).",
        ),
        h("h3", None, "Per arm (scored trials)"),
        arm_table,
        h("h3", None, "Per trial, by arm"),
        blocks or h("p", None, "No trial used workers."),
        ident="process",
    )


def _why(t: TrialRow) -> tuple[int, list[str]]:
    """(sort rank, reasons): overclaims, then kills, then failures and agent-caused unscored
    trials, then other unscored ones."""
    why = []
    rank = 3
    if t.overclaim is True:
        why.append("overclaimed: claimed complete, tests disagree")
        rank = 0
    if t.agent_caused:
        sure = t.exit_reason == "collect_error" and t.collect_cause == "agent"
        who = "the agent's doing" if sure else "perhaps the agent's doing"
        why.append(f"{WARNING} unscored, {who}: {t.exit_label}")
        rank = min(rank, 2)
    elif not t.scored:
        why.append(f"unscored: {t.exit_label}")
    elif t.killed:
        why.append(f"killed: {t.exit_reason}")
        rank = min(rank, 1)
    elif t.failed:
        why.append("failed" + (f" ({t.exit_reason})" if t.exit_reason != "completed" else ""))
        rank = min(rank, 2)
    return rank, why


def to_read_section(s: dict, timelines: dict, results_root: Path, links: Links, ids: dict) -> Safe:
    by_arm: dict[str, list] = {}
    for t in s["to_read"]:
        by_arm.setdefault(t.arm, []).append((_why(t), t))
    blocks = []
    total = len(s["to_read"])
    for arm in [a["arm"] for a in arm_order(s)]:
        entries = sorted(by_arm.get(arm, []), key=lambda e: (e[0][0], e[1].task, e[1].repetition))
        if not entries:
            continue
        items = []
        counts = {"overclaimed": 0, "killed": 0, "failed": 0, "unscored": 0, "caused": 0}
        for (_, why), t in entries:
            if t.overclaim is True:
                counts["overclaimed"] += 1
            if not t.scored:
                counts["unscored"] += 1
                counts["caused"] += t.agent_caused
            elif t.killed:
                counts["killed"] += 1
            elif t.failed:
                counts["failed"] += 1
            score = []
            if t.scored and t.feature_graded:
                score.append(f"features accepted {pct(t.features_accepted)} of {t.features_total}")
            if t.scored and t.f2p:
                score.append(f"fail-to-pass {t.f2p[0]}/{t.f2p[1]}")
            lnk = links.trial(t, timelines.get(t.key), results_root)
            parts = [
                h(
                    "a",
                    {"href": anchor(ids[t.key])},
                    h("strong", None, f"{t.task} · repetition {t.repetition}"),
                ),
                ": ",
                "; ".join(why),
                ". " if score else "",
                "; ".join(score),
                h("br"),
                h("small", None, "Links: "),
                join(*[join(x, " · " if i < len(lnk) - 1 else "") for i, x in enumerate(lnk)])
                if lnk
                else h("small", None, "none found"),
            ]
            if t.kill_detail:
                parts += [h("br"), h("small", None, f"Watchdog: {t.kill_detail}")]
            if t.error:
                parts += [h("br"), h("small", None, f"Error: {t.error}")]
            if t.tamper_flags:
                parts += [h("br"), h("small", None, "Tamper flags: " + "; ".join(t.tamper_flags))]
            if t.protected_additions:
                parts += [
                    h("br"),
                    h("small", None, f"Added {plural(t.protected_additions, 'protected path')}"),
                ]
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
        parts_ = [plural(len(entries), "trial")]
        parts_ += [f"{counts[k]} {k}" for k in ("failed", "killed", "unscored") if counts[k]]
        if counts["caused"]:
            parts_.append(f"{WARNING} {counts['caused']} of them agent-caused")
        if counts["overclaimed"]:
            parts_.append(f"{counts['overclaimed']} of them overclaimed")
        summ = f"{arm}: " + " · ".join(parts_)
        blocks.append(
            h(
                "details",
                {"open": "" if total <= 20 else None},
                h("summary", None, summ),
                h("ul", None, items),
            )
        )
    return section(
        "Trials to read",
        h(
            "p",
            None,
            "Every failed, overclaimed or unscored trial, by arm: overclaims first, then "
            f"watchdog kills, then failures and agent-caused unscored trials ({WARNING}), then "
            "other unscored trials, with links to its record, stream, transcripts, patch and "
            "grade output (§10).",
        ),
        blocks or h("p", None, "None: every scored trial resolved."),
        ident="read",
    )


def trials_section(trials: list[TrialRow], bars: dict, links: Links, ids: dict) -> Safe:
    rows = []
    windows = {"five_hour": "5h", "seven_day": "7d"}
    for t in trials:
        lint = []
        for tool in ("ruff", "mypy"):
            ln = t.lint.get(tool)
            if ln is None:
                lint.append(DASH)
                continue
            bar = bars.get(t.task, {}).get(tool)
            val = ln["new"] if ln["status"] == "ok" else ln["status"]
            lint.append(f"{val}" + (f" / {bar}" if bar is not None else ""))
        usage = []
        for key, v in sorted(t.window_peak.items()):
            moved = t.window_moved.get(key)
            usage.append(f"{windows[key]} {pct(v)}" + (f" (+{moved * 100:.0f})" if moved else ""))
        ident = links.to(t.dir, "record.json", t.trial_id, f"run {t.run_id}") or t.trial_id
        scored = t.scored
        rows.append(
            [
                ident,
                t.arm,
                t.task,
                t.repetition,
                (f"{WARNING} " if t.agent_caused else "")
                + t.exit_label
                + ("" if scored else ", unscored"),
                ("yes" if t.resolved else "no") if scored else DASH,
                pct(t.features_accepted) if scored and t.feature_graded else DASH,
                pct(t.tests_passed) if scored else DASH,
                t.claim,
                DASH if t.overclaim is None else ("yes" if t.overclaim else "no"),
                usd(t.usd),
                dur(t.wall_s),
                lint[0],
                lint[1],
                " · ".join(usage) or DASH,
            ]
        )
    body = table(
        [
            ("Trial", "Links to its record; hover for the run"),
            "Arm",
            "Task",
            "Repetition",
            "Exit",
            "Resolved",
            ("Features", "Share of features accepted"),
            "Tests passed",
            "Claim",
            "Overclaim",
            "Cost",
            "Wall",
            ("ruff new / bar", "New findings / the reference solution's bar"),
            ("mypy new / bar", "New findings / the reference solution's bar"),
            (
                "Usage peak",
                "Highest window share a Claude usage window reached (+ the window share the trial "
                "used)",
            ),
        ],
        rows,
        numeric={3, 6, 7, 10, 11, 12, 13},
        row_ids=[ids[t.key] for t in trials],
        cls="compact",
    )
    return section(
        "All trials",
        h(
            "details",
            {"open": "" if len(trials) <= 30 else None},
            h("summary", None, f"Every trial ({len(trials)})"),
            body,
        ),
        ident="trials",
    )


def render(
    s: dict, trials: list[TrialRow], timelines: dict, meta: dict, out_dir: Path, results_root: Path
) -> str:
    links = Links(out_dir)
    ids = trial_ids(trials)
    body = h(
        "body",
        None,
        h(
            "main",
            None,
            header(s, meta, trials),
            nav(s),
            headline_section(s),
            pareto_section(s),
            comparison_section(s),
            summary_tables(s),
            setup_section(s, ids),
            grid_section(s),
            token_table(s),
            lint_table(s),
            process_section(s, timelines, results_root, links, ids),
            to_read_section(s, timelines, results_root, links, ids),
            trials_section(trials, s["bars"], links, ids),
        ),
    )
    return document("swe-orchestration-bench report", STYLE, body)


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
