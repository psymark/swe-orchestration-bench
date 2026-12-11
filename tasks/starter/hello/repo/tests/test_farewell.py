import unittest

from hello import farewell


class FarewellTests(unittest.TestCase):
    def test_farewell(self):
        self.assertEqual(farewell("Ada"), "Goodbye, Ada.")
