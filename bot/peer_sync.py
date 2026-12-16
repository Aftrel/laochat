import json
import os
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from run_log import error_fields

PEER_CONFIG_PATH = Path(os.environ["LOCALAPPDATA"]) / "QQGeminiBot" / "peer-rooms.json"


def load_peer_map(self_role, peer_role, config_path=PEER_CONFIG_PATH):
    """Return {peer_room_id: local_room_id} from the shared peer-rooms.json file."""
    path = Path(config_path)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    mapping = {}
    used_local = set()
    for pair in data.get("pairs") or []:
        if not isinstance(pair, dict):
            continue
        local_id = pair.get(self_role)
        peer_id = pair.get(peer_role)
        if isinstance(local_id, str) and local_id and isinstance(peer_id, str) and peer_id:
            if peer_id not in mapping and local_id not in used_local:
                mapping[peer_id] = local_id
                used_local.add(local_id)
    return mapping


def register_peer_pair(laochat_room, hakimi_room, name="", config_path=PEER_CONFIG_PATH):
    """Upsert a (laochat_room <-> hakimi_room) mapping in peer-rooms.json."""
    if not laochat_room or not hakimi_room or laochat_room == hakimi_room:
        return
    path = Path(config_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Coordinate writers in both processes while atomically replacing the shared JSON file.
    with closing(sqlite3.connect(path.with_name("peer-turns.sqlite3"), timeout=3)) as guard:
        guard.execute("BEGIN IMMEDIATE")
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        pairs = data.setdefault("pairs", [])
        existing = None
        for pair in pairs:
            left, right = pair["laochat"], pair["hakimi"]
            if (left, right) == (laochat_room, hakimi_room):
                existing = pair
            elif left == laochat_room or right == hakimi_room:
                raise ValueError("其中一端已关联其他群，请先核对配对")
        if existing is None:
            pairs.append({"name": name or "共享群", "laochat": laochat_room, "hakimi": hakimi_room})
        elif name and name != existing.get("name"):
            existing["name"] = name
        else:
            return
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)



class PeerSync:
    """Read-only SQLite watcher that bridges replies between two local QQ bots."""

    def __init__(
        self,
        bot,
        *,
        self_role,
        peer_role,
        peer_name,
        peer_db_path,
        config_path=PEER_CONFIG_PATH,
        poll_interval=1.5,
    ):
        self.bot = bot
        self.self_role = self_role
        self.peer_role = peer_role
        self.peer_name = peer_name
        self.peer_db_path = Path(peer_db_path)
        self.config_path = Path(config_path)
        self.poll_interval = poll_interval
        self.cursors = {}
        self._started = False
        self._stop = threading.Event()

    def start(self):
        if self._started:
            return
        self._started = True
        threading.Thread(target=self._loop, name=f"peer-sync-{self.peer_role}", daemon=True).start()

    def stop(self):
        self._stop.set()

    def _connect_peer_ro(self):
        return sqlite3.connect(f"file:{self.peer_db_path}?mode=ro", uri=True, timeout=3)

    def poll_once(self, *, trigger=True):
        if not self.peer_db_path.is_file():
            return 0
        mapping = load_peer_map(self.self_role, self.peer_role, self.config_path)
        if not mapping:
            return 0
        imported = 0
        with closing(self._connect_peer_ro()) as db:
            for peer_room, local_room in mapping.items():
                if peer_room not in self.cursors:
                    cutoff = time.time() - 900
                    rows = db.execute(
                        """SELECT seq, stamp, body, qq_type FROM messages
                           WHERE room=? AND sender IS NULL AND stamp>=? ORDER BY seq ASC""",
                        (peer_room, cutoff),
                    ).fetchall()
                    max_row = db.execute("SELECT max(seq) FROM messages WHERE room=?", (peer_room,)).fetchone()
                    self.cursors[peer_room] = max_row[0] or 0
                    for seq, stamp, body, qq_type in rows:
                        if self.bot.ingest_peer_message(
                            local_room, self.peer_role, self.peer_name, seq, stamp, body, qq_type, trigger=False
                        ):
                            imported += 1
                    continue
                last_seq = self.cursors[peer_room]
                rows = db.execute(
                    """SELECT seq, stamp, body, qq_type FROM messages
                       WHERE room=? AND sender IS NULL AND seq>? ORDER BY seq ASC""",
                    (peer_room, last_seq),
                ).fetchall()
                for seq, stamp, body, qq_type in rows:
                    self.cursors[peer_room] = seq
                    if self.bot.ingest_peer_message(
                        local_room, self.peer_role, self.peer_name, seq, stamp, body, qq_type, trigger=trigger
                    ):
                        imported += 1
        return imported

    def _loop(self):
        last_failure = None
        while not self._stop.is_set():
            try:
                self.poll_once(trigger=True)
                if last_failure is not None and self.bot.log:
                    self.bot.log.service("跨机器人同步恢复")
                last_failure = None
            except Exception as exc:
                if self.bot.log and type(exc) != last_failure:
                    self.bot.log.service("跨机器人同步失败", **error_fields(exc))
                last_failure = type(exc)
            self._stop.wait(self.poll_interval)
