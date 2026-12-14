"""The trial watchdog (DESIGN §7): the wall-clock, dollar, stall and disk limits, and the quota
stop.

A monitor container (bench/container/monitor.py) runs beside the agent with no network and the
trial volume read-only. It reports Claude and Codex usage read live from transcripts and
rollouts, disk use and the age of the newest change. The watchdog prices that usage, checks the
limits every half second and names the reason when it stops the agent. Claude's own
`--max-budget-usd` sees only the Claude process; the dollar limit covers Codex workers too.

Reports carry counts derived from agent-writable files. An agent can hide usage by forging or
deleting its transcripts, but not lower a count already reported: the final accounting takes
the largest value seen from the monitor, the collected files and the CLI's own stream.

The quota stop (DESIGN §5.2) reads the agent's stdout as it is written: the Claude CLI's
`rate_limit_event` readings of the subscription's usage windows.
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import BinaryIO

from bench import pricing, sandbox
from bench.errors import BenchError
from bench.runners import claude_code
from bench.task import Task
from bench.usage import _jsonl

GIB = 1 << 30
# Dollar limits, provisional until calibration sets each task's at about 3x the median (§7).
DEFAULT_USD = {"S": 5.0, "M": 15.0, "L": 30.0, "XL": 60.0}
KILL_REASONS = ("timeout", "output_limit", "dollar_limit", "stall", "disk")
# The quota stop keeps a reserve in the user's usage windows. Like a vendor's limit, it is not the
# arm's failure, so the trial is unscored (§5.2). Its usage still counts as spend.
QUOTA_STOPS = ("quota_stop",)
# Exit reasons as older trial records spell them, before the glossary.
OLD_EXIT_REASONS = {"budget": "dollar_limit", "quota": "quota_stop"}
QUOTA_STOP = 0.9  # stop when a usage window reaches this fraction (`bench run --quota-stop`)
READ_CHUNK = 4 << 20


@dataclass(frozen=True)
class Limits:
    wall_s: float
    usd: float | None
    stall_s: float
    max_repeat: int = 25  # the same tool call this many times in a row is a loop
    disk_bytes: int = 20 * GIB
    free_reserve: int = 5 * GIB  # never let Docker storage fall below this
    free_inode_reserve: int = 500_000  # nor its free inodes (empty files use no blocks)
    max_entries: int = 2_000_000
    unreadable_scans: int = 3  # entries hidden from the scan for this many scans in a row
    interval_s: float = 2.0
    scan_interval_s: float = 10.0
    silence_s: float = 90.0  # no monitor report for this long stops the trial, unscored
    quota_stop: float | None = QUOTA_STOP  # None: no quota stop

    @classmethod
    def for_task(cls, task: Task) -> Limits:
        b = task.limits
        return cls(
            wall_s=task.wall_minutes * 60,
            usd=b.usd_equiv if b.usd_equiv is not None else DEFAULT_USD[task.tier],
            stall_s=(b.stall_minutes or 15) * 60,
            disk_bytes=int((b.disk_gb or 20) * GIB),
        )


class UsageWindowStream:
    """Follows the agent's stdout file for the CLI's usage readings. Reads at most READ_CHUNK
    per poll and skips lines longer than the stream parser's limit."""

    def __init__(self, path: Path):
        self.path = path
        self.f: BinaryIO | None = None
        self.buf = b""
        self.skipping = False
        self.readings = 0
        self.last: dict[str, float | None] = {}
        self.peak: dict[str, float] = {}

    def poll(self) -> None:
        if self.f is None:
            try:
                self.f = self.path.open("rb")
            except OSError:
                return
        data = self.f.read(READ_CHUNK)
        if not data:
            return
        parts = (self.buf + data).split(b"\n")
        self.buf = parts.pop()
        for line in parts:
            if self.skipping:
                self.skipping = False
                continue
            self._line(line)
        if len(self.buf) > claude_code.MAX_EVENT_BYTES:
            self.buf, self.skipping = b"", True

    def _line(self, line: bytes) -> None:
        reading = claude_code.rate_reading(line)
        if reading is None:
            return
        self.readings += 1
        self.last = dict(reading["utilization"])
        for window, used in self.last.items():
            if used is not None:
                self.peak[window] = max(self.peak.get(window, 0.0), used)

    def over(self, limit: float) -> str | None:
        for window, used in sorted(self.peak.items()):
            if used >= limit:
                return f"{window} usage window at {used:.0%}, the stop is {limit:.0%}"
        return None

    def close(self) -> None:
        if self.f is not None:
            self.f.close()

    def summary(self) -> dict:
        return {"readings": self.readings, "last": self.last, "peak": self.peak}


class Watchdog:
    def __init__(self, limits: Limits, monitor: sandbox.Attached, prices: pricing.Pricing):
        self.limits, self.monitor, self.prices = limits, monitor, prices
        now = time.monotonic()
        self.report: dict | None = None
        self.reports = 0
        self.bad_reports = 0
        self.last_report_t = now
        self.tokens_key: str | None = None
        self.tokens_t = now
        self.output_bytes = 0
        self.output_t = now
        self.usd = 0.0
        # The largest count seen per vendor, model and class: a later report can't lower it,
        # even if the agent rewrites its files so usage is attributed to a cheaper model.
        self.peak_tokens: dict[str, _jsonl.Tokens] = {"claude": {}, "codex": {}}
        self.unreadable_run = 0
        self.last_scan_seq = 0
        self.peak = {"work_bytes": 0, "entries": 0, "usd": 0.0}
        self.reason: str | None = None
        self.detail = ""
        self.usage_windows: UsageWindowStream | None = None

    def watch_stream(self, path: Path) -> None:
        """Read the agent's stdout for usage-window readings (the quota stop)."""
        self.usage_windows = UsageWindowStream(path)

    # -- monitor reports -------------------------------------------------------------------------

    def poll(self) -> None:
        for line in self.monitor.lines():
            try:
                msg = json.loads(line)
            except ValueError:
                self.bad_reports += 1
                continue
            if not isinstance(msg, dict) or msg.get("type") != "report":
                self.bad_reports += 1
                continue
            try:
                self._absorb(msg)
            except (KeyError, TypeError, ValueError, BenchError):
                self.bad_reports += 1
                continue
            self.report = msg
            self.reports += 1
            self.last_report_t = time.monotonic()

    def _absorb(self, msg: dict) -> None:
        tokens = (msg["claude"]["tokens"], msg["codex"]["tokens"])
        key = json.dumps(tokens, sort_keys=True)
        if key != self.tokens_key:
            peak = {
                v: _jsonl.merge_lower_bounds(self.peak_tokens[v], t)
                for v, t in zip(("claude", "codex"), tokens, strict=True)
            }
            usd = self.prices.total(peak["claude"], peak["codex"])
            self.tokens_key, self.peak_tokens = key, peak
            self.tokens_t = time.monotonic()
            self.usd = usd
            self.peak["usd"] = max(self.peak["usd"], self.usd)
        disk = msg.get("disk")
        if disk and disk["seq"] != self.last_scan_seq:
            self.last_scan_seq = disk["seq"]
            self.unreadable_run = self.unreadable_run + 1 if disk["unreadable_dirs"] else 0
            self.peak["work_bytes"] = max(self.peak["work_bytes"], disk["bytes"])
            self.peak["entries"] = max(self.peak["entries"], disk["entries"])

    def wait_first(self, timeout_s: float) -> dict | None:
        """The first report with a disk scan, before the agent starts."""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline and self.monitor.alive():
            self.poll()
            if self.report and self.report.get("disk"):
                return self.report
            time.sleep(0.2)
        return None

    # -- limits ----------------------------------------------------------------------------------

    def _stop(self, reason: str, detail: str) -> str:
        self.reason, self.detail = reason, detail
        return reason

    def tick(self, output_bytes: int) -> str | None:
        now = time.monotonic()
        self.poll()
        lim = self.limits
        if output_bytes != self.output_bytes:
            self.output_bytes, self.output_t = output_bytes, now
        if not self.monitor.alive() or now - self.last_report_t > lim.silence_s:
            return self._stop("watchdog_error", "the monitor stopped reporting")
        if self.usage_windows is not None and lim.quota_stop is not None:
            self.usage_windows.poll()
            if hit := self.usage_windows.over(lim.quota_stop):
                return self._stop("quota_stop", hit)
        report = self.report
        if report is None:
            return None
        if lim.usd is not None and self.usd > lim.usd:
            return self._stop(
                "dollar_limit", f"${self.usd:.4f} API-equivalent > ${lim.usd:.2f} dollar limit"
            )
        free = report.get("free_bytes")
        if free is not None and free < lim.free_reserve:
            return self._stop("disk", f"Docker storage free {free} bytes")
        inodes = report.get("free_inodes")
        if inodes is not None and inodes < lim.free_inode_reserve:
            return self._stop("disk", f"Docker storage has {inodes} free inodes")
        disk = report.get("disk")
        if disk:
            if disk["over_limit"]:
                return self._stop("disk", f"more than {lim.max_entries} entries under /work")
            if disk["bytes"] > lim.disk_bytes:
                return self._stop("disk", f"/work uses {disk['bytes']} bytes > {lim.disk_bytes}")
            if disk["free_bytes"] < lim.free_reserve:
                return self._stop("disk", f"Docker storage free {disk['free_bytes']} bytes")
            if self.unreadable_run >= lim.unreadable_scans:
                return self._stop("disk", "unreadable entries hide disk use under /work")
        repeat = max(
            report["claude"]["max_repeated_tool_call"], report["codex"]["max_repeated_tool_call"]
        )
        if repeat >= lim.max_repeat:
            return self._stop("stall", f"the same tool call {repeat} times in a row")
        idle = min(now - self.tokens_t, now - self.output_t)
        age = report.get("activity_age_s")
        if age is not None:
            idle = min(idle, age + (now - self.last_report_t))
        if idle >= lim.stall_s:
            return self._stop("stall", f"no new tokens, output or file changes for {idle:.0f} s")
        return None

    def lower_bound(self) -> dict:
        """The largest usage the monitor reported, for the final accounting (DESIGN §7)."""
        return {v: {"tokens": t} for v, t in self.peak_tokens.items()}

    def summary(self) -> dict:
        report = self.report or {}
        disk = report.get("disk") or {}
        return {
            "limits": asdict(self.limits),
            "kill_reason": self.reason,
            "kill_detail": self.detail,
            "reports": self.reports,
            "bad_reports": self.bad_reports,
            "usd_equiv": round(self.usd, 6),
            "peak": self.peak,
            "last_disk": {k: disk.get(k) for k in ("bytes", "entries", "free_bytes", "seconds")},
            "monitor_overflow": self.monitor.overflow,
            "usage_windows": self.usage_windows.summary() if self.usage_windows else None,
        }
