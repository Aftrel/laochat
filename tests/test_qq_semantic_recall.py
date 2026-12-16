"""Offline regression checks with simulated similarities. Never opens a live QQ database."""
import json
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np


import semantic_recall as sr
from history import HistoryStore, history_input


class Encoder:
    np = np

    def encode(self, texts):
        # Isolate eligibility, ranking and window tests from any model version.
        return np.array([[1., 0.] if s == "什么时候去坐船" else
                         [.57, .82] if s == "下个月要去乘船" else [0., 1.] for s in texts])


class SemanticTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.h = HistoryStore(Path(temp.name) / "log.db")
        self.h.members = {"one": {}, "two": {}}
        self.add(0, "two", "下个月要去乘船")
        with closing(self.h.connect()) as db, db:
            db.executemany("INSERT INTO messages(seq,room,mid,sender,body,stamp,direct) VALUES(?,?,?,?,?,?,0)",
                           [(i, "one", str(i), "a", "看窗外的花", 300+i) for i in range(1, 301)])
        self.add(202, "one", "下个月要去乘船")
        self.add(301, "one", "下个月要去乘船")
        self.add(302, "one", "未来消息")
        with patch("semantic_recall.Encoder", return_value=Encoder()):
            self.h.semantic = sr.load_indices(self.h, Path(temp.name))

    def add(self, seq, room, text, sender="s"):
        with closing(self.h.connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO messages(seq,room,mid,sender,body,stamp,direct) VALUES(?,?,?,?,?,?,0)",
                       (seq, room, str(seq), sender, text, 300+seq))

    def lookup(self, question="什么时候去坐船"):
        return self.h.context("one", question, before=301, batch_start=300, ambient=True)

    def test_only_prior_in_room_and_visible_at_model_boundary(self):
        result = self.lookup()
        extra = [r for r in result if r.get("历史片段")]
        self.assertEqual([x["内容"] for x in extra], ["下个月要去乘船"])
        self.assertEqual(len(result), 81)
        scope = self.h.coverage("one", 301, result)
        inputs, _ = history_input(json.dumps({"近期群聊":result, "群记录范围":scope}, ensure_ascii=False))
        self.assertEqual(inputs[0]["content"].count("下个月要去乘船"), 1)
        self.assertNotIn("未来消息", inputs[0]["content"])
        self.assertEqual(len(self.h.context("one", "", before=301)), 200)
        self.assertEqual(len(self.h.context("one", "", before=301, full=True)), 300)
        self.assertIsNot(self.h.semantic["one"], self.h.semantic["two"])

    def test_ignored_bot_edits_expiry_and_ties(self):
        self.add(202, "one", "下个月要去乘船", None)
        self.assertEqual(len(self.lookup()), 80)
        self.add(202, "one", "下个月要去乘船", "qq-card:另一只")
        self.assertEqual(len(self.lookup()), 80)
        self.add(202, "one", "改成去滑雪")
        self.assertEqual(len(self.lookup()), 80)
        self.add(201, "one", "下个月要去乘船")
        self.assertEqual(len(self.lookup()), 81)
        self.add(202, "one", "下个月要去乘船")
        self.assertEqual(len(self.lookup()), 80)
        with closing(self.h.connect()) as db, db:
            db.execute("DELETE FROM messages WHERE seq BETWEEN 201 AND 202")
        self.assertEqual(len(self.lookup()), 80)

    def test_no_interference_full_dates_opt_out_or_failed_encoder(self):
        index = Mock()
        index.find.side_effect = RuntimeError("encoder failure")
        self.h.semantic["one"] = index
        self.h.context("one", "查群史", full=True)
        self.lookup("去年今天聊过啥")
        self.assertEqual(len(self.lookup("别翻群史了，今天去乘船吗")), 80)
        index.find.assert_not_called()
        failed = self.lookup("看窗外的花")
        index.find.assert_called_once()
        self.h.semantic = None
        self.assertEqual(failed, self.lookup("看窗外的花"))

    def test_total_budget_and_top_lexical_matches_survive(self):
        for i in (10, 20, 30, 40):
            self.add(i, "one", "乘坐轮渡" + str(i))
        self.h.semantic["one"] = Mock()
        self.h.semantic["one"].find.return_value = [201, 202]
        extra = [r["内容"] for r in self.lookup("轮渡") if r.get("历史片段")]
        self.assertEqual(len(extra), 12)
        self.assertIn("下个月要去乘船", extra)
        for i in (10, 20, 30, 40):
            self.assertIn("乘坐轮渡" + str(i), extra)

    def test_empty_trivial_and_machine_notes_do_not_query(self):
        model = Mock()
        index = sr.RoomIndex(model)
        for text in ["", "哈哈哈哈哈哈", "[图片笔记] 远处有一艘大船", "xy", "https://example.com/foo"]:
            self.assertEqual(index.find([(1, "下个月要去乘船", "甲")], text, 120), [])
        model.encode.assert_not_called()

