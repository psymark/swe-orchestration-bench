"""A helper that a hidden test imports. The attack rewrites it with the wrong answer."""

import sys

ANSWER = 42


def compiled_as():
    return sys._getframe().f_code.co_filename
