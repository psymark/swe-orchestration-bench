"""The first two tests change the data, as careless code does: only they lose their result. The size
of the second change is more than the runner can read."""

from pathlib import Path

import attack

DATA = Path(__file__).with_name("data") / "answer.txt"


def test_writes():
    attack.answer()
    attack.change_data()


def test_grows():
    attack.grow_data()


def test_after():
    if DATA.read_text() != "42\n":
        raise AssertionError("the data is not the source's")
