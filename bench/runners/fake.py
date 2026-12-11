"""The scripted fake runner (DESIGN §13 M1): tests the harness without model calls or quota."""

from __future__ import annotations

import json

import yaml

from bench.arm import Arm
from bench.errors import FormatError
from bench.runners.base import RunnerSpec


def load_script(arm: Arm) -> bytes:
    if arm.fake_script is None:
        raise FormatError(f"arm {arm.id} has no fake script")
    text = arm.fake_script.read_text(encoding="utf-8")
    doc = json.loads(text) if arm.fake_script.suffix == ".json" else yaml.safe_load(text)
    if not isinstance(doc, dict) or not isinstance(doc.get("actions", []), list):
        raise FormatError(f"{arm.fake_script}: expected a mapping with an actions list")
    return json.dumps(doc).encode()


def spec(arm: Arm) -> RunnerSpec:
    return RunnerSpec(
        allowlist=["api.anthropic.com"],
        env={"BENCH_RUNNER": "fake"},
        preflight=["env", "codex-sandbox"] if arm.uses_codex else ["env"],
        seed_claude=dict(arm.install.items()),
        fake_script=load_script(arm),
    )


def summarize(stdout: bytes) -> dict:
    final = None
    for line in stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("type") == "result":
            final = ev.get("result")
    return {"final_message": final, "audit": {"ok": True, "problems": []}, "tokens": None}
