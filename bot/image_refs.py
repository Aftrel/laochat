import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass

from qq_quotes import parse_reference
from visuals import MAX_IMAGES

FOLLOWUP_SECONDS = 300
FOLLOWUP_MESSAGES = 6


@dataclass(frozen=True)
class Picture:
    key: str
    mid: str
    position: int
    uploaded: bool = False


class RecentPictures:
    """Lightweight references for a single group. Ordered before dispatch to the model."""
    def __init__(self):
        self.messages = deque(maxlen=32)
        self.quotes = deque(maxlen=32)
        self.answers = deque(maxlen=32)
        self.focus = ()
        self.focus_since = 0
        self.followups = OrderedDict()

    def remember(self, mid, index, pictures):
        self.messages.append((time.monotonic(), mid, index, pictures))
        if pictures and pictures[0].uploaded:
            self._focus(pictures)

    def _focus(self, pictures):
        self.focus = tuple(pictures)[:MAX_IMAGES]
        self.focus_since = time.monotonic()
        self.followups.clear()

    def remember_answer(self, mid, index, pictures):
        # A QQ reply to the bot's explanation can refer back to the same image.
        # Keep it separate from real attachments so a text answer isn't an edit input.
        if pictures:
            self.answers.append((time.monotonic(), mid, index, pictures))

    def for_reply(self, msg, candidates, *, has_files=False):
        """Pin the pictures before dispatch. Ordinary comments never extend the window."""
        mid = msg["id"]
        ref = parse_reference(msg)
        bound = [(label, pic) for label, pic in candidates if label != "本群近期图片"]
        quoted = bool(ref.message_id or ref.group_index or ref.preview is not None
                      or any(label == "引用的图" for label, _ in bound))
        age = time.monotonic() - self.focus_since
        if age > FOLLOWUP_SECONDS:
            self._focus(())
        if bound:
            # Several consecutive uploads often form a comparison. A quote overrides proximity.
            if not quoted and age <= 30 and not self.followups:
                keys = {pic.key for _, pic in bound}
                bound.extend(("同批前图", pic) for pic in self.focus if pic.key not in keys)
            self._focus([pic for _, pic in bound])
            return tuple(bound[:MAX_IMAGES])
        if quoted:
            for stamp, answer_id, index, pictures in reversed(self.answers):
                if time.monotonic() - stamp > 7200:
                    break
                if (ref.message_id and ref.message_id == answer_id) or (ref.group_index and ref.group_index == index):
                    self._focus([pic for _, pic in pictures])
                    return tuple(("引用回复关联图", pic) for pic in self.focus)
            # Only inherit a text reply's pictures if we actually saw that reply in this window.
            if ref.message_id not in self.followups and not (
                    ref.group_index and ref.group_index in self.followups.values()):
                self._focus(())
                return ()
        if not self.focus:
            return ()
        self.followups[mid] = ref.own_index
        if len(self.followups) > FOLLOWUP_MESSAGES or has_files:
            self._focus(())
            return ()
        return tuple(("前文关联图", pic) for pic in self.focus)

    def candidates(self, msg, pictures):
        now = time.monotonic()
        while self.messages and now - self.messages[0][0] > 7200:
            self.messages.popleft()
        while self.quotes and now - self.quotes[0][0] > 7200:
            self.quotes.popleft()
        mid = msg["id"]
        ref = parse_reference(msg)
        index, quoted = ref.own_index, ref.message_id or ref.group_index
        current = tuple(Picture(url, mid, i) for i, (tag, url) in enumerate(pictures, 1) if tag == "本条消息")
        previous = next((items for _, key, _, items in reversed(self.messages) if key == mid), ())
        if current and current != previous:
            self.remember(mid, index, current)
        current = current or previous
        cited = next((items for _, key, _, items in reversed(self.messages)
                      if ref.message_id and key == ref.message_id), ())
        if not cited and ref.group_index:
            cited = next((items for _, _, idx, items in reversed(self.messages)
                          if idx == ref.group_index), ())
        embedded = [url for tag, url in pictures if tag != "本条消息"]
        if embedded:
            cited = tuple(Picture(url, cited[i].mid if i < len(cited) else mid, i+1)
                          for i, url in enumerate(embedded))
        # Ordinary and @ deliveries of the same message can carry different quote metadata.
        old_quote = next(((key, items) for _, event_id, key, items in reversed(self.quotes)
                          if event_id == mid), None)
        if old_quote:
            quoted = quoted or old_quote[0]
            cited = cited or old_quote[1]
        if (quoted or cited) and (quoted, cited) != old_quote:
            self.quotes.append((now, mid, quoted, cited))
        ordered = {}
        for tag, items in (("本条附图", current), ("引用的图", cited)):
            for pic in items:
                ordered.setdefault(pic.key, (tag, pic))
        if quoted and not cited:
            # A missing quoted original must never be replaced by some other recent picture.
            return tuple(ordered.values())
        recent = [pic for _, _, _, items in self.messages for pic in items if pic.key not in ordered]
        available = max(0, 32 - len(ordered))
        if available:
            for pic in recent[-available:]:
                ordered.setdefault(pic.key, ("本群近期图片", pic))
        return tuple(ordered.values())


class OriginalBytes:
    """Keep bounded original bytes in RAM. Include the room in each lookup."""
    def __init__(self, limit=64 * 1024 * 1024):
        self.limit = limit
        self.size = 0
        self.items = OrderedDict()
        self.lock = threading.Lock()

    def put(self, room, key, data):
        data = bytes(data)
        if len(data) > self.limit:
            return
        with self.lock:
            old = self.items.pop((room, key), b"")
            self.size += len(data) - len(old)
            self.items[room, key] = data
            while self.size > self.limit or len(self.items) > 256:
                _, removed = self.items.popitem(last=False)
                self.size -= len(removed)

    def get(self, room, key):
        with self.lock:
            data = self.items.get((room, key))
            if data is not None:
                self.items.move_to_end((room, key))
            return data
