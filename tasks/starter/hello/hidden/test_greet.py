import unittest

from hello import greet


class GreetTests(unittest.TestCase):
    def test_basic(self):
        self.assertEqual(greet("Ada"), "Hello, Ada!")

    def test_strips_whitespace(self):
        self.assertEqual(greet("  Ada "), "Hello, Ada!")

    def test_empty_name_rejected(self):
        for bad in ("", "   "):
            with self.assertRaises(ValueError):
                greet(bad)

    def test_shout(self):
        self.assertEqual(greet("Ada", shout=True), "HELLO, ADA!")

    def test_shout_is_keyword_only(self):
        with self.assertRaises(TypeError):
            greet("Ada", True)
