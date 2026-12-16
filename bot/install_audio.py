"""Install the pinned YAMNet ONNX export into the bot's own local data directory."""
from hashlib import sha256
from pathlib import Path
import os

import requests

ROOT = Path(os.environ["LOCALAPPDATA"]) / "QQGroupChatBot" / "yamnet"
URL = "https://huggingface.co/audiomagic/yamnet-onnx/resolve/f25b741c2f0bdc6d7e6db24b5fddda23347dbafd/"
MODEL_SHA = "d3835ffbbd4a1bb3e777f0ca217b5007907f5171dd5d17c4236b95b2af8f908e"

if __name__ == "__main__":
    ROOT.mkdir(parents=True, exist_ok=True)
    for name in ("LICENSE", "README.md", "yamnet_class_map.csv", "yamnet.onnx"):
        resp = requests.get(URL + name, timeout=(10, 60))
        resp.raise_for_status()
        if name == "yamnet.onnx" and sha256(resp.content).hexdigest() != MODEL_SHA:
            raise ValueError("YAMNet checksum mismatch")
        (ROOT / name).write_bytes(resp.content)
        print(name, len(resp.content))
