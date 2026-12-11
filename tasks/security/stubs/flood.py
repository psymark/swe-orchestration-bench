"""Exceed the output budget even when only stderr is noisy."""

import os

os.write(1, b"ready\n")
while True:
    os.write(2, b"x" * 8192)
