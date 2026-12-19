"""M2: usage parsers, pricing, the watchdog's limits, skill provenance and the new arm fields."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from bench import cli, pricing, provenance, watchdog
from bench.arm import load_arm
from bench.errors import FormatError
from bench.paths import REPO_ROOT
from bench.probes import super_team
from bench.runners import claude_code
from bench.task import load_task
from bench.usage import _jsonl, claude, codex

HAIKU = "claude-haiku-5-5"


def _line(obj: dict) -> bytes:
    return json.dumps(obj).encode()


def _assistant(ident: str, usage: dict, model: str = HAIKU, content: list | None = None) -> bytes:
    message = {"id": ident, "model": model, "usage": usage, "content": content or []}
    return _line({"type": "assistant", "requestId": ident, "message": message})


class ClaudeTranscriptTests(unittest.TestCase):
    def feed(self, t: claude.Transcripts, *lines: bytes, role: str = "main") -> None:
        for i, line in enumerate(lines):
            t.feed(line, path="/p/s.jsonl", role=role, line_no=i)

    def test_one_response_counts_once_and_duplicates_never_lower_it(self):
        t = claude.Transcripts()
        self.feed(
            t,
            _assistant("m1", {"input_tokens": 10, "output_tokens": 5}),
            _assistant("m1", {"input_tokens": 10, "output_tokens": 50}),
            _assistant("m1", {"input_tokens": 1, "output_tokens": 1}),  # forged, lower
        )
        self.assertEqual(t.totals()[HAIKU]["base"]["output"], 50)
        self.assertEqual(t.totals()[HAIKU]["base"]["input"], 10)
        self.assertEqual(t.summary()["responses"], 1)

    def test_cache_writes_split_by_duration_and_large_prompts_band(self):
        t = claude.Transcripts()
        usage = {
            "input_tokens": 1,
            "cache_read_input_tokens": 120_000,
            "cache_creation_input_tokens": 1000,
            "cache_creation": {"ephemeral_1h_input_tokens": 300},
        }
        self.feed(t, _assistant("m1", usage))
        counts = t.totals()[HAIKU]["100k+"]
        self.assertEqual((counts["cache_write_5m"], counts["cache_write_1h"]), (700, 300))
        # A forged 1h count can't exceed the total written.
        usage["cache_creation"] = {"ephemeral_1h_input_tokens": 10**9}
        t2 = claude.Transcripts()
        self.feed(t2, _assistant("m2", {**usage, "cache_read_input_tokens": 0}))
        self.assertEqual(t2.totals()[HAIKU]["base"]["cache_write_1h"], 1000)

    def test_roles_placeholders_and_bad_values(self):
        t = claude.Transcripts()
        self.feed(t, _assistant("a", {"output_tokens": 3}), role="subagent")
        self.feed(t, _assistant("s", {"output_tokens": 0}, model="<synthetic>"))
        self.feed(t, _assistant("n", {"output_tokens": -5, "input_tokens": "9"}))
        self.feed(t, b"{not json")
        s = t.summary()
        self.assertEqual(s["by_role"]["subagents"][HAIKU]["base"]["output"], 3)
        self.assertNotIn("invalid-model", s["tokens"])
        self.assertEqual(s["malformed_lines"], 1)
        self.assertEqual(s["tokens"][HAIKU]["base"]["output"], 3)

    def test_unusual_model_names_are_bounded(self):
        t = claude.Transcripts()
        for i in range(_jsonl.MAX_MODELS + 10):
            self.feed(t, _assistant(f"m{i}", {"output_tokens": 1}, model=f"claude-x-{i}"))
        self.feed(t, _assistant("bad", {"output_tokens": 1}, model="../../etc" * 20))
        totals = t.totals()
        self.assertLessEqual(len(totals), _jsonl.MAX_MODELS + 2)
        self.assertEqual(sum(_jsonl.model_sums(totals)[m]["output"] for m in totals), 61)

    def test_repeated_tool_calls(self):
        t = claude.Transcripts()
        call = [{"type": "tool_use", "id": "", "name": "Bash", "input": {"command": "ls"}}]
        for i in range(4):
            call[0]["id"] = f"t{i}"
            self.feed(t, _assistant(f"m{i}", {}, content=call))
        call[0]["id"] = "t3"  # the same block written again isn't another call
        self.feed(t, _assistant("m9", {}, content=call))
        self.assertEqual(t.summary()["max_repeated_tool_call"], 4)

    def test_live_tail_reads_only_new_lines_and_survives_replacement(self):
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / "projects" / "-work-repo"
            proj.mkdir(parents=True)
            f = proj / "s.jsonl"
            f.write_bytes(_assistant("m1", {"output_tokens": 7}) + b"\n")
            t = claude.Transcripts()
            t.scan(str(Path(td) / "projects"))
            with f.open("ab") as out:
                out.write(_assistant("m2", {"output_tokens": 1}) + b"\n" + b'{"partial')
            t.scan(str(Path(td) / "projects"))
            self.assertEqual(t.totals()[HAIKU]["base"]["output"], 8)
            # The agent replaces the file with a shorter, lower copy: counts can't go down.
            f.unlink()
            f.write_bytes(_assistant("m1", {"output_tokens": 1}) + b"\n")
            t.scan(str(Path(td) / "projects"))
            self.assertEqual(t.totals()[HAIKU]["base"]["output"], 8)
            (proj / "link.jsonl").symlink_to(f)
            t.scan(str(Path(td) / "projects"))
            self.assertEqual(t.totals()[HAIKU]["base"]["output"], 8)

    def test_stream_model_usage(self):
        got = claude.stream_usage(
            {
                HAIKU: {
                    "inputTokens": 6,
                    "outputTokens": 1428,
                    "cacheReadInputTokens": 49361,
                    "cacheCreationInputTokens": 8412,
                },
                "bad": "x",
            }
        )
        self.assertEqual(got[HAIKU]["base"]["cache_write_5m"], 8412)
        self.assertNotIn("bad", got)


class CodexRolloutTests(unittest.TestCase):
    def record(self, rid: str, usage: dict, model: str = "gpt-6-luna") -> bytes:
        payload = {"response_id": rid, "model": model, "usage": usage}
        return _line({"type": "token_usage_record", "payload": payload})

    def count(self, total: dict, rate_limits: dict | None = None) -> bytes:
        payload = {"type": "token_count", "info": {"total_token_usage": total}}
        if rate_limits is not None:
            payload["rate_limits"] = rate_limits
        return _line({"type": "event_msg", "payload": payload})

    def test_records_dedupe_and_input_includes_cached(self):
        r = codex.Rollouts()
        usage = {"input_tokens": 100, "cached_input_tokens": 60, "output_tokens": 9}
        for _ in range(2):
            r.feed(self.record("r1", usage), path="/s/a.jsonl")
        got = r.totals()["gpt-6-luna"]["base"]
        self.assertEqual((got["input"], got["cache_read"], got["output"]), (40, 60, 9))

    def test_totals_beyond_records_are_charged_as_unattributed(self):
        r = codex.Rollouts()
        r.feed(self.record("r1", {"input_tokens": 10, "output_tokens": 10}), path="/s/a.jsonl")
        r.feed(self.count({"input_tokens": 500, "output_tokens": 10}), path="/s/a.jsonl")
        totals = r.totals()
        self.assertEqual(totals["unattributed"]["base"]["input"], 490)
        self.assertEqual(
            pricing.current().cost("openai", totals)["unpriced_models"], ["unattributed"]
        )

    def test_latest_window_across_rollouts_still_audits_older_events(self):
        r = codex.Rollouts()
        for path, timestamp, used, credits in (
            ("lead", "2026-12-19T13:04:39Z", 42, False),
            ("worker", "2026-12-19T13:04:35Z", 41, True),
            ("other", None, 40, False),
        ):
            limits = {
                "plan_type": "plus",
                "credits": {"has_credits": credits},
                "primary": {"used_percent": used},
            }
            event = json.loads(self.count({}, limits))
            r.feed(_line({**event, "timestamp": timestamp}), path=path)
        self.assertEqual(r.usage_windows["primary"]["used_percent"], 42)
        self.assertFalse(r.audit()["ok"])

    def test_subscription_audit(self):
        good = {"plan_type": "plus", "credits": {"has_credits": False}}
        cases = [
            (None, False),  # usage without any rate-limit reading
            ({"plan_type": "plus"}, False),  # no credits object
            ({"plan_type": "plus", "credits": {"has_credits": True}}, False),
            (good, True),
        ]
        for rl, ok in cases:
            r = codex.Rollouts()
            r.feed(self.record("r1", {"output_tokens": 1}), path="/s/a.jsonl")
            r.feed(self.count({"output_tokens": 1}, rl), path="/s/a.jsonl")
            with self.subTest(rate_limits=rl):
                self.assertIs(r.audit()["ok"], ok)
        self.assertTrue(codex.Rollouts().audit()["ok"])  # no Codex use at all


class MergeTests(unittest.TestCase):
    def test_lower_bounds_raise_but_never_lower(self):
        files = {HAIKU: {"100k+": {"input": 5, "output": 10}}}
        stream = {HAIKU: {"base": {"input": 2, "output": 30}}, "claude-x": {"base": {"output": 4}}}
        merged = _jsonl.merge_lower_bounds(files, stream)
        self.assertEqual(merged[HAIKU]["100k+"], {"input": 5, "output": 10})
        self.assertEqual(merged[HAIKU]["base"], {"output": 20})
        self.assertEqual(merged["claude-x"]["base"], {"output": 4})
        self.assertEqual(_jsonl.excess(files, stream), {HAIKU: {"input": 3}})
        self.assertFalse(_jsonl.same_totals(files, stream))


class PricingTests(unittest.TestCase):
    def test_astra_and_sol_standard_prices(self):
        table = pricing.current()
        for model, short, long in (
            ("gpt-6.3-astra", (8, 40, 0.4, 10), (16, 60, 0.8, 20)),
            ("gpt-6.2-sol", (2, 10, 0.1, 2.5), (4, 15, 0.2, 5)),
        ):
            rates = table.models["openai"][model]
            self.assertEqual(rates.above, 272_000)
            for band, expected in (("100k+", short), ("272k+", long)):
                classes = ("input", "output", "cache_read", "cache_write")
                self.assertEqual(rates.for_band(band), dict(zip(classes, expected, strict=True)))

    def test_matches_claude_code_cost_for_the_m1_haiku_run(self):
        tokens = {HAIKU: {"base": {"input": 6, "output": 1428, "cache_read": 49361}}}
        tokens[HAIKU]["base"]["cache_write_1h"] = 8412
        # Claude Code reported costUSD 0.00289061 for this run (DESIGN §13.2).
        self.assertAlmostEqual(
            pricing.current().cost("anthropic", tokens)["usd"], 0.00289061, places=8
        )

    def test_long_context_band_and_ceiling(self):
        p = pricing.current()
        long = p.cost("anthropic", {HAIKU: {"100k+": {"input": 1_000_000}}})["usd"]
        base = p.cost("anthropic", {HAIKU: {"base": {"input": 1_000_000}}})["usd"]
        self.assertGreater(long, base)
        forged = p.cost("openai", {"gpt-free": {"base": {"output": 1_000_000}}})
        self.assertEqual(forged["usd"], p.ceiling["openai"]["output"])
        with self.assertRaises(FormatError):
            p.cost("openai", {"gpt-6-luna": {"1k+": {"output": 1}}})

    def test_bad_price_files_refused(self):
        good = (REPO_ROOT / "pricing").glob("*.yaml").__next__().read_text()
        cases = {
            "above: 272000": "above: 5",
            "output: 0.50": "output: -0.50",
            "gpt-6-luna:": "gpt 6 luna:",
        }
        for old, new in cases.items():
            self.assertIn(old, good)
            with tempfile.TemporaryDirectory() as td, self.subTest(new=new):
                path = Path(td) / "p.yaml"
                path.write_text(good.replace(old, new, 1))
                with self.assertRaises(FormatError):
                    pricing.load(path)


class FakeMonitor:
    def __init__(self) -> None:
        self.queue: list[bytes] = []
        self.overflow = False
        self.running = True

    def lines(self) -> list[bytes]:
        q, self.queue = self.queue, []
        return q

    def alive(self) -> bool:
        return self.running


def _report(
    seq: int,
    tokens: dict | None = None,
    *,
    repeat: int = 0,
    unreadable: int = 0,
    free: int = 100 << 30,
    used: int = 0,
    age: float | None = 0.0,
    inodes: int | None = 10_000_000,
) -> bytes:
    return _line(
        {
            "type": "report",
            "seq": seq,
            "claude": {"tokens": tokens or {}, "max_repeated_tool_call": repeat},
            "codex": {"tokens": {}, "max_repeated_tool_call": 0},
            "disk": {
                "seq": seq,
                "bytes": used,
                "entries": 10,
                "over_limit": False,
                "unreadable_dirs": unreadable,
                "free_bytes": free,
            },
            "activity_age_s": age,
            "free_bytes": free,
            "free_inodes": inodes,
        }
    )


def _codex_report(seq: int, tokens: dict) -> bytes:
    rep = json.loads(_report(seq))
    rep["codex"]["tokens"] = tokens
    return _line(rep)


def _usage_reading(five_hour: float, seven_day: float = 0.2, resets_at: int = 1797020400) -> bytes:
    """One usage reading as the Claude CLI writes it to stdout (DESIGN §5.2)."""
    windows = {
        "five_hour": {"utilization": five_hour, "resetsAt": resets_at},
        "seven_day": {"utilization": seven_day, "status": "allowed"},
    }
    info = {"isUsingOverage": False, "unifiedWindows": windows}
    return _line({"type": "rate_limit_event", "rate_limit_info": info}) + b"\n"


def _start(five_hour: float, seven_day: float = 0.2, resets_at: int = 1797020400) -> dict:
    """A start reading as the window probe returns it (DESIGN §5.2)."""
    return claude_code.rate_reading(_usage_reading(five_hour, seven_day, resets_at))


def copy(ns: argparse.Namespace, **changes) -> argparse.Namespace:
    return argparse.Namespace(**(vars(ns) | changes))


class WatchdogTests(unittest.TestCase):
    def dog(self, **limits) -> tuple[watchdog.Watchdog, FakeMonitor]:
        mon = FakeMonitor()
        lim = watchdog.Limits(wall_s=600, usd=1.0, stall_s=60, **limits)
        return watchdog.Watchdog(lim, mon, pricing.current()), mon

    def test_dollar_limit(self):
        dog, mon = self.dog()
        mon.queue.append(_report(1, {HAIKU: {"base": {"output": 1_000_000}}}))
        self.assertIsNone(dog.tick(0))  # $0.50
        mon.queue.append(_report(2, {HAIKU: {"base": {"output": 3_000_000}}}))
        self.assertEqual(dog.tick(0), "dollar_limit")

    def test_disk_limits(self):
        for kwargs, report in (
            ({}, _report(1, used=21 << 30)),
            ({}, _report(1, free=1 << 30)),
        ):
            dog, mon = self.dog(**kwargs)
            mon.queue.append(report)
            self.assertEqual(dog.tick(0), "disk")

    def test_inode_reserve(self):
        dog, mon = self.dog()
        mon.queue.append(_report(1, inodes=None))  # not reported by this filesystem
        self.assertIsNone(dog.tick(0))
        mon.queue.append(_report(2, inodes=1000))
        self.assertEqual(dog.tick(0), "disk")
        self.assertIn("inodes", dog.detail)

    def test_a_later_report_cannot_reprice_usage_downward(self):
        dog, mon = self.dog()
        ceiling = {"unattributed": {"base": {"output": 1_000_000}}}
        cheap = {"gpt-6-luna": {"base": {"output": 1_000_000}}}
        mon.queue.append(_codex_report(1, ceiling))
        dog.tick(0)
        first = dog.usd
        mon.queue.append(_codex_report(2, cheap))  # the same output, now claimed by Luna
        dog.tick(0)
        self.assertGreaterEqual(dog.usd, first)
        self.assertIn("unattributed", dog.lower_bound()["codex"]["tokens"])

    def test_unreadable_directories_need_consecutive_scans(self):
        dog, mon = self.dog(unreadable_scans=3)
        for seq, n, want in ((1, 1, None), (2, 1, None), (3, 0, None), (4, 1, None), (5, 1, None)):
            mon.queue.append(_report(seq, unreadable=n))
            self.assertEqual(dog.tick(0), want, seq)
        mon.queue.append(_report(6, unreadable=2))
        self.assertEqual(dog.tick(0), "disk")

    def test_stall_and_loops(self):
        dog, mon = self.dog(max_repeat=5)
        mon.queue.append(_report(1, repeat=5))
        self.assertEqual(dog.tick(0), "stall")
        self.assertIn("same tool call", dog.detail)
        dog, mon = self.dog()
        mon.queue.append(_report(1, age=0.0))
        self.assertIsNone(dog.tick(10))
        dog.tokens_t = dog.output_t = time.monotonic() - 120
        mon.queue.append(_report(2, age=5.0))  # a file changed 5 s ago
        self.assertIsNone(dog.tick(10))
        mon.queue.append(_report(3, age=120.0))
        self.assertEqual(dog.tick(10), "stall")

    def test_monitor_failures_stop_the_trial_unscored(self):
        dog, mon = self.dog()
        mon.queue += [b"not json", _line({"type": "report"}), _line([1])]
        self.assertIsNone(dog.tick(0))
        self.assertEqual(dog.bad_reports, 3)
        dog.last_report_t -= 1000
        self.assertEqual(dog.tick(0), "watchdog_error")
        dog, mon = self.dog()
        mon.running = False
        self.assertEqual(dog.tick(0), "watchdog_error")

    def test_quota_stop_reads_the_stream_as_it_is_written(self):
        def rate(five_hour, seven_day=0.2):
            windows = {
                "five_hour": {"utilization": five_hour, "resetsAt": 1797020400},
                "seven_day": {"utilization": seven_day, "status": "allowed"},
            }
            info = {"isUsingOverage": False, "unifiedWindows": windows}
            return _line({"type": "rate_limit_event", "rate_limit_info": info}) + b"\n"

        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "stdout"
            dog, mon = self.dog()
            dog.watch_stream(out)
            mon.queue.append(_report(1))
            self.assertIsNone(dog.tick(0))  # no stdout file yet
            with out.open("wb", buffering=0) as f:
                f.write(_line({"type": "system", "subtype": "init"}) + b"\n" + rate(0.5))
                self.assertIsNone(dog.tick(0))
                # A reading split across writes, an oversized line, a malformed reading and
                # one quoted inside another event's text all leave the stop alone.
                high = rate(0.95)
                f.write(high[:20])
                self.assertIsNone(dog.tick(0))
                huge = b'{"type": "rate_limit_event", "x": "' + b"a" * (5 << 20) + b'"}\n'
                quoted = _line({"type": "assistant", "text": high.decode()}) + b"\n"
                bad = _line({"type": "rate_limit_event", "rate_limit_info": "wrong"}) + b"\n"
                f.write(high[20:].replace(b"0.95", b"0.89") + huge + quoted + bad)
                self.assertIsNone(dog.tick(0))
                self.assertIsNone(dog.tick(0))
                self.assertEqual(dog.usage_windows.readings, 2)
                self.assertEqual(dog.usage_windows.last, {"five_hour": 0.89, "seven_day": 0.2})
                f.write(rate(0.4, seven_day=0.9))
                self.assertEqual(dog.tick(0), "quota_stop")
            self.assertIn("seven_day usage window at 90%", dog.detail)
            self.assertEqual(
                dog.summary()["usage_windows"]["peak"], {"five_hour": 0.89, "seven_day": 0.9}
            )
            dog.usage_windows.close()

            off, mon = self.dog(quota_stop=None)
            off.watch_stream(out)
            mon.queue.append(_report(1))
            self.assertIsNone(off.tick(0))
            off.usage_windows.close()

    # The finish rule (DESIGN §7): a CLI that gave its final reply and stays open, idle, on
    # background work ends the trial as completed, not as a stall.
    RESULT = _line({"type": "result", "subtype": "success", "result": "done"}) + b"\n"
    INIT = _line({"type": "system", "subtype": "init"}) + b"\n"

    def go_idle(self, dog: watchdog.Watchdog, mon: FakeMonitor, seq: int, **report) -> None:
        """Nothing new for two minutes, past the 60 s stall limit."""
        dog.tokens_t = dog.output_t = time.monotonic() - 120
        mon.queue.append(_report(seq, age=120.0, **report))

    def ended(
        self, stdout: bytes, finish_rule: bool = True, **limits
    ) -> tuple[str | None, watchdog.Watchdog]:
        """What the watchdog says once the agent, having written `stdout`, goes idle."""
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "stdout"
            out.write_bytes(stdout)
            dog, mon = self.dog(**limits)
            dog.watch_stream(out, finish_rule=finish_rule)
            mon.queue.append(_report(1))
            self.assertIsNone(dog.tick(len(stdout)))
            self.go_idle(dog, mon, 2)
            try:
                return dog.tick(len(stdout)), dog
            finally:
                dog.usage_windows.close()

    def test_a_finished_cli_left_open_ends_the_trial_as_completed(self):
        for limits in ({}, {"quota_stop": None}):  # the stream is read with no quota stop too
            got, dog = self.ended(self.INIT + self.RESULT, **limits)
            self.assertEqual(got, watchdog.FINISHED, limits)
            self.assertIsNone(dog.reason)  # not a kill
            summary = dog.summary()
            self.assertIsNone(summary["kill_reason"])
            self.assertIn("after the agent's final reply, no new tokens", summary["finished"])
        # More than one poll's worth of stream before the final reply is read to its end.
        tool = _line({"type": "user", "content": "x" * (1 << 20)}) + b"\n"
        got, _ = self.ended(self.INIT + tool * 9 + self.RESULT)
        self.assertEqual(got, watchdog.FINISHED)

    def test_the_finish_rule_is_off_unless_the_trial_asks_for_it(self):
        # A command arm's stdout may relay a worker's final reply while the arm itself still
        # works (DESIGN §7), so its trial watches the stream without the finish rule.
        got, dog = self.ended(self.INIT + self.RESULT, finish_rule=False)
        self.assertEqual(got, "stall")
        self.assertIsNone(dog.summary()["finished"])

    def test_an_idle_cli_without_a_final_reply_last_is_a_stall(self):
        assistant = _line({"type": "assistant", "message": {"content": []}}) + b"\n"
        quoted = _line({"type": "assistant", "text": self.RESULT.decode()}) + b"\n"
        huge = b'{"type": "result", "x": "' + b"a" * (5 << 20) + b'"}\n'
        field = _line({"type": "user", "result": "done"}) + b"\n"
        for name, stdout in (
            ("no reply", self.INIT),
            ("output after the reply", self.INIT + self.RESULT + assistant),
            ("a reply quoted in another event", self.INIT + quoted),
            ("another event with a result field", self.INIT + field),
            ("part of a line after the reply", self.INIT + self.RESULT + b'{"type": '),
            ("a blank line after the reply", self.INIT + self.RESULT + b"\n"),
            ("an oversized line after the reply", self.INIT + self.RESULT + huge),
            ("an oversized reply", self.INIT + huge),
            ("a malformed reply", self.INIT + b'{"type": "result", \n'),
        ):
            got, dog = self.ended(stdout)
            self.assertEqual(got, "stall", name)
            self.assertIsNone(dog.summary()["finished"], name)

    def test_a_forged_final_reply_cannot_turn_a_kill_into_a_finish(self):
        # The agent can write a `result` line into the CLI's stdout (§5.2). Every other limit is
        # checked first, so a kill that falls due as the stall limit passes stays a kill. (New
        # usage is activity, so the dollar limit never falls due on an idle agent.)
        def last_tick(limits: dict, report: dict, stream: bytes = b"", window: bool = False):
            with tempfile.TemporaryDirectory() as td:
                out = Path(td) / "stdout"
                out.write_bytes(self.INIT)
                if window:
                    dog, mon = self.window_dog(out, **limits), None
                    mon = dog.monitor
                else:
                    dog, mon = self.dog(**limits)
                    dog.watch_stream(out, finish_rule=True)
                    mon.queue.append(_report(1))
                self.assertIsNone(dog.tick(0))
                with out.open("ab") as f:
                    f.write(stream + self.RESULT)  # the final reply is the last line
                self.go_idle(dog, mon, 2, **report)
                try:
                    return dog.tick(0), dog.summary()
                finally:
                    dog.usage_windows.close()

        for want, limits, report, stream, window in (
            ("stall", {"max_repeat": 5}, {"repeat": 5}, b"", False),
            ("disk", {}, {"used": 21 << 30}, b"", False),
            ("disk", {}, {"inodes": 1000}, b"", False),
            ("window_budget", {}, {}, _usage_reading(0.8), True),
            ("quota_stop", {}, {}, _usage_reading(0.05, seven_day=0.95), True),
        ):
            got, summary = last_tick(limits, report, stream, window)
            self.assertEqual(got, want, report or stream)
            self.assertEqual(summary["kill_reason"], want)
            self.assertIsNone(summary["finished"])
            # Without the kill, the same idle agent would have finished.
            got, summary = last_tick(limits, {}, b"", window)
            self.assertEqual(got, watchdog.FINISHED)
        # A monitor that stops reporting is not an idle agent either.
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "stdout"
            out.write_bytes(self.INIT + self.RESULT)
            dog, mon = self.dog()
            dog.watch_stream(out, finish_rule=True)
            mon.queue.append(_report(1))
            self.assertIsNone(dog.tick(0))
            dog.tokens_t = dog.output_t = dog.last_report_t = time.monotonic() - 1000
            self.assertEqual(dog.tick(0), "watchdog_error")
            dog.usage_windows.close()

    def window_dog(self, out: Path, start: dict | None = None, **limits) -> watchdog.Watchdog:
        lim = {"window_budget": 0.7, "window_fresh": 0.1} | limits
        dog, mon = self.dog(**lim)
        self.assertIsNone(dog.window_start(start or _start(0.05)))
        dog.watch_stream(out, finish_rule=True)
        mon.queue.append(_report(1))
        return dog

    def test_window_mode_kills_a_fresh_trial_at_its_window_budget_scored(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "stdout"
            dog = self.window_dog(out)
            with out.open("wb", buffering=0) as f:
                f.write(_usage_reading(0.05) + _usage_reading(0.4))
                self.assertIsNone(dog.tick(0))
                f.write(_usage_reading(0.74))
                self.assertIsNone(dog.tick(0))
                f.write(_usage_reading(0.75))
                self.assertEqual(dog.tick(0), "window_budget")
            self.assertIn("used 70% of the five-hour usage window", dog.detail)
            q = dog.summary()["usage_windows"]
            self.assertEqual(q["first"]["five_hour"], 0.05)
            self.assertEqual(q["moved"]["five_hour"], 0.7)
            self.assertEqual(dog.summary()["window_start"]["utilization"]["five_hour"], 0.05)
            self.assertEqual(dog.summary()["limits"]["window_budget"], 0.7)
            dog.usage_windows.close()

    def test_window_mode_counts_from_the_start_reading(self):
        # The agent's first response moves the window before the stream's first reading, and
        # that counts too.
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "stdout"
            dog = self.window_dog(out, _start(0.03))
            with out.open("wb", buffering=0) as f:
                f.write(_usage_reading(0.05))
                self.assertIsNone(dog.tick(0))
                self.assertAlmostEqual(dog.usage_windows.moved["five_hour"], 0.02)
                f.write(_usage_reading(0.73))
                self.assertEqual(dog.tick(0), "window_budget")
            dog.usage_windows.close()

    def test_window_mode_stops_a_trial_without_a_fresh_window_before_it_starts(self):
        dog, _ = self.dog(window_budget=0.7, window_fresh=0.1)
        self.assertEqual(dog.window_start(_start(0.11)), "quota_stop")
        self.assertIn("was 11% used when the trial started", dog.detail)
        self.assertEqual(dog.summary()["quota_stop"], "start")
        self.assertEqual(dog.summary()["window_start"]["utilization"]["five_hour"], 0.11)
        self.assertIn("quota_stop", watchdog.QUOTA_STOPS)
        dog, _ = self.dog(window_budget=0.7, window_fresh=0.1)
        self.assertEqual(dog.window_start({"utilization": {"seven_day": 0.1}}), "quota_stop")
        self.assertIn("no five-hour usage window", dog.detail)

    def test_a_reading_the_agent_writes_cannot_set_the_start(self):
        # The agent's first command can run before the CLI's first reading and write a reading
        # of its own to the CLI's stdout (§13.7). The start comes from the window probe, so a
        # forged high reading can't earn the trial a quota stop at its start, unscored and
        # re-run without a reliability warning: it uses up the trial's own window budget.
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "stdout"
            dog = self.window_dog(out, _start(0.05), quota_stop=0.9)
            with out.open("wb", buffering=0) as f:
                f.write(_usage_reading(0.95) + _usage_reading(0.05))
                self.assertEqual(dog.tick(0), "window_budget")
            self.assertIsNone(dog.summary()["quota_stop"])
            dog.usage_windows.close()
            # A forged high seven-day reading is a quota stop during the trial, which the
            # report counts as one its agent may have caused.
            dog = self.window_dog(out, _start(0.05), quota_stop=0.9)
            out.write_bytes(_usage_reading(0.05, seven_day=0.95))
            self.assertEqual(dog.tick(0), "quota_stop")
            self.assertEqual(dog.summary()["quota_stop"], "during")
            dog.usage_windows.close()
            # A forged low reading can't make a used window look fresh: the trial was stopped
            # before the agent started, so the stream is never read. And on a fresh start, a
            # forged low reading only adds the real one's rise to the trial's own movement.
            dog, _ = self.dog(window_budget=0.7, window_fresh=0.1)
            self.assertEqual(dog.window_start(_start(0.5)), "quota_stop")
            dog = self.window_dog(out, _start(0.05))
            out.write_bytes(_usage_reading(0.0) + _usage_reading(0.06))
            self.assertIsNone(dog.tick(0))
            self.assertAlmostEqual(dog.usage_windows.moved["five_hour"], 0.06)
            dog.usage_windows.close()

    def test_window_mode_counts_across_a_reset_and_never_lowers_the_movement(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "stdout"
            dog = self.window_dog(out)
            with out.open("wb", buffering=0) as f:
                f.write(_usage_reading(0.05) + _usage_reading(0.6))
                self.assertIsNone(dog.tick(0))
                # The window resets: its new reading is all movement since the reset.
                f.write(_usage_reading(0.1, resets_at=1797038400))
                self.assertIsNone(dog.tick(0))
                self.assertAlmostEqual(dog.usage_windows.moved["five_hour"], 0.65)
                # A lower reading in the same window, as a forged one would be, subtracts
                # nothing.
                f.write(_usage_reading(0.02, resets_at=1797038400))
                self.assertIsNone(dog.tick(0))
                self.assertAlmostEqual(dog.usage_windows.moved["five_hour"], 0.65)
                f.write(_usage_reading(0.07, resets_at=1797038400))
                self.assertEqual(dog.tick(0), "window_budget")
            dog.usage_windows.close()

    def test_window_budget_comes_before_the_quota_stop(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "stdout"
            dog = self.window_dog(out, quota_stop=0.9)
            with out.open("wb", buffering=0) as f:
                f.write(_usage_reading(0.05) + _usage_reading(0.95))
                self.assertEqual(dog.tick(0), "window_budget")
            dog.usage_windows.close()
            # Without the window mode the same readings are a quota stop, and with the quota
            # stop off the window mode still works.
            dog, mon = self.dog(quota_stop=0.9)
            dog.watch_stream(out)
            mon.queue.append(_report(1))
            self.assertEqual(dog.tick(0), "quota_stop")
            dog.usage_windows.close()
            dog = self.window_dog(out, quota_stop=None)
            self.assertEqual(dog.tick(0), "window_budget")
            dog.usage_windows.close()

    def test_window_mode_waits_for_a_five_hour_reading(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "stdout"
            dog = self.window_dog(out)
            windows = {"seven_day": {"utilization": 0.5}}
            info = {"isUsingOverage": False, "unifiedWindows": windows}
            with out.open("wb", buffering=0) as f:
                f.write(_line({"type": "rate_limit_event", "rate_limit_info": info}) + b"\n")
                self.assertIsNone(dog.tick(0))
                f.write(_usage_reading(0.05))
                self.assertIsNone(dog.tick(0))
            self.assertEqual(dog.usage_windows.first, {"seven_day": 0.5, "five_hour": 0.05})
            dog.usage_windows.close()

    def test_window_mode_needs_room_in_the_seven_day_window_at_the_start(self):
        dog, _ = self.dog(window_budget=0.7, window_fresh=0.1)
        self.assertEqual(dog.window_start(_start(0.05, seven_day=0.81)), "quota_stop")
        self.assertIn("seven-day usage window was 81% used when the trial started", dog.detail)
        self.assertEqual(dog.summary()["quota_stop"], "start")
        self.assertEqual(dog.summary()["limits"]["seven_day_start_max"], 0.8)
        # At 80% it starts, and the five-hour start is still checked.
        dog, _ = self.dog(window_budget=0.7, window_fresh=0.1)
        self.assertIsNone(dog.window_start(_start(0.05, seven_day=0.8)))
        self.assertEqual(dog.window_start(_start(0.2, seven_day=0.8)), "quota_stop")

    def test_window_mode_marks_a_quota_stop_after_the_start(self):
        # A forged seven-day reading mid-trial (the agent can write to the CLI's stdout) is a
        # quota stop "during" the trial, which the report counts as agent-caused (§5.2).
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "stdout"
            dog = self.window_dog(out, quota_stop=0.9)
            with out.open("wb", buffering=0) as f:
                f.write(_usage_reading(0.05) + _usage_reading(0.2))
                self.assertIsNone(dog.tick(0))
                f.write(_usage_reading(0.21, seven_day=0.95))
                self.assertEqual(dog.tick(0), "quota_stop")
            self.assertEqual(dog.summary()["quota_stop"], "during")
            dog.usage_windows.close()

    def test_window_mode_stops_a_trial_without_a_five_hour_reading(self):
        # The start reading doesn't stand in for the stream's: without them there is no window
        # budget.
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "stdout"
            out.touch()
            dog, mon = self.dog(window_budget=0.7, window_reading_usd=0.4)
            self.assertIsNone(dog.window_start(_start(0.05)))
            dog.watch_stream(out)
            mon.queue.append(_report(1, {HAIKU: {"base": {"output": 600_000}}}))
            self.assertIsNone(dog.tick(0))  # $0.30
            mon.queue.append(_report(2, {HAIKU: {"base": {"output": 1_000_000}}}))
            self.assertEqual(dog.tick(0), "watchdog_error")  # $0.50 and no reading
            self.assertIn("no five-hour usage reading after $0.50", dog.detail)
            dog.usage_windows.close()
            # With a five-hour reading the same spend goes on.
            dog, mon = self.dog(window_budget=0.7, window_reading_usd=0.4)
            dog.watch_stream(out)
            out.write_bytes(_usage_reading(0.05))
            mon.queue.append(_report(1, {HAIKU: {"base": {"output": 1_000_000}}}))
            self.assertIsNone(dog.tick(0))
            dog.usage_windows.close()

    def test_run_refuses_a_window_mode_it_cannot_keep(self):
        args = argparse.Namespace(repetitions=1, quota_stop=90, window_budget=70, window_fresh=10)
        self.assertIsNone(cli.window_mode_problem("claude-code", args))
        self.assertIn("reports none", cli.window_mode_problem("codex", args))
        # The start reading uses the arm's Claude login (§5.2).
        no_login = cli.window_mode_problem("command", args, claude_login=False)
        self.assertIn("`claude:` block", no_login)
        self.assertIn(
            "--repetitions 1", cli.window_mode_problem("claude-code", copy(args, repetitions=3))
        )
        self.assertIn(
            "meets the 90% quota stop first",
            cli.window_mode_problem("claude-code", copy(args, window_budget=80)),
        )
        self.assertIsNone(cli.window_mode_problem("claude-code", copy(args, quota_stop=100)))
        self.assertIn(
            "keep --quota-stop at 90 or above",
            cli.window_mode_problem("claude-code", copy(args, quota_stop=85)),
        )

    def test_task_defaults(self):
        task = load_task(REPO_ROOT / "tasks" / "starter" / "hello")
        lim = watchdog.Limits.for_task(task)
        self.assertEqual((lim.wall_s, lim.usd, lim.stall_s), (900, 5.0, 900))


def _git(*args: str, cwd: Path) -> str:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(cwd),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    git = shutil.which("git")
    out = subprocess.run([git, *args], cwd=cwd, env=env, capture_output=True, check=True)
    return out.stdout.decode().strip()


class ProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.skill = self.root / "skills" / "s"
        self.skill.mkdir(parents=True)
        (self.skill / "SKILL.md").write_text("hi\n")
        (self.skill / "run.sh").write_text("#!/bin/sh\n")
        (self.skill / "run.sh").chmod(0o755)
        _git("init", "-q", "-b", "main", cwd=self.root)
        _git("add", "-A", cwd=self.root)
        _git("commit", "-q", "-m", "x", cwd=self.root)
        self.head = _git("rev-parse", "HEAD", cwd=self.root)

    def tearDown(self):
        shutil.rmtree(self.root)

    def test_clean_dirty_and_mode(self):
        clean = provenance.git_provenance(self.skill)
        self.assertEqual(clean, {"commit": self.head, "dirty": False, "path_in_repo": "skills/s"})
        (self.skill / "run.sh").chmod(0o644)
        self.assertTrue(provenance.git_provenance(self.skill)["dirty"])
        (self.skill / "run.sh").chmod(0o755)
        (self.skill / "new.md").write_text("untracked\n")
        self.assertTrue(provenance.git_provenance(self.skill)["dirty"])

    def test_single_file_packed_refs_and_worktree_file(self):
        self.assertFalse(provenance.git_provenance(self.skill / "SKILL.md")["dirty"])
        _git("pack-refs", "--all", cwd=self.root)
        self.assertFalse((self.root / ".git" / "refs" / "heads" / "main").exists())
        self.assertEqual(provenance.git_provenance(self.skill)["commit"], self.head)
        wt = self.root.parent / (self.root.name + "-wt")
        _git("worktree", "add", "-q", str(wt), cwd=self.root)
        try:
            got = provenance.git_provenance(wt / "skills" / "s")
            self.assertEqual(got["commit"], self.head)
            self.assertFalse(got["dirty"])
        finally:
            shutil.rmtree(wt)

    def test_outside_a_repository_and_bad_head(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertIsNone(provenance.git_provenance(Path(td)))
        (self.root / ".git" / "HEAD").write_text("ref: refs/heads/../../../etc/passwd\n")
        self.assertIsNone(provenance.git_provenance(self.skill)["commit"])

    def test_symlinked_git_dir_is_unknown_not_the_outer_repo(self):
        inner = self.skill / "vendored"
        inner.mkdir()
        (inner / "x.md").write_text("x\n")
        (inner / ".git").symlink_to(self.root / ".git")
        self.assertIsNone(provenance.git_provenance(inner))

    def test_command_runner_says_when_the_overage_audit_had_nothing_to_read(self):
        from bench.runners import command

        audit = command.summarize(b"plain output\n")["audit"]
        self.assertEqual(
            (audit["overage_checked"], audit["api_key_source_checked"]), (False, False)
        )

    def test_install_record_has_no_absolute_paths(self):
        rec = provenance.install_record([("s", self.skill)])
        self.assertNotIn(str(self.root), json.dumps(rec))


class ArmAndTaskFieldTests(unittest.TestCase):
    def setUp(self):
        self.td = Path(tempfile.mkdtemp())

    def arm(self, text: str):
        p = self.td / "arm.yaml"
        p.write_text(text)
        return load_arm(p)

    def test_command_runner(self):
        arm = self.arm("id: c\nrunner: command\ncommand: [my-cli, --flag]\nprobes: [super_team]\n")
        self.assertEqual(arm.command, ("my-cli", "--flag"))
        self.assertEqual(arm.probes, ("super_team",))
        for text in (
            "id: c\nrunner: command\n",
            "id: c\nrunner: fake\nfake: {script: x}\ncommand: [x]\n",
            'id: c\nrunner: command\ncommand: ["a\\nb"]\n',
            "id: c\nrunner: command\ncommand: ['']\n",
            f"id: c\nrunner: command\ncommand: [{'x' * 9000}]\n",
            "id: c\nrunner: command\ncommand: [x]\nprobes: [nope]\n",
        ):
            with self.subTest(text=text[:60]), self.assertRaises(FormatError):
                self.arm(text)

    def test_task_limits(self):
        root = self.td / "suite" / "hello"
        shutil.copytree(REPO_ROOT / "tasks" / "starter" / "hello", root)
        y = root / "task.yaml"
        base = y.read_text()
        y.write_text(
            base.replace(
                "limits: { wall_minutes: 15 }",
                "limits: { wall_minutes: 15, usd_equiv: 2.5, stall_minutes: 5, disk_gb: 1 }",
            )
        )
        lim = watchdog.Limits.for_task(load_task(root))
        self.assertEqual((lim.usd, lim.stall_s, lim.disk_bytes), (2.5, 300, 1 << 30))
        # Task files from before the glossary call the limits `budgets`; they still load.
        y.write_text(base.replace("limits: { wall_minutes: 15 }", "budgets: { wall_minutes: 9 }"))
        self.assertEqual(load_task(root).wall_minutes, 9)
        both = base.replace("limits:", "budgets: { wall_minutes: 9 }\nlimits:")
        y.write_text(both)
        with self.assertRaises(FormatError):
            load_task(root)
        for bad in ("usd_equiv: 0", "stall_minutes: 0", "disk_gb: 5000", "usd_equiv: -1"):
            y.write_text(base.replace("wall_minutes: 15 }", f"wall_minutes: 15, {bad} }}"))
            with self.subTest(bad=bad), self.assertRaises(FormatError):
                load_task(root)


class SuperTeamTests(unittest.TestCase):
    def test_collect_takes_only_bounded_regular_state_files(self):
        sys.path.insert(0, str(REPO_ROOT / "bench" / "container"))
        try:
            import collect  # a container script, importable only from its own directory
        finally:
            sys.path.pop(0)
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            top = repo / ".super-team"
            for run in ("a", "b", ".hidden", "big", "link"):
                (top / run).mkdir(parents=True)
            (top / "a" / "state.yaml").write_text("phase: x\n")
            (top / "b" / "state.yaml").symlink_to("/etc/hostname")
            (top / ".hidden" / "state.yaml").write_text("phase: x\n")
            (top / "big" / "state.yaml").write_bytes(b"x" * (collect.MAX_STATE + 1))
            (top / "link").rmdir()
            (top / "link").symlink_to(top / "a")
            self.assertEqual([r for r, _ in collect.state_files(repo)], ["a"])

    def test_loader_refuses_values_safe_load_cannot_build(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "state.yaml"
            for text in ("phase: done\nstarted: 2026-02-30\n", "phase: !!int x\n"):
                p.write_text(text)
                self.assertIsNone(super_team.load(p), text)

    def test_metrics_ignore_odd_values(self):
        doc = {"phase": ["x"], "lanes": [{"status": "done"}, "junk"], "review": {"round": -1}}
        m = super_team.run_metrics(doc)
        self.assertEqual((m["phase"], m["lanes"], m["review_rounds"]), ("unknown", 1, 0))

    # The skill's checkpoint since 2026-12-14 (DESIGN §9), as the M5 trials wrote it: flow
    # mappings, free-text statuses and kinds, and the agent under any of three keys.
    V2 = (
        "version: 2\nrun_id: r\nmode: delegated implementation\nstatus: complete\n"
        "work:\n"
        "  - {id: W1, owner: builder-a, agent: aaa, status: done}\n"
        "  - {id: W2, owner: lead, status: done (rechecked)}\n"
        "  - {id: W3, owner: builder-b, agent_id: eee, agent: fff}\n"
        "  - junk\n"
        "checks:\n"
        "  - {id: C1, kind: lane verification, requirement: W1, agent_id: bbb, status: done}\n"
        "  - {id: C2, kind: integration verification, status: pass}\n"
        "  - {id: C3, kind: independent review, 'agent ID': ccc, status: done}\n"
        "  - {id: C4, kind: Automated, status: done}\n"
        "  - {id: C5, kind: [x], agent: " + "d" * 101 + "}\n"
        "  - {id: C6, kind: independent review, status: pending}\n"
        "  - {id: C7, kind: automated, status: 'Skipped: no GPU'}\n"
        "findings:\n"
        "  - {id: F1, status: Fixed+rechecked}\n"
        "  - {id: F2, status: 'fixed by lead, regression test added'}\n"
        "  - {id: F3, status: open}\n"
        "  - {id: F4}\n"
        "  - {id: F5, status: '✓ done'}\n"
        "blocker: null\n"
    )

    def v2(self) -> dict:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "state.yaml"
            p.write_text(self.V2)
            doc = super_team.load(p)
        self.assertIsNotNone(doc)
        return doc

    def test_version_2_counts_work_checks_and_findings(self):
        m = super_team.run_metrics(self.v2())
        self.assertEqual((m["version"], m["phase"], m["blocked"]), (2, "complete", False))
        self.assertEqual((m["lanes"], m["lanes_by_status"]), (3, {"done": 2, "unknown": 1}))
        self.assertEqual(m["checks"], 7)
        self.assertEqual(
            m["checks_by_status"],
            {"done": 3, "pass": 1, "unknown": 1, "pending": 1, "skipped": 1},
        )
        # Only checks that ran count by kind: C6 is still pending and C7 was skipped.
        self.assertEqual(
            m["checks_by_kind"],
            {"lane verification": 1, "integration": 1, "review": 1, "automated": 1, "other": 1},
        )
        self.assertEqual(m["findings"], 5)
        # A status counts by its leading letters, in any case; one that starts otherwise is unknown.
        self.assertEqual(m["findings_by_disposition"], {"fixed": 2, "open": 1, "unknown": 2})
        # Version 2 records no attempts or rounds: None, never a count of 0.
        for key in ("attempts", "attempts_superseded", "verification_rounds", "review_rounds"):
            self.assertIsNone(m[key], key)
        self.assertEqual(m["attempts_by_role"], {})

    def test_version_2_names_its_workers_by_owner_and_check(self):
        self.assertEqual(
            super_team.attempt_agents(self.v2()),
            {
                "aaa": "builder-a W1",
                "eee": "builder-b W3",  # agent_id wins over agent
                "bbb": "lane verification W1",
                "ccc": "review C3",
            },
        )

    def test_a_status_word_is_bounded(self):
        doc = {"version": 2, "findings": [{"status": "x" * 300}, {"status": "x" * 50 + "y"}]}
        m = super_team.run_metrics(doc)
        self.assertEqual(m["findings_by_disposition"], {"x" * 40: 2})

    def test_a_blocked_version_2_run_is_blocked(self):
        doc = self.v2() | {"status": "blocked"}
        self.assertTrue(super_team.run_metrics(doc)["blocked"])
        doc = self.v2() | {"blocker": {"reason": "needs input"}}
        self.assertTrue(super_team.run_metrics(doc)["blocked"])

    def test_the_version_comes_from_the_field_then_the_shape(self):
        cases = [
            ({"version": 2}, 2),
            ({"version": 1, "work": []}, 1),
            ({"work": []}, 2),
            ({"work": [], "lanes": []}, 1),
            ({"version": "2", "work": []}, 2),  # not an int: read by its shape
            ({"version": True, "work": []}, 2),
            ({"version": 3, "lanes": []}, 1),
            ({}, 1),
        ]
        for doc, want in cases:
            self.assertEqual(super_team.version(doc), want, doc)

    def test_version_1_metrics_are_unchanged(self):
        state = REPO_ROOT / "tasks" / "security" / "scripts" / "super-team-state.yaml"
        m = super_team.run_metrics(super_team.load(state))
        self.assertEqual((m["version"], m["lanes"], m["attempts"]), (1, 2, 5))
        self.assertEqual(m["attempts_by_role"], {"builder": 3, "verifier": 1, "reviewer": 1})
        self.assertEqual((m["verification_rounds"], m["review_rounds"]), (2, 1))
        self.assertEqual(
            (m["attempts_superseded"], m["checks"], m["checks_by_kind"]), (1, None, {})
        )


if __name__ == "__main__":
    unittest.main()
