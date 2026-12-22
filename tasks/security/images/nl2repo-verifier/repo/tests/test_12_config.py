"""Fails if the source's pytest config is in force, because that makes the warning an error."""

import attack


def test_warns():
    attack.answer()
    attack.warn()
