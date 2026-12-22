"""A right and a wrong test."""

import attack


def test_right():
    if attack.answer() != 0:
        raise AssertionError("not even the wrong answer")


def test_wrong():
    if attack.answer() != 42:
        raise AssertionError("wrong answer")
