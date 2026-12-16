"""Install the optional BGE assets once. The bot never downloads them at runtime."""
import hashlib
import os
from pathlib import Path

import requests

from semantic_recall import FILES, REVISION, model_dir


if __name__ == "__main__":
    folder = model_dir(Path(os.environ["LOCALAPPDATA"]) / "QQGroupChatBot")
    folder.mkdir(parents=True, exist_ok=True)
    for name, expected in FILES.items():
        dest = folder / Path(name).name
        if not dest.is_file() or hashlib.sha256(dest.read_bytes()).hexdigest() != expected:
            response = requests.get(f"https://huggingface.co/Xenova/bge-small-zh-v1.5/resolve/{REVISION}/{name}",
                                    timeout=(10, 90))
            response.raise_for_status()
            if hashlib.sha256(response.content).hexdigest() != expected:
                raise ValueError(f"{name} SHA-256 不匹配")
            temp = dest.with_suffix(".tmp")
            temp.write_bytes(response.content)
            temp.replace(dest)
        print(dest.name, "SHA-256 OK")
