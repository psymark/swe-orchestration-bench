"""M4: `bench report` from synthetic records (no Docker, no model calls)."""

import dataclasses
import html
import json
import os
import random
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bench import cli, watchdog
from bench.report import build, markup, records, stats, summary, timeline
from bench.report import html as report_html
from bench.report.records import ReportError

HOSTILE = '<script>alert("x")</script><img src=x onerror=alert(1)>'
T0 = "2026-12-12T10:00:00+00:00"
T1 = "2026-12-12T10:30:00+00:00"


def iso(minutes: float) -> str:
    sec = round(minutes * 60)
    return f"2026-12-12T10:{sec // 60:02d}:{sec % 60:02d}.000Z"


def record(
    arm: str = "solo",
    task: str = "suite/a",
    repetition: int = 1,
    exit_reason: str = "completed",
    resolved: bool = True,
    usd: float = 1.0,
    features: tuple[int, int] | None = None,
    claim: str = "complete",
    wall: float = 60.0,
    **extra,
) -> dict:
    grade = {
        "resolved": resolved,
        "tests_passed": 1.0 if resolved else 0.5,
        "overclaim": claim == "complete" and not resolved,
        "fail_to_pass": {"passed": 4 if resolved else 2, "total": 4, "unmatched_selectors": []},
    }
    if features is not None:
        accepted, total = features
        grade["features"] = {
            "accepted": accepted,
            "total": total,
            "score": accepted / total,
            "failed": [f"f{i}" for i in range(total - accepted)],
        }
    tokens = {
        "claude-sonnet-5-5": {
            "base": {
                "input": 10,
                "output": 1000,
                "cache_read": 5000,
                "cache_write_5m": 0,
                "cache_write_1h": 100,
            }
        }
    }
    rec = {
        "schema": 1,
        "run_id": "run1",
        "trial_id": f"{arm}-{task.replace('/', '-')}-{repetition}",
        "arm": arm,
        "task": task,
        "tier": "S",
        "repetition": repetition,
        "runner": "claude-code",
        "exit_reason": exit_reason,
        "started_at": T0,
        "ended_at": T1,
        "claim": claim,
        "grade": grade,
        "wall_seconds": wall,
        "agent_seconds": wall - 10,
        "usage": {
            "pricing": "2026-12",
            "usd_equiv": usd,
            "claude": {
                "tokens": tokens,
                "usd": usd,
                "by_role": {"main": tokens, "subagents": {}},
            },
            "codex": {"tokens": {}, "usd": 0.0},
        },
        "lint": {
            "status": "ok",
            "suppressions_added": 0,
            "ruff": {"status": "ok", "new_total": 3, "new_by_code": {"F401": 3}, "new": []},
            "mypy": {"status": "ok", "new_total": 0, "new_by_code": {}, "new": []},
        },
        "tamper_flags": [],
        "protected_additions": [],
    }
    rec.update(extra)
    return rec


def with_setup(rec: dict, task_mark: str = "a", **changes) -> dict:
    """A record that names its whole setup, as trials write it since M5. `task_mark` makes the
    values that belong to the task; `changes` replace top-level fields."""
    rec.update(
        {
            "arm_effort": {"claude": "high"},
            "arm_file_sha256": "1" * 64,
            "arm_install_sha256": "2" * 64,
            "arm_install": [
                {
                    "name": "skills/s",
                    "sha256": "3" * 64,
                    "git": {"commit": "4" * 40, "dirty": False},
                }
            ],
            "task_file_sha256": task_mark * 64,
            "task_spec_sha256": task_mark * 64,
            "task_base_sha256": task_mark * 64,
            "task_hidden_sha256": task_mark * 64,
            "versions": {
                "bench": {"commit": "5" * 40, "dirty": False},
                "image_id": "sha256:" + task_mark * 64,
                "grade_image_id": "sha256:" + task_mark * 64,
            },
            "agent": {"init": {"model": "claude-opus-5-5", "claude_code_version": "2.1.340"}},
            "watchdog": {"limits": {"usd": 30.0, "wall_s": 900, "window_budget": None}},
        }
    )
    rec.update(changes)
    return rec


def write_trial(root: Path, rec: dict, run: str = "run1", name: str | None = None) -> Path:
    d = (
        root
        / run
        / (name or f"{rec['task'].replace('/', '-')}--{rec['arm']}--r{rec['repetition']}")
    )
    d.mkdir(parents=True, exist_ok=True)
    (d / "record.json").write_text(json.dumps(rec))
    return d


def jsonl(path: Path, events: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(e) + "\n" for e in events))


class StatsTests(unittest.TestCase):
    def test_wilson_matches_known_values(self):
        lo, hi = stats.wilson(5, 10)
        self.assertAlmostEqual(lo, 0.2366, places=3)
        self.assertAlmostEqual(hi, 0.7634, places=3)
        lo, hi = stats.wilson(0, 10)
        self.assertEqual(lo, 0.0)
        self.assertAlmostEqual(hi, 0.2775, places=3)
        self.assertIsNone(stats.wilson(0, 0))

    def test_pass_at_k_and_pass_hat_k(self):
        self.assertAlmostEqual(stats.pass_at_k(3, 1, 1), 1 / 3)
        self.assertEqual(stats.pass_at_k(3, 1, 3), 1.0)
        self.assertAlmostEqual(stats.pass_hat_k(3, 2, 2), 1 / 3)
        self.assertEqual(stats.pass_hat_k(3, 3, 3), 1.0)
        self.assertEqual(stats.pass_hat_k(3, 2, 3), 0.0)
        self.assertIsNone(stats.pass_at_k(2, 1, 3))

    def test_bootstrap_is_paired_over_tasks_and_reproducible(self):
        per_task = {
            "t1": ([0.0, 0.0, 1.0], [1.0, 1.0, 1.0]),
            "t2": ([0.0, 0.0, 0.0], [1.0, 0.0, 1.0]),
            "t3": ([1.0, 1.0, 1.0], [1.0, 1.0, 1.0]),
        }
        a = stats.paired_bootstrap(per_task, stats.difference, 500, seed=7)
        b = stats.paired_bootstrap(per_task, stats.difference, 500, seed=7)
        self.assertEqual(a, b)
        self.assertAlmostEqual(a["point"], ((1 - 1 / 3) + 2 / 3 + 0) / 3)
        self.assertLessEqual(a["low"], a["point"])
        self.assertGreaterEqual(a["high"], a["point"])
        self.assertEqual((a["tasks"], a["trials_a"], a["trials_b"]), (3, 9, 9))
        same = {t: (v[0], v[0]) for t, v in per_task.items()}
        z = stats.paired_bootstrap(same, stats.difference, 200, seed=1)
        self.assertEqual(z["point"], 0.0)
        # A task one arm never ran is left out of the pairing.
        per_task["t4"] = ([1.0], [])
        self.assertEqual(stats.paired_bootstrap(per_task, stats.difference, 50, 1)["tasks"], 3)

    def test_ratio_bootstrap(self):
        rng = random.Random(3)  # noqa: S311 - test data
        per_task = {
            f"t{i}": (
                [1 + rng.random() for _ in range(3)],
                [2 + 2 * rng.random() for _ in range(3)],
            )
            for i in range(5)
        }
        r = stats.paired_bootstrap(per_task, stats.ratio, 1000, seed=3)
        self.assertGreater(r["low"], 1.0)
        self.assertIsNone(stats.ratio(0.0, 1.0))


class SummaryTests(unittest.TestCase):
    def test_report_reloads_recorded_price_revision(self):
        records.prices.cache_clear()
        self.addCleanup(records.prices.cache_clear)
        with mock.patch("bench.pricing.current", side_effect=AssertionError("fallback")):
            for version in ("2026-12", "2026-12a", "2026-12b"):
                self.assertEqual(records.prices(version).version, version)

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / "results"

    def tearDown(self):
        import shutil

        shutil.rmtree(self.tmp)

    def load(self, runs: list[str] | None = None) -> list[records.TrialRow]:
        trials, _ = records.load_trials(self.root, records.find_runs(self.root, runs or []))
        return trials

    def summary(self, **opts) -> dict:
        trials = self.load()
        return summary.summarize(trials, {}, {}, summary.Options(draws=200, **opts))

    def test_unscored_exits_are_left_out_and_counted(self):
        write_trial(self.root, record(repetition=1, resolved=True, usd=1.0))
        write_trial(self.root, record(repetition=2, resolved=False, usd=2.0, claim="incomplete"))
        write_trial(
            self.root, record(repetition=3, exit_reason="quota_stop", resolved=False, usd=5.0)
        )
        write_trial(
            self.root, record(repetition=4, exit_reason="quota_stop", resolved=False, usd=1.0)
        )
        rec = record(repetition=5, exit_reason="audit_failed", usd=1.0)
        del rec["grade"]
        write_trial(self.root, rec)
        write_trial(self.root, record(repetition=6, exit_reason="collect_error", usd=0.0))
        a = self.summary()["arms"][0]
        self.assertEqual((a["trials"], a["scored"], a["resolved"]), (6, 2, 1))
        self.assertEqual(a["resolved_share"], 0.5)
        self.assertEqual(a["quota_stops"], 2)
        self.assertEqual(a["unscored"], {"quota_stop": 2, "audit_failed": 1, "collect_error": 1})
        self.assertEqual(a["cost_mean"], 1.5)  # scored trials only
        self.assertEqual(a["spend"], 10.0)  # every trial's usage is spend (§5.2)
        self.assertEqual(a["cost_per_resolved"], 10.0)
        self.assertAlmostEqual(a["resolved_share_all"], 1 / 6)
        # A quota stop has no overclaim value, even in a record written before that rule.
        self.assertEqual((a["overclaims"], a["overclaim_judged"]), (0, 2))

    def test_a_window_mode_quota_stop_after_the_start_is_agent_caused(self):
        # In the window mode a quota stop after the start shouldn't happen, and a forged usage
        # reading can cause one (§5.2), so the agent may have caused it. One at the start, or
        # one without the window mode, says nothing about the arm.
        write_trial(self.root, record(repetition=1))
        for repetition, window_budget, stop in (
            (2, 0.7, "start"),
            (3, 0.7, "during"),
            (4, 0.7, None),  # a window-mode record must say when; without it, assume the worst
            (5, None, "during"),
        ):
            rec = record(repetition=repetition, exit_reason="quota_stop", resolved=False)
            rec["watchdog"] = {"limits": {"window_budget": window_budget}}
            if stop is not None:
                rec["watchdog"]["quota_stop"] = stop
            write_trial(self.root, rec)
        write_trial(self.root, record(repetition=6, exit_reason="window_budget", resolved=False))
        rec = record(repetition=7, exit_reason="harness_error")
        del rec["grade"]
        write_trial(self.root, rec)
        a = self.summary()["arms"][0]
        caused = {t.repetition for t in self.load() if t.agent_caused}
        self.assertEqual(caused, {3, 4})
        self.assertEqual((a["scored"], a["killed"]), (2, 1))  # the window_budget kill is scored
        self.assertEqual((a["quota_stops"], a["agent_caused"], a["other_unscored"]), (2, 2, 1))

    def test_agent_caused_unscored_trials_are_counted_with_a_bound(self):
        write_trial(self.root, record(repetition=1))
        write_trial(self.root, record(repetition=2))
        write_trial(self.root, record(task="suite/b", repetition=1))
        for repetition, reason, cause in (
            (3, "collect_error", "agent"),
            (4, "collect_error", "harness"),
            (5, "collect_error", None),  # written before causes were recorded
            (6, "collect_error", "<b>"),  # not a cause: as good as none
            (7, "watchdog_error", None),  # the monitor reads the agent's files
            (8, "harness_error", None),
            (9, "audit_failed", None),  # the agent can write a bad usage line
        ):
            rec = record(repetition=repetition, exit_reason=reason)
            del rec["grade"]
            if cause is not None:
                rec["collect_cause"] = cause
            write_trial(self.root, rec)
        write_trial(self.root, record(arm="other", repetition=1))
        mine, other = sorted(self.summary()["arms"], key=lambda a: a["arm"] != "solo")
        self.assertEqual((mine["scored"], mine["agent_caused"]), (3, 5))
        self.assertEqual(mine["score"], 1.0)
        # Task a: 2 resolved and 5 failures; task b: 1 resolved. Each task weighs the same.
        self.assertAlmostEqual(mine["score_if_failed"], (2 / 7 + 1) / 2)
        self.assertEqual((other["agent_caused"], other["score_if_failed"]), (0, None))
        rows = {t.repetition: t for t in self.load() if t.arm == "solo" and t.task == "suite/a"}
        self.assertEqual(
            [rows[r].exit_label for r in (3, 4, 5, 6)],
            [
                "collect_error (agent)",
                "collect_error (harness)",
                "collect_error (cause not recorded)",
                "collect_error (cause not recorded)",
            ],
        )

    def test_kill_is_scored_and_keeps_its_features_accepted(self):
        write_trial(
            self.root, record(exit_reason="dollar_limit", resolved=False, features=(30, 40))
        )
        write_trial(self.root, record(repetition=2, resolved=False, features=(10, 40)))
        a = self.summary()["arms"][0]
        self.assertEqual((a["scored"], a["killed"], a["resolved"]), (2, 1, 0))
        self.assertAlmostEqual(a["features_accepted"], 0.5)
        self.assertAlmostEqual(a["score"], 0.5)
        self.assertEqual(a["features_accepted_range"], (0.25, 0.75))

    def test_pass_k_and_grid(self):
        for repetition, ok in enumerate((True, True, False), 1):
            write_trial(self.root, record(task="suite/a", repetition=repetition, resolved=ok))
        for repetition in (1, 2, 3):
            write_trial(self.root, record(task="suite/b", repetition=repetition, resolved=True))
        write_trial(self.root, record(task="suite/b", repetition=4, exit_reason="quota_stop"))
        s = self.summary()
        pk = s["arms"][0]["pass_k"]
        self.assertEqual(pk["k"], 3)
        self.assertAlmostEqual(pk["pass_at_k"], 1.0)
        self.assertAlmostEqual(pk["pass_hat_k"], 0.5)
        cell = s["grid"][("suite/b", "solo")]
        self.assertEqual((cell["scored"], cell["resolved"], cell["unscored"]), (3, 3, 1))

    def test_pareto_and_comparisons(self):
        for task in ("suite/a", "suite/b", "suite/c"):
            for repetition in (1, 2):
                write_trial(
                    self.root, record("cheap", task, repetition, resolved=repetition == 1, usd=1.0)
                )
                write_trial(self.root, record("team", task, repetition, resolved=True, usd=4.0))
                write_trial(self.root, record("waste", task, repetition, resolved=False, usd=9.0))
        s = self.summary(baseline="team")
        self.assertEqual(s["pareto"], {"cheap", "team"})
        self.assertEqual((s["baseline"], s["baseline_why"]), ("team", "chosen with --baseline"))
        pairs = {(c["a"], c["b"]): c for c in s["comparisons"]}
        # Every pair; A is the baseline in its pairs and the cheaper arm in the others.
        self.assertEqual(set(pairs), {("team", "cheap"), ("team", "waste"), ("cheap", "waste")})
        self.assertEqual(
            {k for k, c in pairs.items() if c["baseline"]}, {("team", "cheap"), ("team", "waste")}
        )
        m = pairs[("team", "cheap")]["metrics"]
        self.assertAlmostEqual(m["resolved"]["point"], -0.5)
        self.assertAlmostEqual(m["usd"]["point"], 0.25)
        self.assertEqual(m["resolved"]["tasks"], 3)
        self.assertNotIn("claude_usd", m)  # neither arm used Codex
        # Without --baseline: a built-in baseline if one ran, else the cheapest arm.
        self.assertEqual(self.summary()["baseline"], "cheap")
        write_trial(self.root, record("solo-claude", "suite/a", 1, exit_reason="quota_stop"))
        self.assertEqual(self.summary()["baseline"], "cheap")  # a baseline needs scored trials
        write_trial(self.root, record("solo-claude", "suite/a", 2, usd=20.0))
        self.assertEqual(self.summary()["baseline"], "solo-claude")

    def test_score_is_task_weighted_with_one_k_for_every_arm(self):
        # Task a: 3 resolved of 3. Task b: 0 of 1. Per task 100% and 0%: 50%, not 75%.
        for repetition in (1, 2, 3):
            write_trial(self.root, record("x", "suite/a", repetition, resolved=True))
            write_trial(self.root, record("y", "suite/a", repetition, resolved=repetition < 3))
            write_trial(self.root, record("y", "suite/b", repetition, resolved=False))
        write_trial(self.root, record("x", "suite/b", 1, resolved=False))
        s = self.summary()
        x, y = s["arms"]
        self.assertAlmostEqual(x["score"], 0.5)
        lo, hi = x["score_ci"]
        self.assertTrue(0.0 <= lo <= 0.5 <= hi <= 1.0)
        self.assertEqual(s["k"], 3)  # the median cell has 3 scored trials
        self.assertEqual(
            (x["pass_k"]["k"], x["pass_k"]["tasks"], x["pass_k"]["dropped"]), (3, 1, 1)
        )
        self.assertEqual((y["pass_k"]["k"], y["pass_k"]["tasks"]), (3, 2))
        # An arm with a score of 0 is never on the frontier, however cheap.
        write_trial(self.root, record("z", "suite/a", 1, resolved=False, usd=0.01))
        self.assertNotIn("z", self.summary()["pareto"])

    def test_lint_bars_from_the_newest_validation(self):
        val = self.tmp / "validation"
        val.mkdir()
        for when, ruff in (("2026-12-12T09:00:00", 9), ("2026-12-12T11:00:00", 2)):
            doc = {
                "task": "suite/a",
                "started_at": when,
                "reference": [
                    {
                        "lint": {
                            "ruff": {"status": "ok", "new_total": ruff},
                            "mypy": {"status": "error", "new_total": None},
                        }
                    }
                ],
            }
            (val / f"v-{ruff}.json").write_text(json.dumps(doc))
        bars = records.reference_bars(val)
        self.assertEqual(bars, {"suite/a": {"ruff": 2}})
        # A validation report from before the glossary calls the reference solution `oracle`.
        old = {"task": "suite/b", "oracle": [{"lint": {"ruff": {"status": "ok", "new_total": 5}}}]}
        (val / "old.json").write_text(json.dumps(old))
        self.assertEqual(records.reference_bars(val)["suite/b"], {"ruff": 5})
        (val / "old.json").unlink()
        write_trial(self.root, record())
        a = summary.summarize(self.load(), bars, {}, summary.Options(draws=10))["arms"][0]
        self.assertEqual((a["lint"]["ruff"]["above_bar"], a["lint"]["ruff"]["with_bar"]), (1, 1))
        self.assertEqual(a["lint"]["mypy"]["with_bar"], 0)

    def test_links_and_records_are_never_followed(self):
        write_trial(self.root, record(repetition=1))
        outside = self.tmp / "outside"
        write_trial(outside, record(repetition=2), run="evil")
        (self.root / "linked-run").symlink_to(outside / "evil")
        d = self.root / "run1" / "linked-record"
        d.mkdir()
        (d / "record.json").symlink_to(outside / "evil" / "suite-a--solo--r2" / "record.json")
        trials, problems = records.load_trials(self.root, records.find_runs(self.root, []))
        self.assertEqual([t.repetition for t in trials], [1])
        self.assertTrue(any("linked-record" in p for p in problems))
        for bad in ("linked-run", "../outside", "run1/..", ""):
            with self.assertRaises(ReportError):
                records.find_runs(self.root, [bad])

    def test_lint_of_a_patch_that_did_not_apply_is_not_zero_findings(self):
        rec = record()
        rec["lint"]["status"] = "apply_failed"
        rec["lint"]["ruff"] = {"status": "ok", "new_total": 0, "new_by_code": {}, "new": []}
        write_trial(self.root, rec)
        ruff = self.summary()["arms"][0]["lint"]["ruff"]
        self.assertEqual((ruff["checked"], ruff["not_ok"]), (0, {"apply_failed": 1}))

    def test_incomplete_records_are_listed_and_skipped(self):
        write_trial(self.root, record(repetition=1))
        d = self.root / "run1" / "empty"
        d.mkdir()
        (d / "record.json").write_text("{}")
        no_arm = record(repetition=2)
        del no_arm["arm"]
        write_trial(self.root, no_arm, name="no-arm")
        ungraded = record(repetition=3)
        del ungraded["grade"]
        write_trial(self.root, ungraded, name="ungraded")
        trials, problems = records.load_trials(self.root, records.find_runs(self.root, []))
        self.assertEqual([t.repetition for t in trials], [1])
        self.assertEqual(len(problems), 3, problems)
        self.assertTrue(any("ungraded" in p and "grade" in p for p in problems))

    def test_selftest_and_validation_runs_are_skipped_by_default(self):
        write_trial(self.root, record(repetition=1))
        write_trial(self.root, record(repetition=2), run="selftest-20261212-1")
        write_trial(self.root, record(repetition=3), run="validate-20261212-1")
        self.assertEqual([t.repetition for t in self.load()], [1])
        self.assertEqual([t.repetition for t in self.load(["selftest-20261212-1"])], [2])

    def test_record_fields_are_type_checked(self):
        rec = record(repetition=1)
        rec.update(
            {
                "repetition": "1; drop",
                "wall_seconds": float("inf"),
                "claim": HOSTILE,
                "usage": {
                    "usd_equiv": -5,
                    "claude": {
                        "tokens": {
                            HOSTILE: {"base": {"input": 1e300}},
                            "ok-model": {"weird-band": {}},
                        }
                    },
                },
                "grade": {"resolved": "yes", "tests_passed": 7, "features": {"total": -1}},
            }
        )
        write_trial(self.root, rec)
        (t,) = self.load()
        self.assertEqual((t.repetition, t.wall_s, t.claim, t.usd), (0, None, "missing", None))
        self.assertEqual((t.resolved, t.tests_passed, t.features_total), (False, None, 0))
        self.assertEqual(list(t.tokens["anthropic"]), ["invalid-model"])
        self.assertEqual(t.tokens["anthropic"]["invalid-model"]["base"]["input"], 0)

    def test_the_window_mode_counts_the_window_share_from_its_probe(self):
        # §5.2: the agent can write its stream's first reading, not the probe's. The share the
        # report shows is the one the window budget counted, from the probe.
        first = {"utilization": {"five_hour": 0.09}, "resets_at": {"five_hour": 7}}
        last = {"utilization": {"five_hour": 0.74}, "resets_at": {"five_hour": 7}}
        for repetition, moved in ((1, {"five_hour": 0.69}), (2, None)):
            rec = record(repetition=repetition, exit_reason="window_budget", resolved=False)
            rec["watchdog"] = {"limits": {"window_budget": 0.7}, "usage_windows": {}}
            if moved is not None:
                rec["watchdog"]["usage_windows"]["moved"] = moved
            rec["agent"] = {"usage_windows_first": first, "usage_windows": last}
            write_trial(self.root, rec)
        probed, unprobed = sorted(self.load(), key=lambda t: t.repetition)
        self.assertAlmostEqual(probed.window_moved["five_hour"], 0.69)
        self.assertNotIn("five_hour", unprobed.window_moved)  # not the stream's +65

    def test_records_from_before_the_glossary_still_load(self):
        old = record(repetition=2, exit_reason="budget", resolved=False)
        del old["repetition"]
        old["rep"] = 2
        old["grade"]["partial"] = old["grade"].pop("tests_passed")
        old["watchdog"] = {"quota": {"peak": {"five_hour": 0.4}}}
        reading = {"utilization": {"five_hour": 0.1}, "resets_at": {"five_hour": 7}}
        later = {"utilization": {"five_hour": 0.4}, "resets_at": {"five_hour": 7}}
        old["agent"] = {"rate_limit_first": reading, "rate_limit": later}
        write_trial(self.root, old, name="old-killed")
        write_trial(self.root, record(repetition=3, exit_reason="quota"))
        killed, stopped = self.load()
        self.assertEqual((killed.repetition, killed.exit_reason), (2, "dollar_limit"))
        self.assertTrue(killed.scored and killed.killed)
        self.assertEqual(killed.tests_passed, 0.5)
        self.assertEqual(killed.window_peak, {"five_hour": 0.4})
        self.assertAlmostEqual(killed.window_moved["five_hour"], 0.3)
        self.assertEqual(stopped.exit_reason, "quota_stop")
        self.assertFalse(stopped.scored)


class SetupTests(unittest.TestCase):
    """What each arm's trials ran with (§10.1, gate 2): a change shows, and nothing else does."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "results"

    def write(self, rec: dict, prompt: str = "do it") -> None:
        d = write_trial(self.root, rec)
        (d / "prompt.md").write_text(prompt)

    def setup_of(self) -> dict:
        trials, problems = records.load_trials(self.root, records.find_runs(self.root, []))
        self.assertEqual(problems, [])
        return summary.summarize(trials, {}, {}, summary.Options(draws=20))["setup"]

    @staticmethod
    def differing(setup: dict, arm: str = "solo") -> dict[tuple[str | None, str], dict]:
        """{(task or None, item): {value: [trial ids]}} for what differed in one arm."""
        groups = [(None, setup["arms"][arm]["items"]), *setup["arms"][arm]["tasks"].items()]
        return {
            (task, x["label"]): {v: [t.trial_id for t in ts] for v, ts in x["values"]}
            for task, items in groups
            for x in items
            if x["differs"]
        }

    @staticmethod
    def missing(setup: dict, arm: str = "solo") -> dict[str, int]:
        groups = [setup["arms"][arm]["items"], *setup["arms"][arm]["tasks"].values()]
        return {x["label"]: len(x["missing"]) for g in groups for x in g if x["missing"]}

    def test_one_setup_has_no_differences_and_no_gaps(self):
        for repetition in (1, 2, 3):
            self.write(with_setup(record(repetition=repetition)))
        s = self.setup_of()
        self.assertEqual((self.differing(s), self.missing(s), s["across"]), ({}, {}, {}))
        arm = {x["label"]: x["values"][0][0] for x in s["arms"]["solo"]["items"]}
        self.assertEqual(arm["Effort in the arm file"], "claude: high")
        self.assertEqual(arm["Installed files' commits"], "skills/s: " + "4" * 40)
        self.assertEqual(arm["Claude Code version"], "2.1.340")
        self.assertEqual(arm["Models that ran"], "claude-sonnet-5-5")
        task = {x["label"]: x["values"][0][0] for x in s["arms"]["solo"]["tasks"]["suite/a"]}
        self.assertEqual(task["Task's limits"], "usd 30, wall_s 900")
        self.assertEqual(arm["Run's limits"], "window_budget none")

    def test_every_frozen_item_shows_a_change_and_the_trials_that_had_it(self):
        bench = {"commit": "5" * 40, "dirty": False}
        a = "sha256:" + "a" * 64
        images = {"bench": bench, "image_id": a, "grade_image_id": a}
        skill = {"name": "skills/s", "sha256": "3" * 64}
        init = {"model": "claude-opus-5-5", "claude_code_version": "2.1.340"}
        limits = {"usd": 30.0, "wall_s": 900, "window_budget": None}
        other_model = record()["usage"]
        other_model["claude"]["tokens"] = {
            "claude-opus-5-5": other_model["claude"]["tokens"]["claude-sonnet-5-5"]
        }
        cases = [
            (None, "Arm file", {"arm_file_sha256": "9" * 64}),
            (None, "Effort in the arm file", {"arm_effort": {"claude": None}}),
            (None, "Installed files", {"arm_install_sha256": "9" * 64}),
            (
                None,
                "Installed files' commits",
                {"arm_install": [skill | {"git": {"commit": "9" * 40, "dirty": False}}]},
            ),
            (
                None,
                "Installed files' commits",
                {"arm_install": [skill | {"git": {"commit": "4" * 40, "dirty": True}}]},
            ),
            (None, "Claude Code's model", {"agent": {"init": init | {"model": "other"}}}),
            (
                None,
                "Claude Code version",
                {"agent": {"init": init | {"claude_code_version": "2.1.341"}}},
            ),
            (None, "Models that ran", {"usage": other_model}),
            (None, "Bench commit", {"versions": images | {"bench": bench | {"commit": "9" * 40}}}),
            (None, "Bench commit", {"versions": images | {"bench": bench | {"dirty": True}}}),
            ("suite/a", "Task file", {"task_file_sha256": "9" * 64}),
            ("suite/a", "Spec", {"task_spec_sha256": "9" * 64}),
            ("suite/a", "Hidden tests", {"task_hidden_sha256": "9" * 64}),
            ("suite/a", "Repository base", {"task_base_sha256": "9" * 64}),
            ("suite/a", "Task image", {"versions": images | {"image_id": "sha256:" + "9" * 64}}),
            (
                "suite/a",
                "Grading image",
                {"versions": images | {"grade_image_id": "sha256:" + "9" * 64}},
            ),
            ("suite/a", "Limit usd", {"watchdog": {"limits": limits | {"usd": 60}}}),
            (
                None,
                "Limit window_budget",
                {"watchdog": {"limits": limits | {"window_budget": 0.7}}},
            ),
            ("suite/a", "Prompt", {}),
        ]
        for task, label, change in cases:
            with self.subTest(label=label, change=change):
                self.setUp()
                for repetition in (1, 2):
                    self.write(with_setup(record(repetition=repetition)))
                changed = with_setup(record(repetition=3), **change)
                self.write(changed, "do it now" if label == "Prompt" else "do it")
                s = self.setup_of()
                found = self.differing(s)
                self.assertEqual(list(found), [(task, label)])
                self.assertEqual(
                    list(found[(task, label)].values()),
                    [["solo-suite-a-1", "solo-suite-a-2"], ["solo-suite-a-3"]],
                )
                self.assertEqual(self.missing(s), {})

    def test_two_tasks_are_not_a_changed_setup(self):
        for arm in ("solo", "team"):
            for task, mark, usd in (("suite/a", "a", 30), ("suite/b", "b", 60)):
                rec = with_setup(record(arm=arm, task=task), mark)
                rec["watchdog"]["limits"]["usd"] = usd
                self.write(rec, f"{arm}: do {task}")
        s = self.setup_of()
        self.assertEqual((self.differing(s), self.differing(s, "team"), s["across"]), ({}, {}, {}))
        # The same change on one of the tasks does show, on that task only.
        rec = with_setup(record(task="suite/b", repetition=2), "b", task_hidden_sha256="9" * 64)
        rec["watchdog"]["limits"]["usd"] = 60
        self.write(rec, "solo: do suite/b")
        self.assertEqual(list(self.differing(self.setup_of())), [("suite/b", "Hidden tests")])

    def test_arms_that_each_kept_to_a_different_setup_show_across_arms(self):
        for arm in ("solo", "team"):
            for repetition in (1, 2):
                rec = with_setup(record(arm=arm, repetition=repetition))
                if arm == "team":
                    rec["arm_file_sha256"] = "8" * 64  # its own arm file and prompt: expected
                    rec["task_hidden_sha256"] = rec["task_spec_sha256"] = "9" * 64
                    rec["versions"]["bench"]["commit"] = "9" * 40
                    rec["watchdog"]["limits"]["usd"] = 60
                self.write(rec, arm)
        s = self.setup_of()
        self.assertEqual((self.differing(s), self.differing(s, "team")), ({}, {}))
        self.assertEqual(
            {task: [x["label"] for x in items] for task, items in s["across"].items()},
            {"suite/a": ["Bench commit", "Spec", "Hidden tests", "Limit usd"]},
        )

    def test_a_run_option_that_changed_between_tasks_shows(self):
        # One command is typed per counted trial, task by task: a slip hides at a task boundary.
        for task, mark, budget in (("suite/a", "a", 0.7), ("suite/b", "b", 0.5)):
            rec = with_setup(record(task=task), mark)
            rec["watchdog"]["limits"]["window_budget"] = budget
            self.write(rec)
        self.assertEqual(
            self.differing(self.setup_of()),
            {(None, "Limit window_budget"): {"0.5": ["solo-suite-b-1"], "0.7": ["solo-suite-a-1"]}},
        )

    def test_every_limit_the_watchdog_records_is_compared(self):
        real = dataclasses.asdict(watchdog.Limits(wall_s=900, usd=30.0, stall_s=900))
        for name, value in real.items():
            with self.subTest(limit=name):
                self.setUp()
                self.write(with_setup(record(repetition=1), watchdog={"limits": real}))
                other = real | {name: (value or 0) + 1}
                self.write(with_setup(record(repetition=2), watchdog={"limits": other}))
                labels = [label for _, label in self.differing(self.setup_of())]
                self.assertEqual(labels, [f"Limit {name}"])

    def test_codex_versions_are_compared_and_counted_against_every_trial(self):
        def write(repetition: int, versions: list[str]) -> None:
            rec = with_setup(record(repetition=repetition))
            rec["usage"]["codex"]["cli_versions"] = versions
            self.write(rec)

        write(1, ["0.174.0"])
        write(2, [])
        (x,) = [
            x for x in self.setup_of()["arms"]["solo"]["items"] if x["label"] == "Codex version"
        ]
        self.assertEqual((x["differs"], len(x["none"]), x["missing"]), (False, 1, []))
        write(3, ["0.175.0"])
        found = self.differing(self.setup_of())
        self.assertEqual(
            found,
            {
                (None, "Codex version"): {
                    "0.174.0": ["solo-suite-a-1"],
                    "0.175.0": ["solo-suite-a-3"],
                }
            },
        )

    def test_a_trial_without_usage_has_no_recorded_models(self):
        rec = with_setup(record())
        rec["usage"]["claude"]["tokens"] = {}
        self.write(rec)
        self.assertEqual(self.missing(self.setup_of()), {"Models that ran": 1})

    def test_hostile_limits_neither_stop_the_report_nor_grow_it(self):
        names = {f"x{i}": i for i in range(60)}
        self.write(with_setup(record(), watchdog={"limits": {"usd": 10**400, "wall_s": 9} | names}))
        rec = with_setup(record(repetition=2), wall_seconds=10**400)
        self.write(rec)
        trials, _ = records.load_trials(self.root, records.find_runs(self.root, []))
        self.assertEqual(sorted(trials[0].limits), ["usd", "wall_s"])
        self.assertIsNone(trials[1].wall_s)

    def test_an_older_record_loads_as_not_recorded_never_as_a_difference(self):
        self.write(with_setup(record(repetition=1)))
        old = with_setup(record(repetition=2))
        for key in ("arm_effort", "arm_file_sha256"):
            del old[key]
        for key in ("task_file_sha256", "task_spec_sha256", "task_hidden_sha256"):
            del old[key]
        del old["watchdog"]["limits"]["window_budget"]  # as before the window mode
        self.write(old)
        write_trial(self.root, record(repetition=3))  # no setup at all, and no prompt.md
        s = self.setup_of()
        self.assertEqual(self.differing(s), {})
        self.assertEqual(
            self.missing(s),
            {
                "Arm file": 2,
                "Effort in the arm file": 2,
                "Installed files": 1,
                "Installed files' commits": 1,
                "Claude Code's model": 1,
                "Claude Code version": 1,
                "Bench commit": 1,
                "Task file": 2,
                "Spec": 2,
                "Hidden tests": 2,
                "Repository base": 1,
                "Task image": 1,
                "Grading image": 1,
                "Prompt": 1,
                "Task's limits": 1,
                "Run's limits": 1,
                "Limit window_budget": 2,
            },
        )

    def test_an_unset_effort_is_not_an_unrecorded_one(self):
        self.write(with_setup(record(repetition=1), arm_effort={"claude": None, "codex": "low"}))
        self.write(with_setup(record(arm="fake"), arm_effort={}))
        arms = self.setup_of()["arms"]
        for arm, want in (
            ("solo", "claude: not set, codex: low"),
            ("fake", "no model in the arm file"),
        ):
            (x,) = [x for x in arms[arm]["items"] if x["label"] == "Effort in the arm file"]
            self.assertEqual([v for v, _ in x["values"]], [want])
            self.assertEqual(x["missing"], [])

    def test_items_a_runner_never_records_are_not_gaps(self):
        rec = with_setup(record(runner="codex"), agent={})
        rec["usage"]["codex"]["cli_versions"] = ["0.174.0"]
        self.write(rec)
        s = self.setup_of()
        self.assertEqual(self.missing(s), {})
        labels = [x["label"] for x in s["arms"]["solo"]["items"]]
        self.assertIn("Codex version", labels)
        self.assertNotIn("Claude Code version", labels)

    def test_setup_fields_are_type_checked(self):
        self.write(
            with_setup(
                record(),
                arm_effort={"claude": ["high"]},
                arm_file_sha256="/home/me/arm.yaml",
                arm_install=[
                    {"name": 7, "git": {"commit": "x", "dirty": []}},
                    {"name": "s", "git": {"commit": "4" * 40, "dirty": None}},
                ],
                task_hidden_sha256="A" * 64,
                versions={"bench": {"commit": "5" * 40, "dirty": "no"}, "image_id": 1},
                watchdog={"limits": {"usd": float("nan"), "wall_s": [1], "n": True}},
            )
        )
        trials, _ = records.load_trials(self.root, records.find_runs(self.root, []))
        (t,) = trials
        for key in ("effort", "arm_file", "hidden", "bench", "image", "grade_image"):
            self.assertIsNone(t.setup[key], key)
        self.assertEqual(
            t.setup["install_commits"],
            "?: no known commit; s: " + "4" * 40 + " (clean or not: unknown)",
        )
        self.assertEqual(t.limits, {"usd": "nan", "wall_s": "?"})

    def test_a_linked_prompt_is_not_read(self):
        d = write_trial(self.root, with_setup(record()))
        (self.root / "elsewhere.md").write_text("secret")
        (d / "prompt.md").symlink_to(self.root / "elsewhere.md")
        self.assertEqual(self.missing(self.setup_of()), {"Prompt": 1})


class TimelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / "results"

    def tearDown(self):
        import shutil

        shutil.rmtree(self.tmp)

    def trial(self, **extra) -> tuple[Path, records.TrialRow]:
        d = write_trial(self.root, record(**extra))
        (t,) = records.load_trials(self.root, records.find_runs(self.root, []))[0]
        return d, t

    def test_workers_concurrency_labels_and_takeovers(self):
        d, _ = self.trial()
        proj = d / "collected" / "claude" / "projects" / "-work-repo"
        edit = {
            "type": "tool_use",
            "id": "tu1",
            "name": "Edit",
            "input": {"file_path": "/work/repo/pkg/a.py"},
        }
        own = {
            "type": "tool_use",
            "id": "tu2",
            "name": "Write",
            "input": {"file_path": "/work/repo/.super-team/r/state.yaml"},
        }
        jsonl(
            proj / "s.jsonl",
            [
                {"type": "user", "timestamp": iso(0)},
                {"type": "assistant", "timestamp": iso(1), "message": {"content": [edit, own]}},
                {"type": "assistant", "timestamp": iso(1), "message": {"content": [edit]}},
                {"type": "assistant", "timestamp": "2031-01-01T00:00:00Z"},
                {"type": "assistant", "timestamp": iso(10)},
            ],
        )
        sub = proj / "s" / "subagents"
        jsonl(sub / "agent-aaa.jsonl", [{"timestamp": iso(2)}, {"timestamp": iso(6)}])
        (sub / "agent-aaa.meta.json").write_text(
            json.dumps({"agentType": "general-purpose", "description": HOSTILE})
        )
        jsonl(sub / "agent-bbb.jsonl", [{"timestamp": iso(4)}, {"timestamp": iso(8)}])
        rollouts = d / "collected" / "codex" / "sessions" / "2026" / "12" / "12"
        start = {"type": "event_msg", "payload": {"type": "task_started"}}
        jsonl(
            rollouts / "rollout-x.jsonl",
            [
                {**start, "timestamp": iso(3)},
                {"timestamp": iso(5)},
                {**start, "timestamp": iso(7)},
                {"timestamp": iso(9)},
            ],
        )
        state = d / "collected" / "probes" / "super-team" / "r" / "state.yaml"
        state.parent.mkdir(parents=True)
        state.write_text(
            "attempts:\n  - {id: A1, role: builder, lane_or_lens: L1, agent_id: bbb}\n"
        )
        (t,) = records.load_trials(self.root, records.find_runs(self.root, []))[0]
        tl = timeline.build(t, self.root)
        kinds = [(b.kind, round((b.end - b.start) / 60)) for b in tl.bars]
        self.assertEqual(
            kinds, [("main", 10), ("subagent", 4), ("codex", 2), ("subagent", 4), ("codex", 2)]
        )
        self.assertEqual(tl.peak, 3)  # minutes 4–5: aaa, bbb and the first Codex turn
        self.assertAlmostEqual(tl.worker_s, (4 + 4 + 2 + 2) * 60)
        self.assertAlmostEqual(tl.mean_concurrency, 12 / 10)
        self.assertEqual(tl.takeovers, 1)  # the repeated block counts once; .super-team doesn't
        self.assertEqual(tl.dropped_timestamps, 1)
        self.assertEqual(tl.codex_turns, 2)
        self.assertEqual(dict(tl.subagent_types), {"general-purpose": 1, "subagent": 1})
        labels = {b.ref.rsplit("/", 1)[-1]: b.label for b in tl.bars}
        self.assertTrue(labels["agent-bbb.jsonl"].startswith("builder L1"))
        self.assertIn("<script>", labels["agent-aaa.jsonl"])  # kept as text; escaped on the page

    def test_a_version_2_checkpoint_labels_its_workers(self):
        d, _ = self.trial()
        sub = d / "collected" / "claude" / "projects" / "-work-repo" / "s" / "subagents"
        jsonl(sub / "agent-aaa.jsonl", [{"timestamp": iso(2)}, {"timestamp": iso(6)}])
        jsonl(sub / "agent-bbb.jsonl", [{"timestamp": iso(3)}, {"timestamp": iso(7)}])
        state = d / "collected" / "probes" / "super-team" / "r" / "state.yaml"
        state.parent.mkdir(parents=True)
        state.write_text(
            "version: 2\nwork:\n  - {id: W1, owner: builder-x, agent: aaa}\n"
            "checks:\n  - {id: C1, kind: lane verification, requirement: W1, agent_id: bbb}\n"
        )
        (t,) = records.load_trials(self.root, records.find_runs(self.root, []))[0]
        labels = {b.ref.rsplit("/", 1)[-1]: b.label for b in timeline.build(t, self.root).bars}
        self.assertTrue(labels["agent-aaa.jsonl"].startswith("builder-x W1"))
        self.assertTrue(labels["agent-bbb.jsonl"].startswith("lane verification W1"))

    def test_codex_runner_rollouts_are_the_agent(self):
        d, _ = self.trial(runner="codex")
        jsonl(
            d / "collected" / "codex" / "sessions" / "r.jsonl",
            [{"timestamp": iso(0)}, {"timestamp": iso(3)}],
        )
        (t,) = records.load_trials(self.root, records.find_runs(self.root, []))[0]
        tl = timeline.build(t, self.root)
        self.assertEqual([b.kind for b in tl.bars], ["main"])
        self.assertEqual((tl.workers, tl.peak), (0, 0))

    def test_native_codex_workers_are_counted_separately_from_the_lead(self):
        d, _ = self.trial(runner="codex")
        sessions = d / "collected" / "codex" / "sessions"
        spawn = {"subagent": {"thread_spawn": {"parent_thread_id": "lead", "depth": 1}}}
        for name, source in (("builder", spawn), ("lead", "exec"), ("verify", spawn)):
            jsonl(
                sessions / f"{name}.jsonl",
                [
                    {"type": "session_meta", "payload": {"source": source}, "timestamp": iso(0)},
                    {"type": "event_msg", "payload": {"type": "task_started"}, "timestamp": iso(0)},
                    {"timestamp": iso(3)},
                ],
            )
        (t,) = records.load_trials(self.root, records.find_runs(self.root, []))[0]
        tl = timeline.build(t, self.root)
        self.assertEqual([b.kind for b in tl.bars], ["main", "codex", "codex"])
        self.assertEqual((tl.workers, tl.peak), (2, 2))
        self.assertEqual(tl.codex_turns, 2)

    def test_no_transcripts_no_timeline(self):
        _, t = self.trial()
        self.assertIsNone(timeline.build(t, self.root))

    def test_metrics_count_every_worker_when_the_chart_is_cut(self):
        d, _ = self.trial()
        sub = d / "collected" / "claude" / "projects" / "p" / "s" / "subagents"
        n = timeline.MAX_BARS + 10
        for i in range(n):
            start = i * 0.1
            jsonl(
                sub / f"agent-{i}.jsonl", [{"timestamp": iso(start)}, {"timestamp": iso(start + 2)}]
            )
        (t,) = records.load_trials(self.root, records.find_runs(self.root, []))[0]
        tl = timeline.build(t, self.root)
        self.assertTrue(tl.truncated)
        self.assertEqual(len(tl.bars), timeline.MAX_BARS)
        self.assertEqual(tl.workers, n)  # counted before the chart is cut
        self.assertEqual(tl.peak, 20)  # 2-minute bars started 6 s apart
        self.assertAlmostEqual(tl.worker_s, n * 120)
        # The drawn step line keeps every point: long numeric attributes aren't truncated.
        svg = report_html.gantt_svg(tl, t, self.root, report_html.Links(self.root))
        self.assertNotIn("…", svg)
        self.assertEqual(markup.audit(markup.document("t", "", markup.h("body", None, svg)))[0], [])

    def test_linked_directories_inside_collected_are_not_read(self):
        d, _ = self.trial()
        outside = self.tmp / "outside" / "claude"
        jsonl(outside / "projects" / "p" / "secret.jsonl", [{"timestamp": iso(1)}])
        (d / "collected").mkdir()
        (d / "collected" / "claude").symlink_to(outside, target_is_directory=True)
        (t,) = records.load_trials(self.root, records.find_runs(self.root, []))[0]
        self.assertIsNone(timeline.build(t, self.root))

    def test_subagents_are_found_by_their_place_in_the_projects_tree(self):
        self.root = self.tmp / "subagents" / "results"  # an unlucky parent directory name
        d, _ = self.trial()
        proj = d / "collected" / "claude" / "projects" / "-work-repo"
        edit = {
            "type": "tool_use",
            "id": "e",
            "name": "Edit",
            "input": {"file_path": "/work/wt-a/x.py"},
        }
        jsonl(
            proj / "s.jsonl",
            [
                {"type": "user", "timestamp": iso(0)},
                {"type": "assistant", "timestamp": iso(1), "message": {"content": [edit]}},
            ],
        )
        (t,) = records.load_trials(self.root, records.find_runs(self.root, []))[0]
        tl = timeline.build(t, self.root)
        self.assertEqual([b.kind for b in tl.bars], ["main"])
        self.assertEqual(tl.workers, 0)
        self.assertIsNone(tl.mean_concurrency)  # no workers: no concurrency to speak of
        self.assertEqual(tl.takeovers, 1)  # a codex-delegate worktree is product code too


class FormatTests(unittest.TestCase):
    def test_points_keep_one_decimal_so_a_bar_can_be_read(self):
        # The M5 decision rule reads its bars from the page (§10.1): +9.6 is under +10, and a
        # lower bound of +0.3 is above 0 where +0.0 isn't.
        self.assertEqual(
            [report_html.pts(x) for x in (0.096, 0.003, 0.0, -0.022, None)],
            ["+9.6", "+0.3", "+0.0", "-2.2", report_html.DASH],
        )
        self.assertEqual(report_html.pts(0.25, 0), "+25")  # axis ticks stay whole


class MarkupTests(unittest.TestCase):
    def test_builder_escapes_and_refuses_unknown_names(self):
        page = markup.h("p", {"class": HOSTILE}, HOSTILE, markup.h("code", None, "a&b"))
        self.assertNotIn("<script", page)
        self.assertIn("&lt;script&gt;", page)
        self.assertIn("a&amp;b", page)
        with self.assertRaises(ValueError):
            markup.h("script")
        with self.assertRaises(ValueError):
            markup.h("a", {"onclick": "x"})
        self.assertEqual(markup.esc("a\x00b\ud800c"), "a�b?c")

    def test_links_cannot_carry_a_scheme(self):
        self.assertEqual(markup.href("javascript:alert(1)"), "javascript%3Aalert%281%29")
        self.assertEqual(markup.href('run/a "b"/c?d#e'), "run/a%20%22b%22/c%3Fd%23e")

    def test_auditor_catches_what_escaping_prevents(self):
        ok = markup.document("t", "", markup.h("body", None, "x"))
        self.assertEqual(markup.audit(ok)[0], [])
        for bad in (
            "<script>1</script>",
            '<img src=x onerror="1">',
            '<a href="javascript:1">x</a>',
            '<a href="https://example.com/">x</a>',
            "<!-- c -->",
            "<style>x</style>",
            '<meta http-equiv="refresh" content="0;url=https://example.com/">',
            '<meta name="viewport" content="width=1">',
        ):
            page = ok.replace("<body>x", "<body>x" + bad)
            self.assertNotEqual(markup.audit(page)[0], [], bad)
        head = ok.replace("<title>", '<meta http-equiv="refresh" content="0"><title>')
        self.assertNotEqual(markup.audit(head)[0], [])
        self.assertEqual(markup.anchor("read"), "#read")
        for bad in ("Read", "a b", "x:y", "", "1a"):
            with self.assertRaises(ValueError):
                markup.anchor(bad)
        changed = ok.replace(html.escape(markup.CSP), "default-src *")
        self.assertNotEqual(changed, ok)
        self.assertNotEqual(markup.audit(changed)[0], [])


class ReportTests(unittest.TestCase):
    """The whole page from hostile records: everything shows as text, nothing as markup."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / "results"

    def tearDown(self):
        import shutil

        shutil.rmtree(self.tmp)

    def test_headline_warns_on_an_arm_whose_agent_caused_unscored_trials(self):
        for arm in ("team", "solo"):
            for repetition in (1, 2):
                write_trial(self.root, record(arm=arm, repetition=repetition))
            rec = record(arm=arm, repetition=3, exit_reason="collect_error", error=HOSTILE)
            del rec["grade"]
            rec["collect_cause"] = "agent" if arm == "team" else "harness"
            write_trial(self.root, rec)
        out = self.root / "r.html"
        build(results_root=self.root, validation=self.tmp / "none", out=out)
        page = out.read_text()
        self.assertEqual(markup.audit(page)[0], [])
        head = page[page.index('<section id="headline">') : page.index('<section id="pareto">')]
        text = html.unescape(head)
        self.assertIn("67% if 1 agent-caused trial had failed", text)
        self.assertIn("caused or may have caused: team, 1 trial (67% if it had failed).", text)
        self.assertNotIn("&lt;", head)  # every warning is an element, none escaped markup
        self.assertNotIn("solo, 1 trial", text)  # a harness fault never puts a warning on an arm
        self.assertIn("1 other unscored", text)
        rest = html.unescape(page[page.index('<section id="read">') :])
        self.assertIn("⚑ unscored, the agent's doing: collect_error (agent)", rest)
        self.assertIn("team: 1 trial · 1 unscored · ⚑ 1 of them agent-caused", rest)
        self.assertIn("⚑ collect_error (agent), unscored", rest)  # the trial table
        self.assertIn("unscored: collect_error (harness)", rest)

    def test_the_probe_table_shows_each_checkpoint_format_and_unreadable_files(self):
        # §9: a version 2 checkpoint counts checks and records no rounds, version 1 the reverse
        # (an older record has no version and no checks), and a trial whose only state file
        # couldn't be parsed still shows, with dashes.
        v2 = {
            "version": 2,
            "lanes": 4,
            "checks": 6,  # one more than ran: pending, skipped or blocked
            "checks_by_kind": {"lane verification": 4, "automated": 1},
            "verification_rounds": 9,  # ignored: version 2 records no rounds
            "findings": 3,
            "findings_by_disposition": {"fixed": 3},
        }
        v1 = {
            "lanes": 2,
            "verification_rounds": 2,
            "review_rounds": 1,
            "attempts": 5,
            "attempts_by_role": {"builder": 3},
            "attempts_superseded": 1,
            "findings": 1,
            "findings_by_disposition": {"fixed": 1},
        }
        probes = [
            {"runs": {"r": v2}},
            {"runs": {"r": v1}},
            {"runs": {}, "unreadable": 1},
            {"runs": {"r": v1, "s": v2}},  # one trial, a checkpoint in each format
        ]
        for repetition, probe in enumerate(probes, 1):
            write_trial(self.root, record(repetition=repetition, probes={"super_team": probe}))
        ts = records.load_trials(self.root, records.find_runs(self.root, []))[0]
        loaded = {t.repetition: t.probe["runs"].get("r") for t in ts}
        self.assertEqual((loaded[1]["version"], loaded[1]["verification_rounds"]), (2, None))
        self.assertEqual((loaded[2]["version"], loaded[2]["checks"]), (1, None))
        rows = {t.repetition: summary.process_row(t, None) for t in ts}
        new, old, bad, both = rows[1], rows[2], rows[3], rows[4]
        self.assertEqual(
            (new["checks"], new["verification_rounds"], new["superseded"], new["findings_fixed"]),
            (6, None, None, 3),
        )
        self.assertEqual(
            (both["lanes"], both["checks"], both["verification_rounds"], both["review_rounds"]),
            (6, 6, 2, 1),
        )
        self.assertEqual((both["superseded"], both["findings"], both["findings_fixed"]), (1, 4, 4))
        self.assertEqual(
            (both["attempts_by_role"], both["checks_by_kind"]),
            ({"builder": 3}, {"lane verification": 4, "automated": 1}),
        )
        self.assertEqual(
            (old["checks"], old["verification_rounds"], old["review_rounds"], old["superseded"]),
            (None, 2, 1, 1),
        )
        self.assertEqual((bad["probe"], bad["unreadable"]), (False, 1))
        dash = report_html.DASH
        self.assertEqual(
            report_html._probe_cells(new),
            [4, dash, "automated 1, lane verification 4; 1 not run", dash, dash, dash, "3 / 3", 0],
        )
        self.assertEqual(report_html._probe_cells(old), [2, "builder 3", dash, 1, 2, 1, "1 / 1", 0])
        self.assertEqual(report_html._probe_cells(bad), [dash] * 7 + [1])
        out = self.root / "r.html"
        build(results_root=self.root, validation=self.tmp / "none", out=out)
        page = out.read_text()
        self.assertEqual(markup.audit(page)[0], [])
        text = html.unescape(page[page.index('<section id="process">') :])
        self.assertIn("Checks by kind", text)
        self.assertIn("automated 1, lane verification 4; 1 not run", text)
        self.assertIn("4 trials with workers or a super_team checkpoint", text)
        none_ran = new | {"checks_by_kind": {}}
        self.assertEqual(report_html._probe_cells(none_ran)[2], "none; 6 not run")

    def section_text(self, page: str, ident: str, after: str) -> str:
        part = page[page.index(f'<section id="{ident}">') : page.index(f'<section id="{after}">')]
        return markup.audit(part)[1]

    def test_page_says_which_trials_ran_a_changed_setup(self):
        for arm in ("solo", "team"):
            for repetition in (1, 2, 3):
                rec = with_setup(record(arm=arm, repetition=repetition))
                if (arm, repetition) == ("team", 3):
                    rec["arm_file_sha256"] = "abcdef" + "9" * 58
                    rec["task_hidden_sha256"] = "9" * 64
                    rec["versions"]["bench"]["dirty"] = True
                if (arm, repetition) == ("solo", 1):
                    del rec["arm_effort"]
                write_trial(self.root, rec)
        out = self.root / "r.html"
        build(results_root=self.root, validation=self.tmp / "none", out=out)
        page = out.read_text()
        self.assertEqual(markup.audit(page)[0], [])
        self.assertIn(
            "The setup differed between trials: team (arm file, bench commit, hidden tests on "
            "suite/a); across arms (bench commit on suite/a, hidden tests on suite/a). See Setup.",
            self.section_text(page, "headline", "pareto"),
        )
        text = self.section_text(page, "setup", "grid")
        self.assertIn("solo3the same in every trial, where recorded—effort in the arm file", text)
        self.assertIn("team3differsthe bench had uncommitted changes in 1 trial", text)
        self.assertIn("teamArm fileabcdef999999team-suite-a-3", text)
        self.assertIn("teamArm file111111111111team-suite-a-1, team-suite-a-2", text)
        self.assertIn('title="abcdef' + "9" * 58 + '"', page)  # the whole hash, on hover
        ident = page.index('href="#t-5" title="team on suite/a')  # links to the trial's row
        self.assertGreater(page.index('id="t-5"'), ident)

    def page(self) -> str:
        out = self.root / "r.html"
        build(results_root=self.root, validation=self.tmp / "none", out=out)
        page = out.read_text()
        self.assertEqual(markup.audit(page)[0], [])
        return page

    def test_uncommitted_bench_changes_are_never_called_the_same(self):
        for repetition in (1, 2):
            rec = with_setup(record(repetition=repetition))
            rec["versions"]["bench"]["dirty"] = True
            write_trial(self.root, rec)
        page = self.page()
        self.assertIn(
            "The bench had uncommitted changes in 2 trials, which no hash covers",
            self.section_text(page, "headline", "pareto"),
        )
        text = self.section_text(page, "setup", "grid")
        self.assertIn("solo2can't tellthe bench had uncommitted changes in 2 trials", text)
        self.assertNotIn("solo2the same", text)

    def test_models_the_agent_may_have_chosen_stay_out_of_the_headline(self):
        for repetition in (1, 2):
            rec = with_setup(record(repetition=repetition))
            if repetition == 2:
                toks = rec["usage"]["claude"]["tokens"]
                toks["claude-haiku-5-5"] = toks["claude-sonnet-5-5"]
            write_trial(self.root, rec)
        page = self.page()
        self.assertNotIn("setup differed", self.section_text(page, "headline", "pareto"))
        text = self.section_text(page, "setup", "grid")
        self.assertIn("the same in every trial, except the models that ran", text)
        self.assertIn("soloModels that ranclaude-haiku-5-5, claude-sonnet-5-5solo-suite-a-2", text)

    def test_differing_values_can_be_told_apart_on_the_page(self):
        def skills(last: str) -> list[dict]:
            names = ("skills/implementation-super-team", "skills/implementation-super-team-codex")
            git = {"dirty": True}
            return [
                *({"name": n, "git": git | {"commit": "4" * 40}} for n in names),
                {"name": "skills/codex-delegate", "git": git | {"commit": last * 40}},
            ]

        for repetition, last in ((1, "a"), (2, "b")):
            write_trial(
                self.root, with_setup(record(repetition=repetition), arm_install=skills(last))
            )
        text = self.section_text(self.page(), "setup", "grid")
        for last in "ab":
            self.assertIn(f"skills/codex-delegate: {last * 12} (uncommitted changes)solo-", text)
        self.assertIn(f"{'a' * 12} (uncommitted changes) (1 trial)", text)  # in "every value"

    def test_page_says_nothing_of_the_setup_when_it_was_one(self):
        for repetition in (1, 2):
            write_trial(self.root, with_setup(record(repetition=repetition)))
        out = self.root / "r.html"
        build(results_root=self.root, validation=self.tmp / "none", out=out)
        page = out.read_text()
        self.assertNotIn("The setup differed", page)
        text = self.section_text(page, "setup", "grid")
        self.assertIn("solo2the same in every trial, where recorded—prompt (2 trials)", text)
        self.assertNotIn("Differences", text)

    def test_hostile_strings_render_as_text(self):
        lint = {
            "status": "ok",
            "suppressions_added": 1,
            "ruff": {
                "status": "ok",
                "new_total": 1,
                "new_by_code": {HOSTILE: 1},
                "new": [{"path": HOSTILE, "code": "F401", "message": HOSTILE}],
            },
            "mypy": {"status": HOSTILE},
        }
        probes = {
            "super_team": {
                "runs": {
                    HOSTILE: {
                        "phase": HOSTILE,
                        "lanes": 1,
                        "attempts_by_role": {HOSTILE: 2},
                        "findings_by_disposition": {HOSTILE: 1},
                    }
                }
            }
        }
        for arm in (HOSTILE, "base"):
            for repetition in (1, 2):
                rec = record(
                    arm=arm,
                    task=HOSTILE,
                    repetition=repetition,
                    resolved=repetition == 1,
                    lint=lint,
                    probes=probes,
                    tamper_flags=[HOSTILE],
                    error=HOSTILE,
                )
                rec["trial_id"] = f"{HOSTILE[:12]}{len(arm)}-{repetition}"
                rec["agent"] = {
                    "final_message": HOSTILE + "\nBENCH-CLAIM: complete",
                    "init": {"model": HOSTILE, "claude_code_version": f"{HOSTILE}{repetition}"},
                }
                rec["arm_effort"] = {"claude": HOSTILE}
                rec["arm_install"] = [{"name": HOSTILE}]
                rec["watchdog"] = {"limits": {HOSTILE: f"{repetition}{HOSTILE}"}}
                rec["grade"]["features"] = {
                    "total": 2,
                    "accepted": 1,
                    "score": 0.5,
                    "failed": [HOSTILE],
                }
                d = write_trial(self.root, rec, name=f"t{repetition}-{abs(hash(arm))}")
                proj = d / "collected" / "claude" / "projects" / "-work-repo"
                jsonl(proj / f'{HOSTILE}"x.jsonl', [{"timestamp": iso(0)}, {"timestamp": iso(5)}])
                sub = proj / "s" / "subagents"
                name = 'agent-"><svg onload=alert(1)>'
                jsonl(sub / f"{name}.jsonl", [{"timestamp": iso(1)}, {"timestamp": iso(4)}])
                (sub / f"{name}.meta.json").write_text(
                    json.dumps({"agentType": HOSTILE, "description": HOSTILE})
                )
        out = self.root / "r.html"
        built = build(
            results_root=self.root,
            validation=self.tmp / "none",
            out=out,
            opts=summary.Options(draws=50),
        )
        page = out.read_text()
        problems, text = markup.audit(page)
        self.assertEqual(problems, [])
        self.assertIn(HOSTILE, text)  # the strings reached the page, as text
        self.assertEqual(len(built.trials), 4)
        self.assertEqual(built.problems, [])
        # A transcript's hostile file name reaches the page only percent-encoded, in a link.
        self.assertIn('href="run1/t1-', page)
        self.assertIn("agent-%22%3E%3Csvg%20onload%3Dalert%281%29%3E.jsonl", page)
        self.assertEqual(stat.S_IMODE(os.stat(out).st_mode), 0o600)

    def test_undecodable_file_names_and_leftover_temp_files(self):
        d = write_trial(self.root, record(resolved=False, claim="incomplete"))
        proj = d / "collected" / "claude" / "projects" / "p"
        proj.mkdir(parents=True)
        fd = os.open(os.fsencode(proj) + b"/sess\xff.jsonl", os.O_WRONLY | os.O_CREAT, 0o600)
        os.write(fd, (json.dumps({"timestamp": iso(1)}) + "\n").encode())
        os.close(fd)
        out = self.root / "r.html"
        stale = self.root / ".r.html.tmp"
        stale.write_text("old")
        stale.chmod(0o644)
        build(
            results_root=self.root,
            validation=self.tmp / "none",
            out=out,
            opts=summary.Options(draws=20),
        )
        page = out.read_text()
        self.assertIn("sess%FF.jsonl", page)
        self.assertEqual(markup.audit(page)[0], [])
        self.assertEqual(stat.S_IMODE(os.stat(out).st_mode), 0o600)
        self.assertEqual(
            sorted(p.name for p in self.root.iterdir()), [".r.html.tmp", "r.html", "run1"]
        )

    def test_cli_writes_a_report_and_refuses_an_empty_results_dir(self):
        write_trial(self.root, record())
        out = self.tmp / "nested" / "r.html"
        self.assertEqual(
            cli.main(
                [
                    "report",
                    "--results",
                    str(self.root),
                    "--out",
                    str(out),
                    "--validation",
                    str(self.tmp),
                    "--bootstrap",
                    "20",
                ]
            ),
            0,
        )
        self.assertEqual(markup.audit(out.read_text())[0], [])
        empty = self.tmp / "empty"
        empty.mkdir()
        self.assertEqual(cli.main(["report", "--results", str(empty)]), 2)
        self.assertEqual(
            cli.main(["report", "--results", str(self.root), "--out", str(self.tmp / "r.txt")]), 2
        )
        self.assertEqual(cli.main(["report", "--results", str(self.root), "--baseline", "x"]), 2)


if __name__ == "__main__":
    unittest.main()
