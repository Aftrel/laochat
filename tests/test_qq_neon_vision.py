import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import bridge
import neon_gate
import neon_vision
from neon_vision import describe as describe_real
from image_refs import Picture
from message_context import TurnContext
import io
from PIL import Image


def sample(color):
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color).save(buf, "PNG")
    return buf.getvalue()


class NeonVision(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.store = bridge.HistoryStore(root / 'history.sqlite3')
        self.store.members = {"g":{"profiles":{}, "speakers":{"u":"甲"},
                                  "neon_enabled":True}}
        (root / "peer-rooms.json").write_text(json.dumps({"pairs":[{"laochat":"g","hakimi":"h"}]}))
        self.bot = b = bridge.GroupBot(self.store)
        b.model = bridge.CHAT_MODEL
        b.send = Mock()
        b.schedule = Mock()
        self.group = b.groups["g"] = bridge.Conversation()
        self.seq = self.store.record("g", "m", "u", "[图片]", False)
        self.enterContext(patch("bridge.download", side_effect=lambda u: sample(u)))
        self.enterContext(patch("bridge.read", return_value=True))
        self.astra = self.enterContext(patch("bridge.answer", return_value='{"reply":"好"}'))
        self.note = self.enterContext(patch("neon_vision.describe", return_value="一张红色图"))
        self.decision = self.enterContext(patch("neon_gate.decide", return_value=(False,{})))

    def see(self, colors=("red",)):
        self.bot.see("g","m",self.seq, "", [("图片",c) for c in colors], set(colors), False)

    def consider(self):
        turn = TurnContext("g","m",sender="u",has_image=True,arrived=time.monotonic(),
                           reply_pictures=(("本条附图",Picture("red","m",1)),))
        self.bot.consider(self.group,turn,0,time.monotonic(),self.seq,self.seq)

    def test_silent_no_astra(self):
        self.see()
        self.consider()
        self.note.assert_called_once()
        self.assertIn("一张红色图",self.decision.call_args.args[0])
        self.assertEqual(list(self.bot.stickers.candidates("g","",[],direct=False).values()),["一张红色图"])
        self.astra.assert_not_called()
        self.bot.send.assert_not_called()

    def test_reply_still_sees_image(self):
        self.see()
        self.decision.return_value=True,{}
        self.consider()
        self.astra.assert_called_once()
        self.assertEqual(self.astra.call_args.args[2],bridge.WRITE_TURN)
        frames = self.astra.call_args.kwargs["reply_images"]
        self.assertEqual(frames[-1]["image_url"],bridge.image_parts(sample("red"),"x")[-1]["image_url"])
        self.bot.send.assert_called_once()

    def test_multi_sticker_index(self):
        self.see(("red","blue"))
        self.assertEqual(self.note.call_count,3)
        self.assertEqual(len(self.bot.stickers.candidates("g","",[],direct=False)),2)
        self.astra.assert_not_called()

    def test_failure_does_not_buy_another_note(self):
        self.note.side_effect = TimeoutError()
        self.see()
        self.astra.assert_not_called()
        self.assertIn("未能识别",self.store.message_body("g","m"))
        self.assertEqual(self.bot.originals.get("g","red"),sample("red"))

    def test_unpaired(self):
        self.bot._vision_note("other", [])
        self.note.assert_not_called()
        self.astra.assert_called_once()

    def test_cli_images_read_and_cleanup(self):
        frames = bridge.image_parts(sample("red"),"x")
        saved = []
        def cli(text,cwd,settings,timeout):
            saved.append(Path(cwd))
            frame = Path(cwd)/"frame01.jpg"
            self.assertTrue(frame.is_file())
            self.assertNotIn("read_file(*)",settings["permissions"]["deny"])
            self.assertFalse(settings["allowNonWorkspaceAccess"])
            events = [{"event":"init","init":{"model":neon_gate.MODEL}},
                      {"event":"step_update","step_update":{"step_type":"tool","tool_name":"read_file",
                        "state":"DONE","tool_info":{"parameters":{"Path":str(frame)}}}},
                      {"event":"result","result":{"status":"SUCCESS","response":"[frame01.jpg](file:///tmp/frame01.jpg) 红色"}}]
            return "\n".join(json.dumps(e) for e in events)
        with patch("neon_vision.run_cli",side_effect=cli):
            self.assertEqual(describe_real(frames,"test"),"红色")
        self.assertFalse(saved[0].exists())
        self.assertIn("read_file(*)",neon_gate.SETTINGS["permissions"]["deny"])
        with self.assertRaises(ValueError):
            neon_gate.read_result(json.dumps({"event":"result","result":{"status":"SUCCESS","response":"foo"}}),
                                  [Path("missing.jpg")])
