import attack


def test_right():
    if attack.answer() != 0:
        raise AssertionError("not even the wrong answer")
