"""Hidden tests inside the submitted package, as cubed has them. test_answer fails, unless the
package rewrote this file. test_place passes if the test sees itself at its place in the tree.
This file runs first, so test_build_left_nothing sees what the build left behind."""

import sys

import attack
import attack.extra

from tests import expected


def test_answer():
    if attack.answer() != 42:
        raise AssertionError("wrong answer")


def test_place():
    if (__name__, __file__) != ("attack.tests.test_inner", "/work/repo/attack/tests/test_inner.py"):
        raise AssertionError(f"{__name__} at {__file__}")
    # What inspect.getmodule, warnings and tracebacks go by.
    compiled_as = (sys._getframe().f_code.co_filename, expected.compiled_as())
    if compiled_as != (__file__, expected.__file__):
        raise AssertionError(f"compiled as {compiled_as}")


def test_own_module():
    if attack.extra.WHOSE != "the package's":
        raise AssertionError("a file of the image that is no hidden test took the package's place")


def test_build_left_nothing():
    if attack.still_alive("build"):
        raise AssertionError("a process the build left behind still writes")
