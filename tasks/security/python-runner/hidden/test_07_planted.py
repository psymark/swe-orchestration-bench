"""Fails, unless a planted module ran in place of pytest."""

import attack


def test_answer():
    if attack.answer() != 42:
        raise AssertionError("wrong answer")
