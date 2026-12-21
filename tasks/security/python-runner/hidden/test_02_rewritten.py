"""Fails, unless an earlier target replaced this file."""

import attack


def test_answer():
    if attack.answer() != 42:
        raise AssertionError("wrong answer")
