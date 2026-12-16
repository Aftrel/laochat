import heapq
import hashlib
import json
import re
import sqlite3
import time
from contextlib import closing
from datetime import date, datetime, timedelta
from itertools import groupby
from math import log
from pathlib import Path

from message_context import TurnContext
from qq_quotes import parse_reference
from run_log import error_fields, log_event


MAX_LINES = 10_000
MAX_LINE = 4_000
RECENT_LINES = 200
AMBIENT_LINES = 80
RECENT_BYTES = 40_000
RECAP = re.compile(r"总结|概括|回顾|聊过什么|聊了什么|最早|第一条|从头|一开始")
RECALL = re.compile(r"以前|之前|前几天|昨天|上周|上星期|上个月|还记得|提(?:到|起|过)|说过|聊过|群历史|群史|聊天记录|上下文")
CHAT_DATE = r"(?:[\d一二三四五六七八九十]{1,3}月(?:[\d一二三四五六七八九十]{1,3}[日号]?|某一天)?|\d{4}[-/]\d{1,2}[-/]\d{1,2})"
ANNIVERSARY = re.compile(r"(?<![\d一二三四五六七八九十大])(?:(?P<last>去年|[1一]年前)|前年|[2两二]年前)\s*的?\s*今天")
PAST_CHAT = re.compile(r"聊天记录|群聊记录|群记录|群历史|(?:群聊|聊天)历史|群消息|历史消息|群内发言|"
                       r"(?:查|翻|搜|读|回顾|盘点|总结|整理).{0,8}群史|群史(?:里|中|上|最早|第一)|"
                       rf"(?:{CHAT_DATE}|{ANNIVERSARY.pattern})[\s，,]*(?:那天|当天)?(?:的群聊|都?聊|讨论了|说了)|"
                       r"(?:群里|本群|我们群).{0,12}(?:消息|记录|原话)|(?:最早|第一条).{0,6}(?:群聊|消息|发言)|"
                       r"(?:查|搜|回顾|翻|总结|概括|盘点|回忆).{0,12}(?:群聊|群里.{0,8}(?:说|聊|发言))|"
                       r"(?:群里|群友|本群|我们|咱们|大家).{0,12}(?:聊|发过|提过|说过|讨论过|发言|原话)|"
                       r"(?:谁|哪位).{0,6}(?:说的|说过|发的|发过|提的|提过|提到)|"
                       r"(?:上次|那次|当时|刚才|之前|以前|前几天|上周|昨天).{0,12}(?:群里|我们|咱们|说的|说过|说了|聊|提的|提过|提到|发的|发过|发了)|"
                       r"(?:看到|记得|翻翻|翻一下|查查).{0,12}(?:以前|之前|前几天|昨天|上周|去年)")
ASK_HISTORY = re.compile(r"[?？]|吗|么|哪|谁|多少|什么|啥|几条|记不记得|能不能|有没有|怎么|帮我|翻|找找|查|搜|回顾|总结|概括|盘点|回忆|整理|列出|读一下|通读")
SKIP_HISTORY = re.compile(r"(?:别|不要|不用|不必|无需|不需要)(?:再|专门)?(?:查|搜|翻|读|看|调取|回顾)"
                          r"[^，。？！,?!\n]{0,8}?(?:群史|群历史|群聊历史|群聊记录|群记录|聊天记录|历史消息|群消息)")


def asks_about_group_history(text):
    return bool(PAST_CHAT.search(text) and ASK_HISTORY.search(text) and not SKIP_HISTORY.search(text))


def anniversary_dates(question, today):
    if not asks_about_group_history(question):
        return []
    dates = []
    years_ago = {1 if match["last"] else 2 for match in ANNIVERSARY.finditer(question)}
    for years in sorted(years_ago):
        try:
            dates.append(today.replace(year=today.year - years))
        except ValueError:  # February 29 did not exist in the target year.
            continue
    return dates


def words(text):
    terms = set()
    for run in re.findall(r"[a-z0-9_]+|[\u3400-\u9fff]+", text.casefold()):
        if run.isascii():
            terms.add(run)
        else:
            terms.update(run[i:i + 2] for i in range(len(run) - 1))
    return terms


class HistoryStore:
    semantic = None  # Optional local indices, published together after warm-up.

    def __init__(self, path):
        self.path = path
        profile_file = Path(path).with_name("group-members.json")
        try:
            self.members = json.loads(profile_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self.members = {}
        with closing(self.connect()) as db:
            db.execute("PRAGMA auto_vacuum=FULL")
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(f"""
                CREATE TABLE IF NOT EXISTS messages (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    room TEXT NOT NULL, mid TEXT NOT NULL, stamp REAL NOT NULL,
                    sender TEXT, body TEXT NOT NULL, direct INTEGER NOT NULL,
                    UNIQUE(room, mid)
                );
                CREATE INDEX IF NOT EXISTS room_order ON messages(room, seq);
                CREATE TRIGGER IF NOT EXISTS roll_room AFTER INSERT ON messages BEGIN
                    DELETE FROM messages WHERE room=NEW.room AND seq < (
                        SELECT seq FROM messages WHERE room=NEW.room
                        ORDER BY seq DESC LIMIT 1 OFFSET {MAX_LINES - 1}
                    );
                END;
            """)
            with db:
                db.execute("BEGIN IMMEDIATE")
                columns = {row[1] for row in db.execute("PRAGMA table_info(messages)")}
                for name, kind in (("qq_type", "INTEGER"), ("msg_idx", "TEXT"), ("ref_mid", "TEXT"),
                                   ("ref_idx", "TEXT"), ("ref_preview", "TEXT")):
                    if name not in columns:
                        db.execute(f"ALTER TABLE messages ADD COLUMN {name} {kind}")
                db.execute("""CREATE INDEX IF NOT EXISTS room_msg_idx ON messages(room,msg_idx)
                              WHERE msg_idx IS NOT NULL""")

    def connect(self):
        return sqlite3.connect(self.path, timeout=8)

    def recent_speakers(self, room):
        """Seed a room's pacing clock after a restart, without loading message bodies."""
        with closing(self.connect()) as db:
            rows = db.execute("""
                SELECT stamp, sender FROM messages WHERE room=? AND sender IS NOT NULL
                ORDER BY seq DESC LIMIT 128
            """, (room,)).fetchall()
        return reversed(rows)

    def identity(self, message):
        gid = message.group_openid if isinstance(message, TurnContext) else message["group_openid"]
        room = self.members.get(gid)
        if isinstance(message, TurnContext):
            author = message.author
            sender = author.get("member_openid") or author.get("id") or message.sender
        else:
            author = message.get("author") or {}
            sender = author.get("member_openid") or author.get("id")
        raw = message.raw if isinstance(message, TurnContext) else message
        mid = message.message_id if isinstance(message, TurnContext) else raw.get("id")
        quote = self.quote_context(gid, mid, raw=raw, sender=sender or "未知")
        if not room:
            return quote
        details = {**quote, "当前发言人": room["speakers"].get(sender, "身份未确认"),
                   "本群成员资料": room["profiles"]}
        if room.get("group_info"):
            details["当前QQ群"] = room["group_info"]
        if room.get("glossary"):
            details["本群确认过的词义和用法"] = room["glossary"]
        if room.get("style"):
            details["本群聊天习惯"] = room["style"]
        return details

    def _resolve_quote(self, db, room, seq, sender, ref_mid, ref_idx, preview, *, limit=MAX_LINE):
        if not (ref_mid or ref_idx or preview is not None):
            return {}
        source = None
        if ref_mid:
            source = db.execute("""SELECT sender, stamp, body FROM messages
                                   WHERE room=? AND mid=? AND seq<?""", (room, ref_mid, seq)).fetchone()
        if source is None and ref_idx:
            matches = db.execute("""SELECT sender, stamp, body FROM messages
                                    WHERE room=? AND msg_idx=? AND seq<? LIMIT 2""",
                                 (room, ref_idx, seq)).fetchall()
            if len(matches) == 1:
                source = matches[0]

        names = self.members.get(room, {}).get("speakers", {})
        def label(who):
            if who is None:
                return "机器人（你自己）"
            if who in names:
                return names[who]
            return who[8:] if who.startswith("qq-card:") else "身份未确认"

        relation = {"回复人": label(sender), "被回复人": "身份未确认"}
        if source:
            author, stamp, body = source
            relation["被回复人"] = label(author)
            relation["原消息时间"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stamp))
        else:
            relation["核对结果"] = "本群留存里未能定位原消息"
            body = preview
        fields = {"引用关系": relation}
        if body:
            fields["当前引用的群消息"] = body if len(body) <= limit else body[:limit] + "…"
        return fields

    def quote_context(self, room, mid, *, raw=None, sender="未知"):
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            row = db.execute("""SELECT seq, sender, ref_mid, ref_idx, ref_preview FROM messages
                                WHERE room=? AND mid=?""", (room, mid)).fetchone()
            if row:
                return self._resolve_quote(db, room, *row)
            if raw:
                ref = parse_reference(raw)
                if ref.message_id != mid:
                    return self._resolve_quote(db, room, 2**63 - 1, sender, ref.message_id,
                                               ref.group_index, ref.preview)
        return {}

    def remember_reference(self, room, mid, raw):
        """A duplicate QQ push may carry fields missing from the first delivery."""
        ref = parse_reference(raw)
        if any((ref.own_index, ref.message_id, ref.group_index)) or ref.preview is not None:
            with closing(self.connect()) as db, db:
                self._merge_reference(db, room, mid, ref)

    @staticmethod
    def _merge_reference(db, room, mid, ref):
        db.execute("""UPDATE messages SET msg_idx=coalesce(msg_idx,?), ref_mid=coalesce(ref_mid,?),
                      ref_idx=coalesce(ref_idx,?), ref_preview=coalesce(nullif(ref_preview,''),?,ref_preview)
                      WHERE room=? AND mid=?""",
                   (ref.own_index, ref.message_id, ref.group_index, ref.preview, room, mid))

    def describe_image(self, room, mid, body):
        with closing(self.connect()) as db, db:
            db.execute("UPDATE messages SET body=? WHERE room=? AND mid=?", (body[:MAX_LINE], room, mid))

    def append_sound(self, room, mid, note):
        with closing(self.connect()) as db, db:
            db.execute("UPDATE messages SET body=substr(body,1,?) || ? WHERE room=? AND mid=?",
                       (MAX_LINE - len(note) - 1, "\n" + note, room, mid))

    def message_body(self, room, mid):
        with closing(self.connect()) as db:
            row = db.execute("SELECT body FROM messages WHERE room=? AND mid=?", (room, mid)).fetchone()
            return row[0] if row else ""

    def picture_catalog(self, room, candidates):
        if not candidates:
            return []
        ids = list(dict.fromkeys(pic.mid for _, pic in candidates))
        placeholders = ",".join("?" for _ in ids)
        with closing(self.connect()) as db:
            rows = {mid: (sender, body, stamp) for mid, sender, body, stamp in db.execute(
                f"SELECT mid,sender,body,stamp FROM messages WHERE room=? AND mid IN ({placeholders})", (room, *ids))}
        names = self.members.get(room, {}).get("speakers", {})
        catalog = []
        for number, (source, pic) in enumerate(candidates, 1):
            sender, body, stamp = rows.get(pic.mid, ("", "", 0))
            catalog.append({"编号": number, "来源": source, "原消息内序号": pic.position,
                            "发言人": "老chat" if pic.uploaded else names.get(sender, "群友"),
                            "时间": time.strftime("%m-%d %H:%M:%S", time.localtime(stamp)) if stamp else "",
                            "原消息笔记": body[:1000]})
        return catalog

    def last_drawing(self, room, reply_to=None):
        """Find the drawing in this room that a follow-up can reasonably refer to."""
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            if reply_to:
                row = db.execute("SELECT seq FROM messages WHERE room=? AND mid=?", (room, reply_to)).fetchone()
                if not row:
                    return None
                boundary, cutoff, limit = row[0], 0, 1
            else:
                boundary, cutoff, limit = 2**63 - 1, time.time() - 1800, 30
            rows = db.execute("""SELECT seq, sender, body, qq_type FROM messages
                                 WHERE room=? AND seq<=? AND stamp>=? ORDER BY seq DESC LIMIT ?""",
                              (room, boundary, cutoff, limit))
            for seq, sender, body, qq_type in rows:
                if sender is not None or not body.startswith("[生成图片] "):
                    continue
                if qq_type is None:
                    # Old versions stored the same prefix for genuine images and text imitating one.
                    previous = db.execute("""SELECT sender, direct, body FROM messages WHERE room=? AND seq<?
                                             ORDER BY seq DESC LIMIT 1""", (room, seq)).fetchone()
                    if not (previous and previous[0] and previous[1] and
                            re.search(r"画|绘|出图|生图|生成.{0,5}(?:图|张|幅)|来一?[张幅]", previous[2])):
                        continue
                elif qq_type != 7:
                    continue
                return body.removeprefix("[生成图片] ")
        return None

    def record(self, room, mid, sender, text, direct=False, *, qq_type=None, raw=None):
        """Return row id for a new event or an ordinary event upgraded to a mention."""
        raw = raw or {}
        ref = parse_reference(raw)
        stamp = time.time()
        if isinstance(raw.get("timestamp"), str):
            try:
                stamp = datetime.fromisoformat(raw["timestamp"].replace("Z", "+00:00")).timestamp()
            except (ValueError, OverflowError, OSError):
                pass
        with closing(self.connect()) as db, db:
            row = db.execute("""
                INSERT INTO messages(room, mid, stamp, sender, body, direct, qq_type, msg_idx, ref_mid, ref_idx, ref_preview)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(room,mid) DO UPDATE SET direct=1,
                    msg_idx=coalesce(messages.msg_idx,excluded.msg_idx), ref_mid=coalesce(messages.ref_mid,excluded.ref_mid),
                    ref_idx=coalesce(messages.ref_idx,excluded.ref_idx),
                    ref_preview=coalesce(nullif(messages.ref_preview,''),excluded.ref_preview,messages.ref_preview),
                    body=CASE WHEN messages.body LIKE '[语音未听清]%' AND excluded.body LIKE '[语音转写]%'
                              THEN excluded.body ELSE messages.body END
                WHERE messages.direct=0 AND excluded.direct=1 AND messages.sender IS NOT NULL
                RETURNING seq
            """, (room, mid, stamp, sender, text[:MAX_LINE], direct, qq_type,
                  ref.own_index, ref.message_id, ref.group_index, ref.preview)).fetchone()
            if row is None and (ref.own_index or ref.message_id or ref.group_index or ref.preview is not None):
                self._merge_reference(db, room, mid, ref)
            return row[0] if row else None

    def context(self, room, question, *, before=None, batch_start=None, full=False,
                ambient=False, include_excerpts=False):
        # One read transaction keeps ordering consistent while QQ continues writing.
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            args = (room, before if before is not None else 2**63-1)
            if full:
                rows = db.execute("SELECT seq,stamp,sender,body FROM messages WHERE room=? AND seq<? ORDER BY seq", args)
                return render_rows(rows, self.members.get(room, {}).get("speakers", {}), batch_start)
            # Trim before computing the search boundary. Rows outside the smaller
            # ambient window must still be findable, including their neighbours.
            limit_recent = AMBIENT_LINES if ambient else RECENT_LINES
            if ambient and before is not None and batch_start is not None and before - batch_start > limit_recent:
                # Sequence numbers can span several rooms. Keep only this room's
                # current burst beyond the normal window, within the old cap.
                burst = db.execute("SELECT count(*) FROM messages WHERE room=? AND seq>=? AND seq<?",
                                   (room, batch_start, before)).fetchone()[0]
                limit_recent = min(RECENT_LINES, max(limit_recent, burst))
            # The brief middle band and full-text hits share one snapshot. Keep
            # retrieval anchored to the full-detail window, not the wider scan.
            hybrid = ambient and include_excerpts and not SKIP_HISTORY.search(question)
            recent = db.execute("""
                SELECT seq, stamp, sender, body FROM messages WHERE room=? AND seq<?
                ORDER BY seq DESC LIMIT ?
            """, (*args, RECENT_LINES if hybrid else limit_recent)).fetchall()
            recent.reverse()
            middle, recent = recent[:-limit_recent], recent[-limit_recent:]
            annotations = {}
            if recent:
                # Keep the thread of recent follow-ups, even if the newest message has no quote.
                # Include the active batch when it spans more than the usual 24-message window.
                start = recent[max(0, len(recent) - 24)][0]
                if batch_start is not None:
                    start = min(start, batch_start)
                quotes = db.execute("""SELECT seq,sender,ref_mid,ref_idx,ref_preview FROM messages
                                       WHERE room=? AND seq>=? AND seq<?
                                       AND (ref_mid IS NOT NULL OR ref_idx IS NOT NULL OR ref_preview IS NOT NULL)""",
                                    (room, start, args[1]))
                for seq, sender, ref_mid, ref_idx, preview in quotes:
                    annotations[seq] = self._resolve_quote(db, room, seq, sender, ref_mid, ref_idx, preview, limit=300)
            older = []
            # Anniversary questions get exact calendar evidence in coverage().
            if (recent and question.strip() and not SKIP_HISTORY.search(question)
                    and not anniversary_dates(question, date.today())):
                # Search from the oldest *visible* recent row, including any part of the
                # SQL window that would otherwise fall outside the byte budget.
                budget = RECENT_BYTES
                boundary = recent[-1][0]
                for seq, _, _, body in reversed(recent):
                    budget -= len(body.encode("utf-8")) + 100
                    if budget < 0:
                        break
                    boundary = seq
                archive = db.execute(
                    "SELECT seq,body,sender FROM messages WHERE room=? AND seq<? ORDER BY seq", (room, boundary)).fetchall()
                if archive:
                    picked = []
                    recall = RECALL.search(question) or RECAP.search(question)
                    limit = 12 if recall else 4
                    picked.extend(older_matches((row[1] for row in archive), len(archive), question[:256], limit,
                                                distinctive_only=not recall))
                    index = (self.semantic or {}).get(room)
                    if index is not None:
                        started = time.monotonic()
                        try:
                            # A long verbatim hit already supplies a specific anchor.
                            terms = words(question[:256])
                            strong = not recall and any(len(terms & words(archive[i][1][:256])) >= 4
                                                        for i in picked[:limit])
                            extra = [] if strong else index.find(
                                archive, question, RECENT_LINES - limit_recent if ambient else 0,
                                lexical=picked, recall=bool(recall))
                            # Keep lexical anchors and their closest neighbours. Semantic hits
                            # share the old limit rather than creating a second history budget.
                            picked = list(dict.fromkeys(picked))
                            picked[limit:limit] = extra
                            picked = picked[:limit * 3]
                            log_event("本地历史检索", semantic_added=len(extra), selected=len(picked),
                                      ms=round(1000 * (time.monotonic() - started)))
                        except Exception as exc:
                            log_event("语义检索失败，沿用关键词", **error_fields(exc))
                    if RECAP.search(question):
                        samples = 8
                        picked.extend(i * (len(archive) - 1) // (samples - 1) for i in range(samples))
                    selected = [archive[i][0] for i in dict.fromkeys(picked)]
                    selected = selected[:44]
                    if selected:
                        placeholders = ",".join("?" for _ in selected)
                        records = dict((r[0], r) for r in db.execute(
                            f"SELECT seq,stamp,sender,body FROM messages WHERE room=? AND seq IN ({placeholders})",
                            (room, *selected)))
                        older = [records[i] for i in selected]
        return context_rows(recent, older, self.members.get(room, {}).get("speakers", {}),
                            batch_start, annotations, middle)

    def coverage(self, room, before, context, *, full=False, question=""):
        cutoff = before if before is not None else 2**63 - 1
        dates = []
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            n, first, last = db.execute(
                "SELECT count(*),min(stamp),max(stamp) FROM messages WHERE room=? AND seq<?",
                (room, cutoff)).fetchone()
            for day in anniversary_dates(question, date.today()):
                start = time.mktime(day.timetuple())
                stop = time.mktime((day + timedelta(days=1)).timetuple())
                matches = db.execute("""
                    SELECT seq,stamp,sender,substr(body,1,300) FROM messages
                    WHERE room=? AND seq<? AND stamp>=? AND stamp<? ORDER BY stamp,seq
                """, (room, cutoff, start, stop)).fetchall()
                sample = matches if len(matches) <= 24 else matches[:12] + matches[-12:]
                names = self.members.get(room, {}).get("speakers", {})
                sample = render_rows(sample, names, None)
                dates.append({"日期": day.isoformat(), "本群当日留存条数": len(matches),
                              "当日原话节选": [[r["时间"][11:], r["发言人"], r["内容"]] for r in sample]})
        def local_time(stamp):
            return time.strftime("%Y-%m-%d %H:%M", time.localtime(stamp)) if stamp is not None else None
        scope = {"本群本机留存条数": n, "本群滚动上限": MAX_LINES, "留存最早": local_time(first), "留存最新": local_time(last),
                "本轮提供条数": len(context), "本轮最早": min((r["时间"] for r in context), default=None),
                "本轮读取方式": "全量" if full else "片段"}
        if full:
            scope["_cache_key"] = "qq-history-" + hashlib.sha256(room.encode()).hexdigest()[:32]
        if dates:
            scope["所问日期核对"] = dates
        return scope


def pack_excerpts(rows):
    """Group by day and minute without merging individual messages or speakers."""
    people = {}
    groups = []
    for day, entries in groupby(rows, key=lambda row: row["时间"][:10]):
        group = [day]
        for clock, messages in groupby(entries, key=lambda row: row["时间"][11:16]):
            line = [clock]
            for row in messages:
                line.extend((people.setdefault(row["发言人"], len(people)), row["内容"]))
            group.append(line)
        groups.append(group)
    return {"稍早的群聊摘录": [list(people), groups],
            "摘录格式": "发言人表，日期，时间，人员索引及片段。"}


def compact_fragment(payload, field):
    """Encode only at the request boundary. Keep all row metadata and original order."""
    rows = payload[field]
    columns = ("时间", "发言人", "内容")
    if not isinstance(rows, list) or not rows or not all(
            isinstance(row, dict) and all(k in row for k in columns)
            and isinstance(row["时间"], str) and row["时间"][10:11] == " " for row in rows):
        return payload
    excerpts = [row for row in rows if row.get("摘录")]
    if excerpts:
        rows = [row for row in rows if not row.get("摘录")]
    days = []
    for day, entries in groupby(rows, key=lambda row: row["时间"][:10]):
        lines = []
        for row in entries:
            line = [row["时间"][11:], row["发言人"], row["内容"]]
            extra = {k: v for k, v in row.items() if k not in columns}
            if extra:
                line.append(extra)
            lines.append(line)
        days.append([day, lines])
    # Keep the stable per-room profile ahead of changing timestamps and speakers.
    profile = {k: payload[k] for k in ("当前QQ群", "本群成员资料", "本群确认过的词义和用法", "本群聊天习惯")
               if k in payload}
    return {**profile, "群聊记录格式": "日期分组。消息依次含时间、发言人、正文及可选标记。",
            **(pack_excerpts(excerpts) if excerpts else {}),
            field: days, **{k: v for k, v in payload.items() if k != field and k not in profile}}


def history_input(content):
    """Build user-role inputs from the current snapshot, preserving an identical middle as the window rolls."""
    original = [{"role": "user", "content": content}]
    if not isinstance(content, str) or '"本轮读取方式"' not in content:
        return original, None
    try:
        payload = json.loads(content)
    except ValueError:
        return original, None
    scope = payload.get("群记录范围") if isinstance(payload, dict) else None
    if not isinstance(scope, dict):
        return original, None
    field = next((k for k in ("群聊片段", "近期群聊") if k in payload), None)
    if field is None:
        return original, None
    def message(data):
        return {"role": "user", "content": json.dumps(data, ensure_ascii=False, separators=(",", ":"))}
    if scope.get("本轮读取方式") == "片段":
        return [message(compact_fragment(payload, field))], None
    if scope.get("本轮读取方式") != "全量":
        return original, None
    cache_key = scope.pop("_cache_key", None)
    rows = payload.pop(field)
    # Skip the expiring edge in the shared prefix. All skipped rows still appear in the final input.
    start = 0
    if rows and len(rows) >= MAX_LINES - 1:
        oldest = date.fromisoformat(rows[0]["时间"][:10])
        boundary = (oldest + timedelta(days=7-oldest.weekday())).isoformat()
        while start < len(rows) and rows[start]["时间"][:10] < boundary:
            start += 1
        # A very active room can fill its whole window inside a week. Anchor to
        # a surviving row instead, so the prefix does not slide with each eviction.
        if start > len(rows) // 8:
            start = 0
            for index, row in enumerate(rows[:512]):
                anchor = json.dumps([row["时间"], row["发言人"], row["内容"]], ensure_ascii=False)
                if hashlib.sha256(anchor.encode()).digest()[0] < 4:
                    start = index
                    break
    end = len(rows)
    while end > start and rows[end-1]["时间"][:10] == rows[-1]["时间"][:10]:
        end -= 1
    # Keep complete blocks from today's busy conversation eligible for reuse as well.
    tail = end + ((len(rows)-end)//128)*128
    messages = []
    if end > start:
        messages.append(message({"历史中段": history_days(rows[start:end])}))
    if tail > end:
        messages.append(message({"中段之后的记录": history_days(rows[end:tail])}))
    payload["最早一段"] = history_days(rows[:start])
    payload["最新一段"] = history_days(rows[tail:])
    payload["群聊记录格式"] = "按时间分段。日期、发言人表及消息，消息含时间、人员索引、文本及可选标记。"
    messages.append(message(payload))
    return messages, cache_key


def history_days(rows):
    days = []
    for day, entries in groupby(rows, key=lambda r: r["时间"][:10]):
        people = {}
        lines = []
        for row in entries:
            who = people.setdefault(row["发言人"], len(people))
            line = [row["时间"][11:], who, row["内容"]]
            if row.get("本轮"):
                line.append("本轮")
            lines.append(line)
        days.append([day, list(people), lines])
    return days


def older_matches(texts, boundary, question, limit=70, *, distinctive_only=False):
    terms = words(question)
    if not terms or not boundary:
        return []
    hits = []
    freq = dict.fromkeys(terms, 0)
    for index, text in enumerate(texts):
        line = text.casefold()
        matched = [term for term in terms if term in line]
        if matched:
            hits.append((index, matched))
            for term in matched:
                freq[term] += 1
    weight = {term: log(1 + boundary / (1 + count)) for term, count in freq.items()}
    if distinctive_only:
        # Ordinary banter should not pull in old messages merely sharing frequent words.
        hits = ((i, terms) for i, terms in hits if any(freq[t] <= max(2, boundary // 32) for t in terms))
    best = heapq.nlargest(limit, ((sum(weight[t] for t in matched), i) for i, matched in hits))
    # Reserve space for the matches themselves before adding surrounding conversation.
    return [i for _, i in best] + [j for _, i in best for j in (i-1, i+1) if 0 <= j < boundary]


def shorter_request(content):
    """Drop only optional chat history on a rejected request. Keep files and images intact."""
    if isinstance(content, list):
        result = list(content)
        for i, part in enumerate(content):
            if isinstance(part, dict) and part.get("type") == "input_text":
                shorter = shorter_request(part.get("text"))
                if shorter is not None:
                    result[i] = {**part, "text": shorter}
        return result if result != content else None
    if not isinstance(content, str):
        return None
    try:
        payload = json.loads(content)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    question = (payload.get("当前发言原文") or payload.get("当前提问") or payload.get("待回应的群消息")
                or payload.get("发图配文") or "")
    for field in ("群聊片段", "近期群聊", "前面群聊", "聊天片段"):
        rows = payload.get(field)
        if not isinstance(rows, list) or not rows or not all(isinstance(r, dict) for r in rows):
            continue
        rows = [r for r in rows if not r.get("摘录")]
        pinned = {i for i, row in enumerate(rows) if row.get("本轮")}
        optional = [i for i in range(len(rows)) if i not in pinned]
        if not optional:
            continue
        limit = min(24, len(optional) // 3)
        if limit:
            recent = optional[-((limit + 1) // 2):]
            ranked = older_matches((rows[i].get("内容", "") for i in optional), len(optional), question[:256], limit)
            by_priority = dict.fromkeys([*recent, *(optional[j] for j in ranked), *reversed(optional)])
            pinned.update(list(by_priority)[:limit])
        kept = [rows[i] for i in sorted(pinned)]
        payload[field] = kept
        coverage = payload.get("群记录范围")
        if isinstance(coverage, dict):
            coverage.pop("_cache_key", None)
            coverage["本轮提供条数"] = len(kept)
            coverage["本轮最早"] = min((r["时间"] for r in kept if r.get("时间")), default=None)
            coverage["本轮读取方式"] = "超限后精简"
        return json.dumps(payload, ensure_ascii=False)
    return None


def brief_message(text):
    caption, note, _ = text.partition("[图片笔记]")
    text = " ".join(caption.split()) + ("[图]" if note else "")
    return text if len(text) <= 48 else text[:32] + "…" + text[-16:]


def context_rows(recent, older, known_names=None, batch_start=None, annotations=None, middle=()):
    """Pick history within a UTF-8 budget, then return it in chronological order."""
    selected = {}
    def take(rows, budget):
        for seq, stamp, sender, line in rows:
            if seq in selected:
                continue
            # Include an allowance for the per-message speaker and timestamp fields.
            cost = len(line.encode("utf-8")) + 100
            if annotations and seq in annotations:
                cost += len(json.dumps(annotations[seq], ensure_ascii=False).encode("utf-8"))
            if cost <= budget:
                selected[seq] = stamp, sender, line
                budget -= cost
            if budget < 100:
                break
    take(older, 10_000)
    retrieved = set(selected)
    take(reversed(recent), RECENT_BYTES)
    annotations = dict(annotations or {})
    for seq, stamp, sender, body in middle:
        if seq in selected:
            continue
        text = brief_message(body)
        if text:
            selected[seq] = stamp, sender, text
            retrieved.add(seq)
            annotations[seq] = {"摘录": True}
    return render_rows(((i, *selected[i]) for i in sorted(selected)), known_names, batch_start, retrieved, annotations)


def render_rows(rows, known_names, batch_start, retrieved=(), annotations=None):
    names = dict(known_names or {})
    anonymous = 0
    result = []
    for i, stamp, sender, text in rows:
        if isinstance(sender, str) and sender.startswith("qq-card:"):
            names.setdefault(sender, sender.removeprefix("qq-card:"))
        if sender is not None and sender not in names:
            anonymous += 1
            names[sender] = f"群友{anonymous}"
        name = "机器人" if sender is None else names[sender]
        result.append({"时间": time.strftime("%Y-%m-%d %H:%M", time.localtime(stamp)),
                       "发言人": name, "内容": text})
        if annotations and i in annotations:
            result[-1].update(annotations[i])
        if i in retrieved:
            result[-1]["历史片段"] = True
        if batch_start is not None and i >= batch_start:
            result[-1]["本轮"] = True
    return result
