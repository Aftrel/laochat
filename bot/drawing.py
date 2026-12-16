import base64
import io
import json
import re
from dataclasses import dataclass

import requests
from PIL import Image

from accounts import API
from run_log import add_usage, model_call


IMAGE_SIZES = {"landscape": "3840x2160", "portrait": "1152x2048", "square": "1536x1536"}
DRAW_TOOL = {
    "type": "function", "name": "draw_group_image",
    "description": "生成或编辑图像",
    "parameters": {"type": "object", "properties": {
        "prompt": {"type": "string", "description": "图像需求"},
        "orientation": {"type": "string", "enum": list(IMAGE_SIZES),
                        "description": "画幅"},
        "reference_images": {"type": "array", "items": {"type": "integer"}, "maxItems": 16,
                             "description": "引用图序号列表，无图传 []"}
    }, "required": ["prompt", "orientation", "reference_images"], "additionalProperties": False},
    "strict": True,
}
DRAW_INSTRUCTIONS = '需要作图时使用 draw_group_image，按序选择引用图。没有引用图时传空列表。'
MAX_IMAGE_BYTES = 20 * 1024 * 1024


@dataclass(frozen=True)
class DrawingRequest:
    prompt: str
    orientation: str = "landscape"
    reference_images: tuple = ()

    @classmethod
    def from_call(cls, item):
        args = json.loads(item["arguments"])
        prompt = args.get("prompt") if isinstance(args, dict) else None
        if not isinstance(prompt, str) or not 0 < len(prompt.strip()) <= 8000:
            raise ValueError("绘图描述无效")
        orientation = args.get("orientation", "landscape")
        if orientation not in IMAGE_SIZES:
            raise ValueError("绘图方向无效")
        refs = args.get("reference_images", [])
        if not isinstance(refs, list) or len(refs) > 16 or any(type(i) is not int for i in refs):
            raise ValueError("原图编号无效")
        return cls(prompt.strip(), orientation, tuple(refs))


class MissingOriginal(ValueError):
    pass


def select_originals(drawing, candidates, question):
    numbers = drawing.reference_images
    attached = [i for i, (label, _) in enumerate(candidates, 1) if label in ("本条附图", "引用的图")]
    pair = bool(re.search(r"(?:这|那|刚才|前面|把|用|将|附上[的了]?)[两二2]\s*[张幅]|这俩|"
                          r"[两二2]\s*[张幅](?:图|原图|照片).{0,16}(?:融|合|拼)|图[一1].*图[二2]|第一张.*第二张|both images", question, re.I))
    multi = bool(re.search(r"融合|合并|合成|拼(?:在|到|接|起来|成)|叠(?:在|到|起来|加)|重叠|blend|overlay", question, re.I))
    if multi and re.search(r"[两二2]\s*[张幅]|两图|这俩|both (?:images|photos|pictures)", question, re.I):
        pair = True
    explicit_edit = (multi and (attached or pair or "原图" in question)) or bool(re.search(
        r"(?:这|那|上|原|底|附|照|截图|引用的)(?:[一张幅个两]*)(?:照片|图片|张|图).{0,32}(?:改|换|重绘|画成|做成|变成|加上|去掉)"
        r"|(?:把|将|用).{0,20}(?:原图|底图|这张|照片).{0,20}(?:改|换|画成|当|做成|变成)", question))
    if not numbers and explicit_edit:
        if not attached or len(attached) > 16:
            raise MissingOriginal("我没拿到要改的原图，引用那条图片消息或把图再发一次。")
        numbers = attached
    if len(set(numbers)) != len(numbers) or any(i < 1 or i > len(candidates) for i in numbers):
        raise MissingOriginal("需要的原图没找全，把要用的图一起发来或引用一下。")
    if pair and (numbers or explicit_edit) and len(numbers) < 2:
        raise MissingOriginal("这次要用两张图，我没拿全。把两张一起发来吧。")
    return [candidates[i-1][1] for i in numbers]


def edit_input(data, number):
    with Image.open(io.BytesIO(data), formats=("JPEG", "PNG", "WEBP", "GIF", "BMP")) as pic:
        if pic.width * pic.height > 20_000_000:
            raise ValueError("原图像素过多")
        fmt = pic.format
        if fmt not in ("JPEG", "PNG", "WEBP") or getattr(pic, "is_animated", False):
            buf = io.BytesIO()
            pic.convert("RGBA").save(buf, format="PNG")
            data, fmt = buf.getvalue(), "PNG"
        else:
            pic.verify()
    if not data or len(data) >= 50_000_000:
        raise ValueError("原图文件过大")
    ext = fmt.lower()
    return ("image[]", (f"input-{number}.{ext}", data, "image/" + ext))


def generate_image(key, prompt, orientation="landscape", *, inputs=()):
    fields = {"model": "gpt-image-2.5-flare", "prompt": prompt, "n": 1,
              "size": IMAGE_SIZES[orientation], "quality": "high", "output_format": "jpeg"}
    headers = {"Authorization": "Bearer " + key}
    with model_call(fields["model"], "图生图" if inputs else "生图", originals=len(inputs)) as metrics:
        if inputs:
            response = requests.post(API + "/images/edits", headers=headers, data=fields, files=inputs, timeout=(12, 180))
        else:
            response = requests.post(API + "/images/generations", headers=headers, json=fields, timeout=(12, 180))
        response.raise_for_status()
        result = response.json()
        add_usage(metrics, result.get("usage"))
    images = result.get("data") or []
    encoded = images[0].get("b64_json") if images else None
    if not isinstance(encoded, str) or not 0 < len(encoded) <= ((MAX_IMAGE_BYTES + 2) // 3) * 4:
        raise ValueError("未取得可上传的图片")
    image = base64.b64decode(encoded, validate=True)
    with Image.open(io.BytesIO(image)) as picture:
        if len(image) > MAX_IMAGE_BYTES or picture.format not in ("PNG", "JPEG", "WEBP"):
            raise ValueError("图片格式或大小不适合 QQ")
        picture.verify()
    return image
