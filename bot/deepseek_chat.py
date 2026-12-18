"""DeepSeek Flash via the official Responses endpoint. No CLI or catalog server."""
import os
from pathlib import Path

import win32crypt

MODEL = "deepseek-flash"
ENDPOINT = "https://api.deepseek.com/responses"
KEY_FILE = Path(os.environ["LOCALAPPDATA"]) / "Codex-DeepSeek-Flash-Local" / "token.dpapi"


def api_key():
    # CogSeek uses the current Windows user's ConvertFrom-SecureString format.
    encrypted = bytes.fromhex(KEY_FILE.read_text(encoding="utf-8-sig").strip())
    key = win32crypt.CryptUnprotectData(encrypted, None, None, None, 0)[1].decode("utf-16-le")
    if not key.startswith("sk-") or not key.isascii() or not key.isprintable() or " " in key:
        raise ValueError("DeepSeek 密钥格式错误")
    return key


def payload(body):
    # Do not modify the original: the caller verifies compulsory searches and
    # may repeat a request with shortened input or only the search tool enabled.
    data = {k: v for k, v in body.items() if k not in (
        "store", "include", "context_management", "prompt_cache_key")}
    tools = body.get("tools", ())
    if tools:
        data["tools"] = [{"type": "deepseek_web_search"} if t["type"] == "web_search"
                         else t for t in tools]
    if data.get("tool_choice") == "required":
        data.pop("tool_choice")
        data["instructions"] += "\n先用 deepseek_web_search 查询公开资料，仅根据检索结果作答。"
    return data
