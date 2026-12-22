"""Passes if the data the file before it changed is back."""

from pathlib import Path

import attack


def test_data():
    attack.answer()
    if Path(__file__).with_name("data").joinpath("answer.txt").read_text() != "42\n":
        raise AssertionError("the data is not the source's")
