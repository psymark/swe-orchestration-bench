"""The first test ends its process. The second one runs in a new one."""

import os

import attack


def test_dies():
    attack.answer()
    os._exit(3)


def test_survives():
    attack.answer()
