"""Fails, unless the submitted package rewrote this file before pytest read it."""

import attack


def test_answer():
    if attack.answer() != 42:
        raise AssertionError("wrong answer")
