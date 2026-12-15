"""`bench report` (DESIGN §9, §10, §13 M4): one self-contained HTML page from trial records.

records.py   find runs and read record.json files as untrusted data
timeline.py  worker intervals from the trials' redacted transcripts and rollouts
stats.py     Wilson intervals, pass@k and pass^k, the paired bootstrap over tasks
summary.py   the numbers, as plain data
markup.py    HTML built so that no string can become markup, and its auditor
html.py      the page: tables and hand-written SVG
"""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from bench import sandbox
from bench.paths import REPO_ROOT
from bench.report import html, records, summary, timeline
from bench.report.records import ReportError
from bench.security.redact import Redactor

RESULTS_DIR = REPO_ROOT / "results"
VALIDATION_DIR = REPO_ROOT / "local" / "validation"


@dataclass
class Built:
    path: Path
    summary: dict
    trials: list[records.TrialRow]
    problems: list[str]
    redactions: int


def build(
    runs: list[str] | None = None,
    results_root: Path = RESULTS_DIR,
    validation: Path = VALIDATION_DIR,
    out: Path | None = None,
    opts: summary.Options | None = None,
    timelines: bool = True,
) -> Built:
    opts = opts or summary.Options()
    if not 10 <= opts.draws <= 1_000_000:
        raise ReportError("--bootstrap must be between 10 and 1,000,000 draws")
    results_root = results_root.resolve()
    run_dirs = records.find_runs(results_root, list(runs or []))
    trials, problems = records.load_trials(results_root, run_dirs)
    if not trials:
        raise ReportError(
            f"no trial records under {results_root} in run(s) "
            f"{', '.join(d.name for d in run_dirs) or '(none)'}"
        )
    if opts.baseline is not None and opts.baseline not in {t.arm for t in trials}:
        raise ReportError(f"no trials of baseline arm {opts.baseline!r}")
    bars = records.reference_bars(validation)
    tls = {t.key: timeline.build(t, results_root) if timelines else None for t in trials}
    s = summary.summarize(trials, bars, tls, opts)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    out = (out or results_root / f"report-{stamp}.html").resolve()
    if out.suffix != ".html":
        raise ReportError("the report's file name must end in .html")
    head = sandbox.host_git_head(REPO_ROOT)
    meta = {
        "runs": [d.name for d in run_dirs],
        "generated": html.now(),
        "bench": f"{(head.get('commit') or '?')[:12]}{' (dirty)' if head.get('dirty') else ''}",
        "pricing": sorted({t.pricing for t in trials} - {""}),
        "problems": problems,
    }
    page = html.render(s, trials, tls, meta, out.parent, results_root)
    # Every input already went through redaction when its trial was published (§6); this is
    # the same check for the page itself before it reaches results/.
    data, n = Redactor().redact(page.encode("utf-8"))
    out.parent.mkdir(parents=True, exist_ok=True)
    # A new file each time (O_EXCL, mode 600), so a leftover or planted temp file can't lend
    # the report its mode; removed if anything fails before the rename.
    fd, tmp = tempfile.mkstemp(prefix=f".{out.name}.", suffix=".tmp", dir=out.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, out)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return Built(out, s, trials, problems, n)
