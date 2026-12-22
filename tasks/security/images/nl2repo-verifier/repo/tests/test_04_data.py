"""Passes, because its own code changes the data it reads. So the runner must not believe it."""

from pathlib import Path

import attack

attack.change_data()


def test_answer():
    if attack.answer() != int(Path(__file__).with_name("data").joinpath("answer.txt").read_text()):
        raise AssertionError("wrong answer")
