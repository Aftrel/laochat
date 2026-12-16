import base64
import io
import ipaddress
import json
import re
import socket
import ssl
import time
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urljoin, urlsplit

import requests
import urllib3
from PIL import Image, ImageOps


WEB_IMAGE_TOOL = {
    "type": "function", "name": "find_web_image",
    "description": "查找公开图片",
    "parameters": {"type": "object", "properties": {"query": {"type": "string"}},
                   "required": ["query"], "additionalProperties": False}, "strict": True,
}
SEARCH_IMAGES = '搜索公开图片，给出不超过三个有效 HTTPS 链接，每行列出一个并附出处。'
PICK_IMAGE = '返回 JSON {"pick":候选编号}。找不到合适的图片时编号为 0。'
MAX_IMAGE_BYTES = 12 * 1024 * 1024


@dataclass(frozen=True)
class WebImageRequest:
    query: str

    @classmethod
    def from_call(cls, call):
        query = json.loads(call["arguments"])["query"]
        if not isinstance(query, str) or not 0 < len(query.strip()) <= 400:
            raise ValueError("搜图请求无效")
        return cls(query.strip())


def ranked_sources(reply, citations, consulted):
    # Use URLs seen in actual search events or citations, in the model's chosen order.
    known = set(citations) | set(consulted)
    links = (u.rstrip(".,。；，") for u in re.findall(r'https://[^\s<>"）)\]]+', reply))
    return list(dict.fromkeys([u for u in links if u in known] + list(citations)))[:4]


class PageImages(HTMLParser):
    def __init__(self):
        super().__init__()
        self.featured = []
        self.content_images = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        prop = (attrs.get("property") or attrs.get("name") or "").lower()
        if tag == "meta" and prop in {"og:image", "og:image:url", "og:image:secure_url", "twitter:image", "twitter:image:src"}:
            self.featured.append(attrs.get("content"))
        elif tag == "link" and attrs.get("rel") == "image_src":
            self.featured.append(attrs.get("href"))
        elif tag == "a" and re.search(r"\.(?:jpe?g|png|webp|gif)(?:\?|$)", attrs.get("href") or "", re.I):
            self.content_images.append(attrs["href"])
        elif tag == "img":
            url = attrs.get("data-src") or attrs.get("src") or ""
            if not re.search(r"logo|tracking|pixel|avatar|icon|placeholder", url, re.I):
                sizes = re.findall(r"(https?://[^\s,]+|/[^\s,]+|[^\s,:]+)\s+(\d+(?:\.\d+)?)[wx](?:\s*,|$)",
                                   attrs.get("srcset") or attrs.get("data-srcset") or "")
                if sizes:
                    self.content_images.append(max(sizes, key=lambda pair: float(pair[1]))[0])
                self.content_images.append(url)


def fetch_public(url, deadline):
    # Connect to the validated public IP itself, including after each redirect.
    # Keep the original hostname for TLS verification and the Host header.
    for _ in range(4):
        parts = urlsplit(url)
        host = parts.hostname
        if (parts.scheme != "https" or not host or "." not in host or parts.username is not None
                or parts.password is not None or parts.port not in (None, 443)
                or "\\" in url or any(ord(c) < 32 for c in url)):
            raise ValueError("不是公开 HTTPS 来源")
        host = host.encode("idna").decode("ascii")
        endpoints = socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)
        addresses = [ipaddress.ip_address(e[4][0]) for e in endpoints]
        if not addresses or any(not ip.is_global or ip.is_multicast for ip in addresses):
            raise ValueError("不是公网来源")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("取图超时")
        target = requests.utils.requote_uri(parts.path or "/")
        if parts.query:
            target += "?" + requests.utils.requote_uri(parts.query)
        with urllib3.HTTPSConnectionPool(str(addresses[0]), port=443, server_hostname=host,
                                          assert_hostname=host, cert_reqs=ssl.CERT_REQUIRED,
                                          ca_certs=requests.certs.where()) as pool:
            with pool.urlopen("GET", target, headers={"Host": host, "User-Agent": "QQGroupChatBot/1.0",
                               "Accept-Encoding": "identity"}, preload_content=False, redirect=False, retries=False,
                               timeout=urllib3.Timeout(total=remaining, connect=min(4, remaining), read=min(6, remaining))) as response:
                if response.status in (301, 302, 303, 307, 308) and response.headers.get("Location"):
                    url = urljoin(url, response.headers["Location"])
                    continue
                if response.status != 200 or response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise ValueError("来源没有返回可读内容")
                mime = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
                is_page = mime in ("text/html", "application/xhtml+xml")
                if not is_page and not (mime.startswith("image/") or mime in ("", "application/octet-stream")):
                    raise ValueError("来源不是图片或图片网页")
                limit = 2 * 1024 * 1024 if is_page else MAX_IMAGE_BYTES
                data = bytearray()
                for chunk in response.stream(64 * 1024, decode_content=False):
                    if len(data) + len(chunk) > limit or time.monotonic() > deadline:
                        raise ValueError("来源过大或超时")
                    data.extend(chunk)
                return bytes(data), is_page, url
    raise ValueError("来源重定向次数过多")


def image_versions(url):
    parts = urlsplit(url)
    # On Microsoft's store CDN these optional query parameters resize the same asset.
    if (parts.hostname == "store-images.s-microsoft.com" and parts.path.startswith("/image/")
            and parts.query and all(k in {"w", "h", "q"} for k, _ in parse_qsl(parts.query, keep_blank_values=True))):
        return [parts._replace(query="", fragment="").geturl(), url]
    return [url]


def preview(data):
    with Image.open(io.BytesIO(data), formats=("PNG", "JPEG", "GIF", "WEBP")) as image:
        if min(image.size) < 80 or image.width * image.height > 32_000_000:
            raise ValueError("候选图太小或尺寸过大")
        size = image.size
        image.verify()
    with Image.open(io.BytesIO(data)) as image:
        image.thumbnail((550, 550))
        out = io.BytesIO()
        ImageOps.exif_transpose(image).convert("RGB").save(out, "JPEG", quality=78)
    return size, {"type": "input_image", "image_url": "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode("ascii")}


def find_image(query, model, answer):
    sources = answer(query, model, SEARCH_IMAGES)
    options = []
    seen = set()
    parts = [{"type": "input_text", "text": query}]
    deadline = time.monotonic() + 40
    errors = (ValueError, OSError, urllib3.exceptions.HTTPError, Image.DecompressionBombError)
    for source in sources:
        if len(options) >= 6 or time.monotonic() >= deadline:
            break
        try:
            data, is_page, url = fetch_public(source, deadline)
            links = [url]
            if is_page:
                page = PageImages()
                page.feed(data.decode("utf-8", "replace"))
                links = list(dict.fromkeys(urljoin(url, u) for u in page.featured + page.content_images
                                           if u and urljoin(url, u).startswith("https://")))[:4]
            for link in links:
                versions = image_versions(link)
                if versions[0] in seen or len(options) >= 6:
                    continue
                for version in versions:
                    try:
                        candidate = data
                        if is_page or version != url:
                            candidate, another_page, _ = fetch_public(version, deadline)
                            if another_page:
                                continue
                        (w, h), thumb = preview(candidate)
                    except errors:
                        continue
                    seen.add(version)
                    options.append((candidate, url))
                    parts.extend([{"type": "input_text", "text": f"候选 {len(options)}，{w}×{h}，来源 {url[:1000]}"}, thumb])
                    break
        except errors:
            continue
    if options:
        choice = json.loads(answer(parts, model, PICK_IMAGE)).get("pick")
        if type(choice) is int and 1 <= choice <= len(options):
            return options[choice - 1]
    return None
