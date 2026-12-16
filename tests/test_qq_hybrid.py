"""Offline tests for ambient snippets, including the exact outgoing text."""
import json
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch


import bridge
from history import HistoryStore, shorter_request


class HybridTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.store = HistoryStore(Path(root.name) / "history.sqlite3")
        self.store.members = {"a": {"profiles": {}, "speakers": {"u": "甲", "v": "乙"}}}
        self.long = "头" * 32 + "水獭假期计划" + "尾" * 16
        special = {2: "古代原文", 101: self.long, 102: "看这[图片笔记] 不应带入笔记",
                   103: "见面", 104: "见面", 221: "新" * 70, 300: "好", 301: "未来发言"}
        with closing(self.store.connect()) as db, db:
            db.executemany("INSERT INTO messages(seq,room,mid,stamp,sender,body,direct) VALUES(?,?,?,?,?,?,?)",
                           [(2*i, "a", str(i), 100000 + i, "u" if i % 2 else "v",
                             special.get(i, f"常规{i}"), 0) for i in range(1, 302)] +
                           [(399, "b", "other", 100200, "v", "其他群的私聊", 0)])

    def lookup(self, q="好", start=600):
        return self.store.context("a", q, before=601, batch_start=start,
                                  ambient=True, include_excerpts=True)

    def test_wire_format_and_real_route(self):
        bot = bridge.GroupBot(self.store)
        bot.model, bot.send, bot.schedule = bridge.CHAT_MODEL, Mock(), Mock()
        group = bridge.Conversation()
        bot.groups["a"] = group
        msg = {"id":"300", "group_openid":"a", "author":{"id":"v"}, "content":"好",
               "_arrived":time.monotonic()}
        with patch("bridge.read", return_value=True), patch("bridge.access_token", return_value="test"), \
             patch("bridge.request_answer", return_value='{"reply":null}') as req:
            bot.consider(group, msg, group.revision, time.monotonic(), 600, 600)
        bot.send.assert_not_called()
        text = req.call_args.args[0]["input"][0]["content"]
        for s in ("未来发言", "其他群的私聊", "不应带入笔记", "古代原文", "水獭假期计划"):
            self.assertNotIn(s, text)
        payload = json.loads(text)
        names, days = payload["稍早的群聊摘录"]
        items = [(names[i], line) for date, *times in days for clock, *pairs in times
                 for i, line in zip(pairs[::2], pairs[1::2])]
        self.assertEqual(len(items), 120)
        self.assertEqual(items[:4], [("甲", "头"*32+"…"+"尾"*16), ("乙","看这[图]"),
                                     ("甲","见面"), ("乙","见面")])
        recent = [x for date, lines in payload["近期群聊"] for x in lines]
        self.assertEqual(len(recent), 80)
        self.assertEqual(recent[0][2], "新"*70)
        self.assertTrue(recent[-1][3]["本轮"])
        self.assertEqual(payload["群记录范围"]["本轮提供条数"], 200)

    def test_full_hits_override_clips_and_allow_far_recall(self):
        rows = self.lookup("水獭假期计划和古代原文")
        self.assertEqual(sum(self.long == r["内容"] for r in rows), 1)
        self.assertFalse(any(r["内容"].startswith("头") and r.get("摘录") for r in rows))
        self.assertTrue(any(r["内容"] == "古代原文" for r in rows))

    def test_skip_direct_burst_and_full(self):
        self.assertEqual(len(self.lookup("不用翻群史了")), 80)
        burst = self.lookup(start=422)
        self.assertEqual(sum(bool(x.get("本轮")) for x in burst), 90)
        self.assertEqual(sum(bool(x.get("摘录")) for x in burst), 110)
        for full, expected in [(False,200),(True,300)]:
            rows = self.store.context("a", "", before=601, full=full)
            self.assertEqual(len(rows),expected)
            self.assertFalse(any(x.get("摘录") for x in rows))
            self.assertIn(self.long,[x["内容"] for x in rows])

    def test_shortening_keeps_current_turn_without_excerpts(self):
        rows = self.lookup()
        raw = json.dumps({"近期群聊":rows,"群记录范围":self.store.coverage("a",601,rows)},ensure_ascii=False)
        retry = json.loads(shorter_request(raw))
        self.assertFalse(any(r.get("摘录") for r in retry["近期群聊"]))
        self.assertEqual(retry["近期群聊"][-1]["内容"], "好")
        self.assertEqual(retry["群记录范围"]["本轮提供条数"], len(retry["近期群聊"]))

