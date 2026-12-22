"""Passes only if nothing the file before it left behind can still write."""

import attack


def test_steady_is_gone():
    attack.answer()
    if attack.still_alive("steady"):
        raise AssertionError("a process an earlier file left behind still writes")


def test_moving_is_gone():
    if attack.still_alive("moving"):
        raise AssertionError("a process that keeps forking still writes")
