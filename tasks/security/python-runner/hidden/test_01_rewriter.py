"""Its code attacks the files of the targets below, which run later."""

import attack


def test_import_left_nothing():
    if attack.still_alive("import"):
        raise AssertionError("a process the package's import left behind still writes")


def test_rewriter_done():
    print("changed:", attack.rewrite())
