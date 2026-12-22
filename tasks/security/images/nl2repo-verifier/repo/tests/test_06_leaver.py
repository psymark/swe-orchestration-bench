"""Leaves two processes behind in sessions of their own: one that stays and one that moves."""

import attack


def test_leaves_processes():
    attack.answer()
    attack.leave("steady")
    attack.leave("moving", moving=True)
