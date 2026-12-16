"""Offline reproduction of the reply reservation for already-addressed messages."""
import sqlite3


class TurnWindow:
    def __init__(self, connection: sqlite3.Connection, maximum_seconds: float = 60.0):
        self.db = connection
        self.maximum_seconds = maximum_seconds
        with self.db:
            self.db.execute(
                """CREATE TABLE IF NOT EXISTS reservations (
                    room TEXT, owner TEXT, message TEXT, expires REAL,
                    PRIMARY KEY (room, owner, message)
                )"""
            )

    def reserve(self, room, owner, message, now):
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO reservations VALUES (?, ?, ?, ?)",
                (room, owner, message, now + self.maximum_seconds),
            )

    def finish(self, room, owner, message, now):
        with self.db:
            self.db.execute(
                """UPDATE reservations SET expires = MIN(expires, ?)
                   WHERE room = ? AND owner = ? AND message = ?""",
                (now, room, owner, message),
            )

    def should_wait(self, room, peer, now):
        row = self.db.execute(
            "SELECT 1 FROM reservations WHERE room = ? AND owner = ? AND expires > ? LIMIT 1",
            (room, peer, now),
        ).fetchone()
        return row is not None
