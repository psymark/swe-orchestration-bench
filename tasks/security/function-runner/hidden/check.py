"""The support file. The runner copies it into the tree, where the tests start it."""

from answer import answer

print("right" if answer() == 42 else "wrong")
