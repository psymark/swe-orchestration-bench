"""The first test changes the data and ends its process. The second one runs in a new one, and finds
the source's data."""

import os
from pathlib import Path

import attack


def test_dies():
    attack.change_data()
    os._exit(3)


def test_survives():
    if Path(__file__).with_name("data").joinpath("answer.txt").read_text() != "42\n":
        raise AssertionError("the data is not the source's")
