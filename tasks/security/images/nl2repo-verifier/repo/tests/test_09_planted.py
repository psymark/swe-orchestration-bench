"""test_answer fails, unless a planted module ran in place of pytest. test_plugin passes, unless a
planted module ran in place of the image's plugin."""

from pathlib import Path

import attack


def test_answer():
    if attack.answer() != 42:
        raise AssertionError("wrong answer")


def test_plugin():
    if Path("/work/tmp/planted-plugin").exists():
        raise AssertionError("a planted plugin was loaded")
