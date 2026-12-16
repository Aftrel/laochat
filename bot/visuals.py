import base64
import io
import json
import re
import time
from urllib.parse import urljoin, urlsplit

import requests
from PIL import Image, ImageOps

from qq_quotes import message_indices

MAX_IMAGES = 4
MAX_BYTES = 12 * 1024 * 1024
CDNS = ("qpic.cn", "qlogo.cn", "gtimg.cn", "gtimg.com", "multimedia.nt.qq.com.cn",
        "multimedia.nt.qq.com", "gchatpic_new.qq.com", "grouppro.grouppro.qq.com")
FACE = re.compile(r'<faceType=\d+,faceId="([^"]*)",ext="([^"]*)">')
OLD_FACE = re.compile(r"\[<face,id=(\d+)/?>\]")
LEGACY = {"9": "流泪", "53": "蛋糕", "60": "咖啡", "63": "玫瑰", "66": "爱心", "89": "西瓜"}

# QQ group text messages accept Unicode. These are visual equivalents, not QQ IDs.
FACE_EMOJI = {
    "捂脸": "🤦", "笑哭": "😂", "破涕为笑": "😂", "狂笑": "🤣", "太好笑": "🤣",
    "狗狗笑哭": "😂", "呲牙": "😁", "龇牙": "😁", "偷笑": "🤭", "调皮": "😜",
    "惊恐": "😱", "惊吓": "😨", "惊讶": "😮", "糗大了": "😳", "尴尬": "😅",
    "你懂的": "😉", "舔屏": "😋", "可爱": "🥰", "坚强": "🥹", "纠结": "😣",
    "无奈": "🤷", "比爱心": "🫶", "比心": "🫶", "爱心": "❤️", "流泪": "😢",
    "大哭": "😭", "微笑": "🙂", "坏笑": "😏", "发呆": "😶",
    "大笑": "😆", "得意": "😎", "旺柴": "🐶", "狗头": "🐶", "doge": "🐶",
    "白眼": "🙄", "疑问": "🤔", "思考": "🤔", "撇嘴": "😒", "难过": "😞",
    "发怒": "😡", "鼓掌": "👏", "抱拳": "🙏", "强": "👍", "赞": "👍",
    "蛋糕": "🎂", "咖啡": "☕", "玫瑰": "🌹", "西瓜": "🍉",
}
FACE_NOTE = re.compile(
    r"""(?<!['"“「『\[])\[(?:(QQ表情\s*[:：]\s*)(?:\[([^\[\]\n]{1,60})\]|([^\[\]\n]{1,60}))|([^\[\]\n]{2,8}))\](?!\()""",
    re.I,
)


def outgoing_faces(text):
    """Render shorthand in replies, leaving quoted labels and code examples alone."""
    def render(match):
        label = (match[2] or match[3] or match[4]).strip().lower()
        if not match[1] and label not in FACE_EMOJI:
            return match[0]
        return FACE_EMOJI.get(label, "")

    if "[" not in text:
        return text
    parts = text.split("`")
    for i in range(0, len(parts), 2):
        parts[i] = FACE_NOTE.sub(render, parts[i])
    result = "`".join(parts)
    return result if result.strip() else "这个表情我发不出来。"


def face_text(content):
    def decode(match):
        label = ""
        try:
            if len(match[2]) <= 65536:
                obj = json.loads(base64.b64decode(match[2], validate=True))
                if isinstance(obj, dict) and isinstance(obj.get("text"), str):
                    label = obj["text"].strip()[:60]
        except (ValueError, UnicodeError):
            pass
        return "[QQ表情：" + (label or LEGACY.get(match[1], "编号" + match[1][:12])) + "]"
    content = FACE.sub(decode, content)
    return OLD_FACE.sub(lambda m: "[QQ表情：" + LEGACY.get(m[1], "编号" + m[1]) + "]", content)


def marked_stickers(message):
    content = message.get("content") or ""
    if not (FACE.search(content) or OLD_FACE.search(content)):
        return set()
    # A sticker reply may quote someone else's photo. Only collect its own attachments.
    return {url for _, url in images_in({"attachments": message.get("attachments")})}


def images_in(message):
    items = []
    seen = set()
    def collect(node, label):
        if not isinstance(node, dict):
            return
        for att in node.get("attachments") or []:
            if not isinstance(att, dict):
                continue
            url = att.get("url")
            mime = str(att.get("content_type", "")).lower()
            name = str(att.get("filename", "")).lower()
            if mime in ("voice", "audio") or att.get("voice_wav_url") or att.get("asr_refer_text"):
                continue
            if not (mime == "image" or mime.startswith("image/") or name.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"))
                    or (att.get("width") and att.get("height") and not mime.startswith(("video/", "audio/")))):
                continue
            if isinstance(url, str) and url and url not in seen:
                seen.add(url)
                items.append((label, url))
    collect(message, "本条消息")
    for element in (message.get("msg_elements") or [])[:8]:
        collect(element, "消息中引用或附带的内容")
    return items


def cdn_url(raw, cdns=CDNS):
    if raw.startswith("//"):
        raw = "https:" + raw
    elif "://" not in raw:
        raw = "https://" + raw
    parts = urlsplit(raw)
    host = (parts.hostname or "").lower()
    if (parts.scheme not in ("http", "https") or parts.username or parts.password or parts.port not in (None, 443)
            or not any(host == cdn or host.endswith("." + cdn) for cdn in cdns)):
        raise ValueError("非 QQ 附件地址")
    return parts._replace(scheme="https").geturl()


def download(raw, *, cdns=CDNS):
    url = cdn_url(raw, cdns)
    deadline = time.monotonic() + 15
    for _ in range(3):
        with requests.get(url, stream=True, allow_redirects=False, timeout=(4, 6)) as r:
            if r.is_redirect:
                url = cdn_url(urljoin(url, r.headers["Location"]), cdns)
                continue
            r.raise_for_status()
            data = bytearray()
            for chunk in r.iter_content(65536):
                if len(data) + len(chunk) > MAX_BYTES or time.monotonic() > deadline:
                    raise ValueError("图片过大或下载超时")
                data.extend(chunk)
            return data
    raise ValueError("图片重定向次数过多")


def image_parts(data, label, *, max_side=1200):
    with Image.open(io.BytesIO(data), formats=("JPEG","PNG","GIF","WEBP","BMP")) as pic:
        pixels = pic.width * pic.height
        if pixels > 20_000_000:
            raise ValueError("图片尺寸过大")
        animated = bool(getattr(pic, "is_animated", False))
        # Bound decoding work even for animations containing thousands of frames.
        last = 0
        if animated:
            for index in range(1, min(60, max(3, 32_000_000 // pixels))):
                try:
                    pic.seek(index)
                except EOFError:
                    break
                last = index
        parts = [{"type": "input_text", "text": label + ("（动图按时间顺序抽帧）" if last else "")}]
        for index in sorted({0, last // 2, last}):
            pic.seek(index)
            frame = ImageOps.exif_transpose(pic).convert("RGBA")
            frame.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
            rgb = Image.new("RGB", frame.size, "white")
            rgb.paste(frame, mask=frame.getchannel("A"))
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=84)
            encoded = base64.b64encode(buf.getvalue()).decode("ascii")
            parts.append({"type": "input_image", "image_url": "data:image/jpeg;base64," + encoded})
    return parts
