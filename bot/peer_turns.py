"""Addressed turns shared by the two QQ gateway processes on this PC."""
import hashlib
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from message_context import AddressInfo, TurnContext, ensure_turn
from peer_sync import PEER_CONFIG_PATH, load_peer_map
from visuals import message_indices
from work_control import wants_two_images


NAMES = {"laochat": "老chat", "hakimi": "哈基米"}
TAG = re.compile(r"""<@!?([\w-]+)>|<qqbot-at-user\s+id=["']([\w-]+)["']\s*/>""", re.I)
EVERYONE = re.compile(r"<qqbot-at-everyone\s*/>|<@all>", re.I)
CALL_NAME = re.compile(r"[@＠]?(老chat|哈基米)", re.I)
QUOTED = re.compile(r"「[^」]*」|『[^』]*』|“[^”]*”|\"[^\"\n]*\"")
CALL_END = re.compile(r"$|[，,。.!！?？：:\s、～~]|在吗|在不在|你|帮|请|能|来|说|觉得|怎么看|重画|再画|画|给|绘|生成|做张|做个|别|先别|停|取消|不用|不要|这张别")
JOIN = re.compile(r"(?:[、，,\s&＆和跟与]+|(?=[@＠]))")
TAIL_CALL = re.compile(r"(?P<sep>[?？，,\s]+)[@＠]?(?P<name>老chat|哈基米)[。.!！?？～~\s]*$", re.I)
QUESTION_END = re.compile(r"(?:怎么看|怎么样|多少(?:分)?|[吗么呢])$")
GROUP_COMPARE = re.compile(r"^[\s，,、]*(?:哪个|谁更|谁比较|有什么区别)")
ID_FIELDS = ("member_openid", "id", "user_openid")
ROLE = {name.casefold(): role for role, name in NAMES.items()}
# An offline peer cannot leave another bot muted indefinitely.
RESERVATION_SECONDS = 60


class TurnYielded(Exception):
    """The recipient of a newer direct call has the floor."""


def called_names(text):
    """Parse clear forms of address. Ambiguous mentions go to the model."""
    rest = re.sub(r"^(?:喂|嘿)[，,\s]*", "", text.lstrip())
    roles = set()
    while match := CALL_NAME.match(rest):
        after = rest[match.end():]
        if roles and GROUP_COMPARE.match(after):
            return set()
        sep = JOIN.match(after)
        more = sep and CALL_NAME.match(after[sep.end():])
        boundary = after if match[0].startswith(("@", "＠")) else after.lstrip()
        if not (more or CALL_END.match(boundary) or (roles and after.startswith(("都", "各", "一起", "分别", "两位")))):
            break
        if boundary.startswith(("说过", "说的", "说完", "说自己")):
            break
        roles.add(ROLE[match[1].casefold()])
        if not more:
            break
        rest = after[sep.end():]
    if not roles:
        tail = TAIL_CALL.search(text)
        if tail:
            lead = text[:tail.start()].rstrip()
            if lead and ("?" in tail["sep"] or "？" in tail["sep"] or QUESTION_END.search(lead)):
                roles.add(ROLE[tail["name"].casefold()])
    return roles


def address(kind, message, text, role, self_ids, speakers):
    """Return native-self, addressees, unresolved bot mention, and model-visible text."""
    labels = {k: NAMES[role] for k in self_ids}
    targets = set()
    native = False
    unknown_bot = False
    extras = []
    all_mention = bool(EVERYONE.search(text))
    tags = {m[1] or m[2] for m in TAG.finditer(text)}
    for item in message.get("mentions") or ():
        if not isinstance(item, dict):
            continue
        if item.get("scope") == "all":
            all_mention = True
            continue
        ids = [str(item[k]) for k in ID_FIELDS if item.get(k)]
        supplied = item.get("username")
        name = " ".join(supplied.split())[:80] if isinstance(supplied, str) else ""
        own = item.get("is_you") is True or bool(self_ids.intersection(ids))
        target = None
        if own:
            target = role
        elif item.get("bot") is True or (item.get("bot") is None and not any(k in speakers for k in ids)):
            target = ROLE.get(name.casefold())
        if own:
            native = True
        if target:
            targets.add(target)
        elif item.get("bot") is True:
            unknown_bot = True
        display = NAMES[target] if target else name or next((speakers[k] for k in ids if k in speakers), "群成员")
        labels.update(dict.fromkeys(ids, display))
        if not tags.intersection(ids) and not re.search(r"[@＠]" + re.escape(display), text, re.I):
            extras.append("@" + display)
    native |= bool(tags.intersection(self_ids)) or (kind == "GROUP_AT_MESSAGE_CREATE" and not all_mention)
    if native:
        targets.add(role)
    if all_mention and not EVERYONE.search(text) and "@全体成员" not in text:
        extras.insert(0, "@全体成员")
    # Native markup is addressed separately. Do not reinterpret a human's nickname as a wake word.
    bare = TAG.sub("", EVERYONE.sub("", text)).lstrip(" \t、，,")
    text_names = frozenset()
    if not (targets or unknown_bot or all_mention):
        targets.update(called_names(text))
    if not (message.get("mentions") or TAG.search(text) or all_mention or targets or unknown_bot):
        unquoted = QUOTED.sub(" ", bare)
        text_names = frozenset(ROLE[m[1].casefold()] for m in CALL_NAME.finditer(unquoted)
                               if not re.match(r"[A-Za-z0-9_]", unquoted[m.end():]))
    def render(match):
        uid = match[1] or match[2]
        return "@" + (labels.get(uid) or speakers.get(uid) or "群成员")
    display = TAG.sub(render, EVERYONE.sub("@全体成员", text))
    return AddressInfo(
        native_mention=native,
        mentioned_names=text_names,
        targets=frozenset(targets),
        unknown_bot=unknown_bot,
        display_text=" ".join([*dict.fromkeys(extras), display]).strip(),
    )


def signature(message):
    # QQ can give the two applications different message and member IDs.
    stamp = message.get("timestamp")
    if not stamp:
        index, _ = message_indices(message)
        return "idx:" + str(index) if index else ""
    text = TAG.sub("", message.get("content") or "")
    text = re.sub(r"[@＠](?:老chat|哈基米)", "", text, flags=re.I)
    return hashlib.sha256((str(stamp) + "\n" + " ".join(text.split())).encode()).hexdigest()


class PeerTurns:
    def __init__(self, role, config=PEER_CONFIG_PATH):
        self.role = role
        self.peer = next(key for key in NAMES if key != role)
        self.config = Path(config)
        self.path = self.config.with_name("peer-turns.sqlite3")
        self.mapping = {}
        self.version = None
        self.ready = False
        self.lease_seconds = 45.0  # Replaced with QQ's negotiated heartbeat interval on READY.

    def room(self, gid):
        try:
            version = self.config.stat().st_mtime_ns
        except FileNotFoundError:
            return None
        if version != self.version:
            pairs = load_peer_map(self.peer, self.role, self.config)
            self.mapping = {local: local if self.role == "laochat" else other for local, other in pairs.items()}
            self.version = version
        return self.mapping.get(gid)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=3)
        if not self.ready:
            db.execute("""CREATE TABLE IF NOT EXISTS turns (
                room TEXT, target TEXT, owner_mid TEXT, observer_mid TEXT, signature TEXT,
                until REAL, UNIQUE(room,target,owner_mid), UNIQUE(room,target,observer_mid))""")
            db.execute("""CREATE TABLE IF NOT EXISTS image_jobs (
                room TEXT, laochat TEXT, hakimi TEXT, group_idx TEXT, signature TEXT,
                body_hash TEXT, arrival REAL, created REAL,
                UNIQUE(room,laochat), UNIQUE(room,hakimi))""")
            with db:
                db.execute("BEGIN IMMEDIATE")
                if "deadline" not in {r[1] for r in db.execute("PRAGMA table_info(turns)")}:
                    db.execute("ALTER TABLE turns ADD COLUMN deadline REAL")
                    db.execute("UPDATE turns SET until=MIN(until,?)", (time.time(),))
            self.ready = True
        return db

    def gateway_closed(self):
        # Also discard reservations from a previous worker when a new QQ session starts.
        with closing(self.connect()) as db, db:
            db.execute("""UPDATE turns SET until=MIN(until,?), deadline=NULL
                          WHERE target=? AND deadline IS NOT NULL""", (time.time(), self.role))

    def gateway_ready(self, interval):
        self.gateway_closed()
        self.lease_seconds = min(RESERVATION_SECONDS, max(2.0, interval * 1.5 + 2))

    def heartbeat_ack(self):
        now = time.time()
        with closing(self.connect()) as db, db:
            db.execute("""UPDATE turns SET until=MIN(deadline,?)
                          WHERE target=? AND deadline>? AND until>?""",
                       (now + self.lease_seconds, self.role, now, now))

    def claim_drawing(self, message):
        """Pair each application's delivery once, before any paid generation request."""
        room = self.room(message.group_openid)
        if not room or message.route.separate_drawings or wants_two_images(message.content):
            return True
        mid = message.message_id
        idx, _ = message_indices(message.raw)
        idx = str(idx) if idx else None
        sig = signature(message.raw) or None
        text = TAG.sub("", message.raw.get("content") or message.content)
        digest = hashlib.sha256(" ".join(text.split()).encode()).hexdigest()
        now = time.time()
        arrival = message.turn_since or now
        # role and peer are the two fixed column names established by the constructor.
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM image_jobs WHERE created<?", (now - 86400,))
            if db.execute(f"SELECT 1 FROM image_jobs WHERE room=? AND {self.role}=?", (room, mid)).fetchone():
                return False
            row = db.execute(f"""SELECT rowid FROM image_jobs WHERE room=? AND {self.role} IS NULL AND
                ({self.peer}=? OR group_idx=? OR ((group_idx IS NULL OR ? IS NULL) AND
                (signature=? OR ((signature IS NULL OR ? IS NULL) AND body_hash=? AND ABS(arrival-?)<=4))))
                ORDER BY ({self.peer}=?) DESC, (group_idx=?) DESC, ABS(arrival-?) LIMIT 1""",
                (room, mid, idx, idx, sig, sig, digest, arrival, mid, idx, arrival)).fetchone()
            if row:
                db.execute(f"UPDATE image_jobs SET {self.role}=? WHERE rowid=?", (mid, row[0]))
                return False
            db.execute(f"""INSERT INTO image_jobs(room,{self.role},group_idx,signature,body_hash,arrival,created)
                VALUES(?,?,?,?,?,?,?)""", (room, mid, idx, sig, digest, arrival, now))
            return True

    def observe(self, message, targets):
        raw = message.raw if isinstance(message, TurnContext) else message
        gid = message.group_openid if isinstance(message, TurnContext) else message["group_openid"]
        mid = message.message_id if isinstance(message, TurnContext) else message["id"]
        room = self.room(gid)
        if not room or not targets:
            return
        sig, now = (message.turn_signature if isinstance(message, TurnContext) and message.turn_signature else signature(raw)), time.time()
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM turns WHERE until < ?", (now - 600,))
            for target in targets:
                local, other = ("owner_mid", "observer_mid") if target == self.role else ("observer_mid", "owner_mid")
                if db.execute(f"SELECT 1 FROM turns WHERE room=? AND target=? AND {local}=?",
                              (room, target, mid)).fetchone():
                    continue
                row = db.execute(f"""SELECT rowid FROM turns WHERE room=? AND target=? AND {local} IS NULL
                    AND ({other}=? OR (signature=? AND signature!='')) ORDER BY ({other}=?) DESC, rowid LIMIT 1""",
                                 (room, target, mid, sig, mid)).fetchone()
                # An observer can reserve this specific message. Only the recipient can
                # reserve the floor for later messages, once its QQ event actually arrives.
                owns = target == self.role
                until = now + self.lease_seconds if owns else now
                deadline = now + RESERVATION_SECONDS if owns else None
                if row:
                    if owns:
                        db.execute("UPDATE turns SET owner_mid=?, until=?, deadline=? WHERE rowid=?",
                                   (mid, until, deadline, row[0]))
                    else:
                        db.execute("UPDATE turns SET observer_mid=? WHERE rowid=?", (mid, row[0]))
                else:
                    db.execute(f"INSERT INTO turns(room,target,{local},signature,until,deadline) VALUES(?,?,?,?,?,?)",
                               (room, target, mid, sig, until, deadline))

    def finish(self, message):
        gid = message.group_openid if isinstance(message, TurnContext) else message["group_openid"]
        mid = message.message_id if isinstance(message, TurnContext) else message["id"]
        room = self.room(gid)
        if room:
            with closing(self.connect()) as db, db:
                db.execute("UPDATE turns SET until=MIN(until,?), deadline=NULL WHERE room=? AND target=? AND owner_mid=?",
                           (time.time(), room, self.role, mid))

    def quiet(self, message):
        turn = ensure_turn(message)
        if turn.task.cancelled():
            return True
        since = turn.turn_since
        if since is None or turn.explicit_call:
            return False
        room = self.room(turn.group_openid)
        if not room:
            return False
        # The entire lifetime of a draft matters, even when the peer has already finished.
        # A bot-to-bot follow-up reuses a human carrier ID only for the QQ send API.
        mid = None if turn.from_peer else turn.message_id
        sig = turn.turn_signature or ""
        with closing(self.connect()) as db:
            return bool(db.execute("""SELECT 1 FROM turns WHERE room=? AND target=? AND
                ((owner_mid IS NOT NULL AND until>?) OR owner_mid=? OR observer_mid=? OR (signature!='' AND signature=?)) LIMIT 1""",
                                   (room, self.peer, since, mid, mid, sig)).fetchone())
