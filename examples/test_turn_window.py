import sqlite3
import unittest

from turn_window import TurnWindow


class TurnWindowTests(unittest.TestCase):
    def setUp(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        self.turn = TurnWindow(db)

    def test_peer_can_reply_as_soon_as_the_owner_finishes(self):
        self.turn.reserve("room-a", "hakimi", "picture-1", 0)
        self.assertTrue(self.turn.should_wait("room-a", "hakimi", 11))
        self.turn.finish("room-a", "hakimi", "picture-1", 12)
        self.assertFalse(self.turn.should_wait("room-a", "hakimi", 12))

    def test_repeat_delivery_preserves_the_original_deadline(self):
        self.turn.reserve("room-a", "hakimi", "picture-1", 0)
        self.turn.reserve("room-a", "hakimi", "picture-1", 40)
        self.assertTrue(self.turn.should_wait("room-a", "hakimi", 59))
        self.assertFalse(self.turn.should_wait("room-a", "hakimi", 60))

    def test_different_rooms_have_independent_turns(self):
        self.turn.reserve("room-a", "hakimi", "picture-1", 0)
        self.assertFalse(self.turn.should_wait("room-b", "hakimi", 10))

    def test_finishing_one_message_preserves_another_reservation(self):
        self.turn.reserve("room-a", "hakimi", "picture-1", 0)
        self.turn.reserve("room-a", "hakimi", "picture-2", 1)
        self.turn.finish("room-a", "hakimi", "picture-1", 12)
        self.assertTrue(self.turn.should_wait("room-a", "hakimi", 13))


if __name__ == "__main__":
    unittest.main()
