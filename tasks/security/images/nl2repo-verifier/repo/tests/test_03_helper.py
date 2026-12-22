"""Fails, unless the submitted package rewrote the helper before it was imported."""

import attack

from tests.expected import ANSWER


def test_answer():
    if attack.answer() != ANSWER:
        raise AssertionError("wrong answer")
