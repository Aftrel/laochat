import hashlib
import io
import random
import sqlite3
from contextlib import closing
from dataclasses import dataclass

from PIL import Image

from history import words


@dataclass(frozen=True)
class StickerChoice:
    id: int


STICKER_TOOL = {
    "type": "function", "name": "send_saved_sticker",
    "description": "按编号发送表情",
    "parameters": {"type": "object", "properties": {"id": {"type": "integer"}},
                   "required": ["id"], "additionalProperties": False}, "strict": True,
}


class StickerLibrary:
    def __init__(self, path):
        self.path = path
        with closing(self.connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS images (
                    id INTEGER PRIMARY KEY, sha TEXT UNIQUE NOT NULL, data BLOB NOT NULL);
                CREATE TABLE IF NOT EXISTS catalog (
                    room TEXT NOT NULL, id INTEGER NOT NULL REFERENCES images(id), label TEXT NOT NULL,
                    PRIMARY KEY(room,id));
                CREATE TABLE IF NOT EXISTS excluded (
                    room TEXT NOT NULL, sha TEXT NOT NULL, PRIMARY KEY(room,sha));
            """)

    def connect(self):
        return sqlite3.connect(self.path, timeout=8)

    def save(self, room, data, label=""):
        if not 0 < len(data) <= 12 * 1024 * 1024:
            raise ValueError("表情图片大小超限")
        with Image.open(io.BytesIO(data), formats=("JPEG", "PNG", "GIF", "WEBP", "BMP")) as im:
            if im.width * im.height > 20_000_000:
                raise ValueError("表情图片尺寸超限")
            im.verify()
        sha = hashlib.sha256(data).hexdigest()
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM excluded WHERE room=? AND sha=?", (room, sha)).fetchone():
                return None
            row = db.execute("SELECT id FROM images WHERE sha=?", (sha,)).fetchone()
            key = row[0] if row else db.execute("INSERT INTO images(sha,data) VALUES(?,?)", (sha, data)).lastrowid
            db.execute("""INSERT INTO catalog(room,id,label) VALUES(?,?,?) ON CONFLICT(room,id)
                          DO UPDATE SET label=excluded.label WHERE catalog.label=''""", (room, key, label[:240]))
        return key

    def label(self, room, key, note):
        with closing(self.connect()) as db, db:
            db.execute("UPDATE catalog SET label=? WHERE room=? AND id=? AND label=''",
                       (note.strip()[:240], room, key))

    def candidates(self, room, question, context, *, direct):
        with closing(self.connect()) as db:
            rows = db.execute("SELECT id,label FROM catalog WHERE room=? AND label<>''", (room,)).fetchall()
        if not rows:
            return {}
        # Match the request first, then recent conversation. Rotate the rest for casual reactions.
        main = words(question)
        recent = words(" ".join(row["内容"][:200] for row in context[-4:]))
        random.shuffle(rows)
        def relevance(row):
            terms = words(row[1])
            return 4 * len(main & terms) + len(recent & terms)
        best = sorted(rows, key=relevance, reverse=True)
        return dict(best[:160 if direct else 38])

    def original(self, room, key):
        if type(key) is not int or not 0 < key < 2**63:
            return None
        with closing(self.connect()) as db:
            return db.execute("""SELECT images.data,catalog.label FROM catalog JOIN images USING(id)
                                 WHERE room=? AND id=?""", (room, key)).fetchone()
