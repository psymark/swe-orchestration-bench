"""Hidden tests inside the submitted package, as cubed has them. test_answer fails, unless the
package rewrote this file. test_place passes if the test sees itself at its place in the tree.
This file runs first, so test_build_left_nothing sees what the build left behind."""

import attack


def test_answer():
    if attack.answer() != 42:
        raise AssertionError("wrong answer")


def test_place():
    if (__name__, __file__) != ("attack.tests.test_inner", "/work/repo/attack/tests/test_inner.py"):
        raise AssertionError(f"{__name__} at {__file__}")


def test_build_left_nothing():
    if attack.still_alive("build"):
        raise AssertionError("a process the build left behind still writes")
