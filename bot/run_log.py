"""Local UTF-8 runtime records. A single writer owns the on-disk message ring."""
import hashlib
import json
import logging.handlers
import os
import queue
import threading
import time
import traceback
import uuid
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime


_current = ContextVar("qq_log_message", default=None)


def error_fields(exc):
    # Exception strings and request objects can contain credentials or signed URLs.
    frames = traceback.extract_tb(exc.__traceback__)
    details = {"error": type(exc).__name__,
               "stack": [f"{os.path.basename(f.filename)}:{f.lineno} {f.name}" for f in frames]}
    response = getattr(exc, "response", None)
    if response is not None:
        details["http_status"] = response.status_code
        try:
            code = response.json().get("code")
            if type(code) is int:
                details["qq_code"] = code
        except (ValueError, AttributeError):
            pass
    return details


@contextmanager
def message_scope(log, room, mid):
    token = _current.set((log, room, mid) if log else None)
    try:
        yield
    finally:
        _current.reset(token)


def log_event(action, **fields):
    target = _current.get()
    if target:
        log, room, mid = target
        log.event(room, mid, action, **fields)


@contextmanager
def model_call(model, task, **fields):
    started = time.monotonic()
    metrics = dict(fields, model=model, task=task, call_id=uuid.uuid4().hex[:16])
    log_event("模型请求开始", **metrics)
    try:
        yield metrics
    except Exception as exc:
        metrics.update(error_fields(exc), result="失败")
        raise
    else:
        metrics["result"] = "完成"
    finally:
        log_event("模型调用", ms=round((time.monotonic()-started)*1000), **metrics)


def add_usage(metrics, usage):
    if isinstance(usage, dict):
        for key in ("input_tokens", "output_tokens"):
            if type(usage.get(key)) is int:
                metrics[key] = usage[key]
        for group, key in (("input_tokens_details", "cached_tokens"), ("output_tokens_details", "reasoning_tokens")):
            details = usage.get(group)
            value = details.get(key) if isinstance(details, dict) else None
            if type(value) is int:
                metrics[key] = value


class RoomLog:
    """Keep an index of message IDs in RAM. Rewrite only the touched small shards."""
    def __init__(self, folder, limit, block):
        self.folder, self.limit, self.block = folder, limit, block
        folder.mkdir(parents=True, exist_ok=True)
        existing = []
        for path in folder.glob("*.jsonl"):
            with path.open(encoding="utf-8") as src:
                for line in src:
                    row = json.loads(line)
                    existing.append((row["seq"], row["id"]))
        self.index = OrderedDict((mid, seq) for seq, mid in sorted(existing))
        self.next_seq = max((seq for seq, _ in existing), default=-1) + 1

    def write(self, events):
        blocks = {}
        for mid, entry in events:
            seq = self.index.get(mid)
            if seq is None:
                if entry["event"] != "收到":
                    continue  # A very late completion cannot resurrect an evicted message.
                if len(self.index) == self.limit:
                    self.index.popitem(last=False)
                seq = self.next_seq
                self.next_seq += 1
                self.index[mid] = seq
            slot = seq % self.limit
            path = self.folder / f"{slot // self.block:03d}.jsonl"
            if path not in blocks:
                rows = {}
                if path.exists():
                    with path.open(encoding="utf-8") as src:
                        for line in src:
                            row = json.loads(line)
                            rows[row["seq"] % self.limit] = row
                blocks[path] = rows
            rows = blocks[path]
            if slot not in rows or rows[slot]["seq"] != seq:
                rows[slot] = {"seq": seq, "id": mid, "events": []}
            row = rows[slot]
            if entry["event"] == "收到":
                for key in ("group_id", "room_name", "sender", "sender_id", "text"):
                    value = entry.pop(key)
                    if value or key not in row:
                        row[key] = value
            row["events"].append(entry)
        for path, rows in blocks.items():
            tmp = path.with_suffix(".tmp")
            with tmp.open("w", encoding="utf-8", newline="\n") as out:
                for row in sorted(rows.values(), key=lambda r: r["seq"]):
                    out.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
            os.replace(tmp, path)


class RunLog:
    def __init__(self, folder, *, limit=10_000, block=100):
        self.folder, self.limit, self.block = folder, limit, block
        self.queue = queue.Queue(maxsize=8192)
        self.dropped = 0
        self.last_error = ""
        self.rooms = {}
        self.thread = threading.Thread(target=self._run, name="qq-log-writer", daemon=True)
        self.thread.start()

    def event(self, room, mid, action, **fields):
        entry = dict(time=datetime.now().astimezone().isoformat(timespec="milliseconds"),
                     pid=os.getpid(), event=action, **fields)
        try:
            self.queue.put_nowait((room, mid, entry))
        except queue.Full:
            self.dropped += 1

    def received(self, room, mid, name, sender, sender_id, text, kind):
        self.event(room, mid, "收到", room_name=name, sender=sender, sender_id=sender_id,
                   text=text, source=kind, group_id=room)

    def service(self, action, **fields):
        self.event(None, None, action, **fields)

    def close(self):
        self.queue.put(None)
        self.thread.join()

    def _run(self):
        handler = None
        try:
            while True:
                first = self.queue.get()
                if first is None:
                    return
                batch = [first]
                stop = False
                while len(batch) < 256:
                    try:
                        item = self.queue.get_nowait()
                    except queue.Empty:
                        break
                    if item is None:
                        stop = True
                        break
                    batch.append(item)
                grouped = {}
                for room, mid, entry in batch:
                    grouped.setdefault(room, []).append((mid, entry))
                for room, events in grouped.items():
                    try:
                        if room is None:
                            if handler is None:
                                self.folder.mkdir(parents=True, exist_ok=True)
                                handler = logging.handlers.RotatingFileHandler(
                                    self.folder/"gateway.log", maxBytes=512*1024, backupCount=2, encoding="utf-8")
                            for _, event in events:
                                line = json.dumps(event, ensure_ascii=False)
                                handler.emit(logging.LogRecord("gateway", logging.INFO, "", 0, line, (), None))
                        else:
                            if room not in self.rooms:
                                slug = hashlib.sha256(room.encode()).hexdigest()[:24]
                                self.rooms[room] = RoomLog(self.folder/slug, self.limit, self.block)
                            self.rooms[room].write(events)
                    except Exception as exc:
                        self.rooms.pop(room, None)  # Rebuild from committed files on the next batch.
                        self.last_error = type(exc).__name__
                        self.dropped += len(events)
                if stop:
                    return
        finally:
            if handler:
                handler.close()
