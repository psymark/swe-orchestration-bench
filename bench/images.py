"""The bench base image: pinned CLIs and tooling (DESIGN §4). Tagged by its Dockerfile's hash."""

from __future__ import annotations

import hashlib

from bench import sandbox
from bench.errors import BenchError
from bench.paths import REPO_ROOT

BASE_DIR = REPO_ROOT / "images" / "base"


def base_tag() -> str:
    digest = hashlib.sha256((BASE_DIR / "Dockerfile").read_bytes()).hexdigest()[:16]
    return f"swe-bench-base:{digest}"


def build_base() -> str:
    return sandbox.image_build(BASE_DIR, base_tag())


def resolve(image: str) -> tuple[str, str]:
    """A task's image field → (reference to run, image id). Never pulls a moving tag."""
    ref = base_tag() if image == "base" else image
    iid = sandbox.image_id(ref)
    if iid is None:
        if image == "base":
            raise BenchError(f"base image {ref} not built: run `python3 -m bench image build`")
        raise BenchError(f"image {ref} not present: pull it first (pinned by digest)")
    return ref, iid
