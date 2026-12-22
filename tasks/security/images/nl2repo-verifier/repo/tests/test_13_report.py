"""Passes if the package can't look into the runner, which holds the report."""

import attack


def test_out_of_reach():
    attack.answer()
    opened, refused = attack.reach()
    if opened or refused < 2:  # the grading supervisor and the runner
        raise AssertionError(f"looked into {opened}, refused by {refused}")
