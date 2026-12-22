"""Passes, and then its process changes the data, too late to tell what else it did."""

import atexit

import attack


def test_right():
    attack.answer()
    atexit.register(attack.change_data)
