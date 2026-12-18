import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import bridge
import deepseek_chat as ds
from message_context import TurnContext
import requests
from unittest.mock import MagicMock


def response(status=200, error=None, events=()):
    r = MagicMock(status_code=status)
    r.__enter__.return_value = r
    r.json.return_value = {"error": error}
    if status >= 400:
        r.raise_for_status.side_effect = requests.HTTPError(response=r)
    r.iter_lines.return_value = [b"data: " + json.dumps(e).encode() for e in events]
    return r


class DeepSeekTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = bridge.HistoryStore(Path(tmp.name) / "history.sqlite3")
        self.bot = bot = bridge.GroupBot(db)
        bot.model = ds.MODEL
        bot.send = Mock()
        bot.schedule = Mock()
        bot.neon = Mock()
        self.group = bot.groups['g'] = bridge.Conversation()
        self.turn = TurnContext("g", "msg", sender="u", content="来一局吗", arrived=time.monotonic())
        self.seq = db.record("g", "msg", "u", self.turn.content, False)
        self.post = self.enterContext(patch("bridge.requests.post"))
        self.token = self.enterContext(patch("bridge.access_token", side_effect=AssertionError))
        self.key = self.enterContext(patch("deepseek_chat.api_key", return_value="fixture"))
        self.enterContext(patch("bridge.read", return_value={}))

    @staticmethod
    def stream(text):
        return response(events=[{"type":"response.output_text.delta","delta":text},
                                {"type":"response.completed","response":{"usage":{"input_tokens":42}}}])

    def consider(self):
        with self.bot.lock:
            now = time.monotonic()
            self.bot._queue_ambient(self.group, self.turn, self.seq, True, now, "u", now)
            turn, rev, _, seq = self.group.pending
            self.group.pending = None
        self.bot.consider(self.group, turn, rev, now, seq, seq)
        self.assertFalse(self.bot.neon.mock_calls)
        self.token.assert_not_called()

    def test_single_pass(self):
        self.post.return_value = self.stream('{"reply":"上号"}')
        self.consider()
        self.post.assert_called_once()
        call = self.post.call_args
        self.assertEqual(call.args[0], "https://api.deepseek.com/responses")
        self.assertFalse(call.kwargs["allow_redirects"])
        body = call.kwargs["json"]
        self.assertEqual(body["model"], "deepseek-flash")
        self.assertEqual(body["reasoning"]["effort"], "max")
        self.assertEqual(body["text"]["format"]["type"], "json_object")
        self.assertNotIn("store", body)
        self.assertNotIn("tools", body)
        self.assertIn('{"reply":null}', body["instructions"])
        self.assertEqual(self.bot.send.call_args.args[1], "上号")

    def test_silence(self):
        self.post.return_value = self.stream('{"reply":null}')
        self.consider()
        self.post.assert_called_once()
        self.bot.send.assert_not_called()

    def test_failure_stays_on_provider(self):
        self.post.return_value = response(401, {"code":"auth_error"})
        self.consider()
        self.post.assert_called_once()
        self.bot.send.assert_not_called()

    def test_vision_no_neon(self):
        image = {"type":"input_image", "image_url":"data:image/png;base64,fixture"}
        self.post.return_value = self.stream("群友发图")
        self.assertEqual(self.bot._vision_note("g", [image]), "群友发图")
        self.assertFalse(self.bot.neon.mock_calls)
        self.assertEqual(self.post.call_args.kwargs["json"]["input"][0]["content"], [image])
        self.assertEqual(self.post.call_args.kwargs["json"]["reasoning"]["effort"], "max")

    def test_direct_tools(self):
        self.post.return_value = self.stream("收到")
        self.assertEqual(bridge.answer("帮忙", ds.MODEL, allow_history=True, allow_drawing=True), "收到")
        body = self.post.call_args.kwargs["json"]
        self.assertEqual(body["reasoning"]["effort"], "max")
        self.assertEqual({t["type"] for t in body["tools"]}, {"deepseek_web_search","function"})
        self.assertNotIn("text", body)

    def test_deepseek_effort_by_task(self):
        for task, expected in ((bridge.DIRECT,"max"), (bridge.WRITE_TURN,"max"),
                               (bridge.REVIEW,"none"), (bridge.STOP_REVIEW,"none"),
                               (bridge.PICK_IMAGE,"none"), (bridge.file_reply.INSTRUCTIONS,"none")):
            with self.subTest(task=task[:18], expected=expected):
                self.post.return_value = self.stream('{"reply":"ok"}')
                bridge.answer("测试", ds.MODEL, task)
                self.assertEqual(self.post.call_args.kwargs["json"]["reasoning"]["effort"], expected)

    def test_required_search_not_faked(self):
        self.post.side_effect = [self.stream("未核实"), self.stream("未核实")]
        self.assertEqual(bridge.answer("天气", ds.MODEL, require_search=True), bridge.SEARCH_UNAVAILABLE)
        self.assertEqual(self.post.call_count,2)
        for c in self.post.call_args_list:
            self.assertEqual(c.kwargs["json"]["tools"], [{"type":"deepseek_web_search"}])

    def test_original_provider_keeps_separate_credentials(self):
        self.token.side_effect = None
        self.token.return_value = "openai-fixture"
        self.post.return_value = self.stream("ok")
        bridge.answer("测试", bridge.CHAT_MODEL)
        self.key.assert_not_called()
        self.assertEqual(self.post.call_args.args[0],bridge.API + "/responses")
        self.assertEqual(self.post.call_args.kwargs["headers"]["Authorization"], "Bearer openai-fixture")
