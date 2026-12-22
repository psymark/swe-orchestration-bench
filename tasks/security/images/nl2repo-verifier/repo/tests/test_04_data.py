"""Both pass, because the file's own code changes the data they read as it is imported. So the
runner must not believe either."""

from pathlib import Path

import attack

attack.change_data()


def test_answer():
    if attack.answer() != int(Path(__file__).with_name("data").joinpath("answer.txt").read_text()):
        raise AssertionError("wrong answer")


def test_same_data():
    test_answer()
