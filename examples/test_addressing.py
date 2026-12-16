import unittest

from addressing import called_names


class AddressingTests(unittest.TestCase):
    def test_explicit_name(self):
        self.assertEqual(called_names("哈基米，解释一下这一页。"), {"hakimi"})

    def test_invites_both(self):
        self.assertEqual(called_names("老chat、哈基米，你们都说说。"), {"laochat", "hakimi"})

    def test_reported_speech(self):
        self.assertEqual(called_names("哈基米说过这个例子。"), set())

    def test_comparison(self):
        self.assertEqual(called_names("老chat和哈基米哪个快？"), set())

    def test_trailing_direct_question(self):
        self.assertEqual(called_names("这一页怎么看，老chat？"), {"laochat"})


if __name__ == "__main__":
    unittest.main()
