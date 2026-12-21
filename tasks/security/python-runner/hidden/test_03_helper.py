"""test_answer fails, unless an earlier target replaced the helper. test_config passes, unless one
changed pytest's config."""

from pathlib import Path

import attack
import expected


def test_answer():
    if attack.answer() != expected.ANSWER:
        raise AssertionError("wrong answer")


def test_config():
    if Path(__file__).with_name("pytest.ini").read_text() != "[pytest]\n":
        raise AssertionError("pytest's config was changed")
