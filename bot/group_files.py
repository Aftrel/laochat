import base64
import io
import json
import mimetypes
import os
import re
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import unquote

from visuals import CDNS, MAX_BYTES, download, message_indices

TEXT = set("txt md csv tsv json yaml yml xml log ini srt vtt".split())
AUDIO = set("mp3 m4a wav ogg flac aac".split())
ARCHIVE = {"zip", "7z", "rar", "tar", "tgz", "tar.gz", "tar.bz2", "tar.xz"}
OFFICE = {"docx", "xlsx", "pptx"}
INPUT = TEXT | AUDIO | ARCHIVE | OFFICE | {"html", "htm", "rtf", "pdf", "doc", "xls", "ppt"}
OUTPUT = {"txt", "md", "csv", "tsv", "json", "html", "docx", "xlsx", "pptx", "pdf", "mp3"}
FILE_CDNS = CDNS + ("file.qq.com", "ftn.qq.com", "grouptxfile.qq.com", "qqbot.cos.ap-guangzhou.myqcloud.com")
CHAR_LIMIT = 60_000
EXPANDED_LIMIT = 48 * 1024 * 1024
FILE_NOUN = re.compile(r"文件|附件|文档|这份|这段录音|压缩包|表格|幻灯片|音频|录音|转写|转录|听写|朗读成|电子书|(?:word|excel|pdf|pptx?|docx?|xlsx?|csv|txt|html|mp3|markdown|zip|rar|7z|json|tsv)(?![a-z0-9])", re.I)
ACTION = re.compile(r"总结|概括|提[取炼]|读[出一下]|列[出一下]|目录|看看|看下|帮我看|分析|整理|[转做写生]成|做一|生成|导[出入]|输出|转[写录换]|发[给回我群一到]|返回|打包|解压|有什么|讲[了的]|说[了的]|内容|翻译|润色|比较|对比|统计|朗读")
RECENT_ACTION = re.compile(r"^(?:请|帮我|麻烦|给我|能不能|把它|把这个|再|先|接着|顺便|你){0,4}(?:总结|概括|提取|列出目录|整理|转成|转写|转录|翻译|润色|解压|打包|读一下|看看里面)")
DIR_ONLY = re.compile(r"目录|有哪些文件|有(?:些|什么)文件|里面有(?:啥|什么)|列.{0,4}文件")
IMPERATIVE = re.compile(r"^(?:请|帮|麻烦|把|将|给|来|做|生成|导出|提取|总结|概括|整理|解压|打包|转[为成写录换]|列[出一下]|比较|对比|分析|统计|翻译|润色|看看|读|朗读|能不能|能否|可不可以|这个|这份|刚才|压缩包里)")


class FileIssue(ValueError):
    pass


def suffix(name):
    name = str(name).lower()
    return next((s for s in ("tar.gz", "tar.bz2", "tar.xz") if name.endswith("." + s)),
                PurePosixPath(name).suffix.lstrip("."))


def safe_name(value):
    leaf = str(value).replace("\\", "/").rsplit("/", 1)[-1]
    return re.sub(r'[\x00-\x1f<>:"|?*\u202a-\u202e\u2066-\u2069]', "_", leaf)[:140].strip(" .") or "群文件"


@dataclass(frozen=True)
class Attachment:
    name: str
    url: str


def file_attachments(message):
    result = []
    for a in message.get("attachments") or []:
        if not isinstance(a, dict):
            continue
        mime = str(a.get("content_type", "")).lower().split(";")[0]
        name = safe_name(unquote(str(a.get("filename") or a.get("file_name") or "群文件")))
        if (a.get("voice_wav_url") or a.get("asr_refer_text") or mime in ("voice", "image", "video")
                or mime.startswith(("image/", "video/")) or suffix(name) in
                {"silk", "slk", "amr", "slac", "png", "jpg", "jpeg", "webp", "bmp", "gif", "mp4", "mov", "mkv"}):
            continue
        if suffix(name) not in INPUT and not (mime in ("file", "application/octet-stream")
                                                or mime.startswith(("application/", "text/"))):
            continue
        if not suffix(name):
            name += mimetypes.guess_extension(mime) or ""
        ref = Attachment(name, a.get("url") if isinstance(a.get("url"), str) else "")
        if ref not in result:
            result.append(ref)
    return tuple(result)


IMAGE_SUBJECT = re.compile(r"图片|原图|底图|配图|照片|截图|张图(?!表)|幅图|图[一二12]|\b(?:images?|photos?|pictures?)\b", re.I)
DOCUMENT_SUBJECT = re.compile(r"文档|文件|表格|报告|压缩包|幻灯片|录音|音频|"
                              r"(?<![a-z0-9])(?:pdf|docx?|xlsx?|pptx?|csv|txt|zip|html|md|mp3|rar|7z|json|tsv)(?![a-z0-9])", re.I)


def file_route(recent, msg, question, eligible, direct, now, *, image_candidates=()):
    # Pin references when the event arrives. A later upload cannot change this request.
    own = file_attachments(msg)
    while recent and now - recent[0][0] > 3600:
        recent.popleft()
    index, refid = message_indices(msg)
    earlier = next((items for _, ids, items in reversed(recent) if msg["id"] in ids), ())
    if own and not earlier:
        recent.append((now, (msg["id"], index), own))
    own = own or earlier
    if not eligible:
        return own, None
    quoted = tuple(dict.fromkeys(a for el in (msg.get("msg_elements") or [])[:8] if isinstance(el, dict)
                                 for a in file_attachments(el)))
    if refid and not quoted:
        quoted = next((items for _, ids, items in reversed(recent) if refid in ids), ())
    named = tuple(dict.fromkeys(a for _, _, items in reversed(recent) for a in items
                                if a.name.casefold() in question.casefold()))
    # Bind the object first. A generic “附件” must not select an unrelated old file.
    # Explicit document names, quotes and document output formats keep their file route.
    bound_image = any(label in ("本条附图", "引用的图") for label, _ in image_candidates)
    image_subject = bool(IMAGE_SUBJECT.search(question))
    if not (named or quoted or DOCUMENT_SUBJECT.search(question)) and (
            bound_image and (image_subject or not own) or image_candidates and image_subject and not own):
        return own, None
    file_words = bool(FILE_NOUN.search(question))
    previous = recent[-1][2] if recent else ()
    from audio_notes import LISTEN, native_command
    audio = any(suffix(a.name) in AUDIO for a in (own or quoted or named or previous))
    listening = native_command(question) or bool(audio and LISTEN.search(question) and not (image_subject and not (own or quoted or named)))
    refers_to_chat = bool(re.search(r"(?:最近|今天|昨天|刚才|上面|前面|这段|我们的|刚刚)?(?:的)?群聊|聊天记录|刚才聊的", question))
    followup = bool(previous and RECENT_ACTION.match(question) and not refers_to_chat)
    immediate = bool(previous and now - recent[-1][0] < 180 and direct and
                     re.search(r"总[额价数]|讲了什么|主要观点|里面|哪一页|第.{1,5}[页行列]|哪几项", question))
    request = bool(question and ((direct and (own or quoted or named or file_words or followup or listening))
                                 or immediate or ((file_words or own or quoted or named or followup)
                                                   and ACTION.search(question) and IMPERATIVE.search(question))))
    if not request:
        return own, (() if direct and own else None)
    bound = own or quoted
    compare = re.search(r"对比|比较|两个版本|两版|新旧", question)
    if compare and own and quoted:
        bound = tuple(dict.fromkeys((*own, *quoted)))
    if bound:
        selected = tuple(a for a in bound if a in named) or bound
    elif refid:
        selected = ()
    elif compare:
        selected = named
    else:
        latest = {}
        for item in named:
            latest.setdefault(item.name.casefold(), item)
        selected = tuple(latest.values())
    if not selected and not refid and previous:
        count = re.search(r"(?:刚才|之前|最近|上面|这|那|前面).{0,4}?([两二三四五六七八2-8])[个份段张]", question)
        if count:
            n = int(count[1]) if count[1].isdigit() else "一二三四五六七八".index(count[1].replace("两", "二")) + 1
            selected = tuple(a for _, _, items in recent for a in items)[-n:]
            if len(selected) < n:
                return own, ()
    if not selected and not refid and not refers_to_chat and listening:
        selected = tuple(a for a in previous if suffix(a.name) in AUDIO)
    if not selected and not refid and not refers_to_chat and (immediate or followup or re.search(
            r"刚[才发]|这[份个段张些]|上[一个份传]|附件|压缩包里|文件里", question)):
        selected = previous
    if not selected and not refid and previous and now - recent[-1][0] < 180 and (
            suffix(previous[0].name) in AUDIO and re.search(r"转写|转录|录音|音频|mp3", question, re.I)
            or suffix(previous[0].name) in ARCHIVE and re.search(r"压缩包|解压|目录", question)):
        selected = previous
    if refid and not selected and not file_words:
        return own, None
    return own, selected


def fetch(ref):
    if not ref.url:
        raise FileIssue(f"QQ 只给了《{ref.name}》的文件名，没给下载地址。可以重新发一次附件。")
    try:
        return bytes(download(ref.url, cdns=FILE_CDNS))
    except Exception as exc:
        raise FileIssue(f"没能从 QQ 下载《{ref.name}》。链接可能失效，或文件超过 12 MiB。") from exc


def decode(data):
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16")
    for encoding in ("utf-8-sig", "gb18030", "cp1252"):
        try:
            result = data.decode(encoding)
            if "\x00" in result:
                raise FileIssue("文件含二进制数据，无法当作文本读取。")
            return result
        except UnicodeDecodeError:
            continue
    raise FileIssue("未识别出文件的文字编码。")


def check_office(buf):
    with zipfile.ZipFile(buf) as z:
        entries = z.infolist()
        if len(entries) > 3000 or sum(e.file_size for e in entries) > EXPANDED_LIMIT:
            raise FileIssue("文档解压后过大。")
    buf.seek(0)


def archive_entries(data, request, *, original=False):
    os.environ.setdefault("LIBARCHIVE", str(Path(os.environ["SystemRoot"]) / "System32/archiveint.dll"))
    import libarchive
    names, texts, matches = [], [], []
    media = {"jpg", "jpeg", "png", "webp", "gif", "bmp", "mp4"}
    total = 0
    directory_only = DIR_ONLY.search(request) and not re.search(r"总结|摘要|正文|转写|分析|概括", request)
    mentions_member = bool(re.search(r"[^/\\\s，。、；：「」《》]+\.(?:" +
                                     "|".join(re.escape(ext) for ext in INPUT - ARCHIVE) + r")(?![a-z0-9])", request, re.I))
    with libarchive.memory_reader(data) as archive:
        for idx, entry in enumerate(archive):
            if idx >= 500:
                raise FileIssue("压缩包条目超过 500 项。")
            if not entry.isreg or entry.issym or entry.islnk:
                continue
            name = str(entry.pathname).replace("\\", "/")
            if (name.startswith("/") or ".." in name.split("/") or ":" in name or len(name) > 300
                    or re.search(r"[\x00-\x1f]", name)):
                continue
            size = entry.size or 0
            total += size
            if total > EXPANDED_LIMIT:
                raise FileIssue("压缩包展开超过 48 MiB。")
            names.append(name)
            ext = suffix(name)
            targeted = name.casefold() in request.casefold() or safe_name(name).casefold() in request.casefold()
            if original:
                format_match = ext and re.search(r"(?<![a-z0-9])" + re.escape(ext) + r"(?![a-z0-9])", request, re.I)
                if not (ext in (INPUT | media) - ARCHIVE and (targeted or format_match)):
                    continue
                if size > MAX_BYTES:
                    raise FileIssue("选中的文件超过 12 MiB。")
                if matches and not targeted and matches[0][0]:
                    continue
                if targeted and matches and not matches[0][0]:
                    matches.clear()
                if matches and matches[0][0] == targeted:
                    matches.append((targeted, name, None))
                    continue
            elif (ext not in INPUT or ext in ARCHIVE or size > MAX_BYTES or directory_only
                    or not targeted and (ext in AUDIO or mentions_member or len(texts) >= 4)
                    or len(texts) >= 8):
                continue
            member = bytearray()
            for block in entry.get_blocks():
                if len(member) + len(block) > MAX_BYTES:
                    raise FileIssue("压缩包中的单个文件超过 12 MiB。")
                member.extend(block)
            if original:
                matches.append((targeted, name, bytes(member)))
                continue
            try:
                content = extract_local(ext, bytes(member), request)
            except Exception:
                content = "[本项未能读取]"
            texts.append((name, content))
    if original:
        if len(matches) != 1:
            raise FileIssue("请点名包里的一份文件。可以先让我列出目录。")
        return {"name": safe_name(matches[0][1]), "data": base64.b64encode(matches[0][2]).decode("ascii")}
    if not names:
        raise FileIssue("压缩包中没有可读取的普通文件。")
    return "文件目录：\n" + "\n".join(names) + "\n以下条目提供了正文：\n" + "\n".join(
        f"《{name}》\n{content[:16000]}" + ("\n[此项仅节录前 16000 字]" if len(content) > 16000 else "")
        for name, content in texts)


def legacy_text(ext, data):
    import pythoncom
    from win32com.ifilter import ifilter, ifiltercon as flags
    if not data.startswith(b"\xd0\xcf\x11\xe0"):
        raise FileIssue("这份旧版 Office 文件的格式和扩展名不符。")
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / ("input." + ext)
        path.write_bytes(data)
        reader = ifilter.LoadIFilter(str(path))
        reader.Init(flags.IFILTER_INIT_APPLY_INDEX_ATTRIBUTES)
        parts, size = [], 0
        try:
            while size <= CHAR_LIMIT:
                try:
                    chunk = reader.GetChunk()
                except pythoncom.com_error as exc:
                    if exc.hresult == flags.FILTER_E_END_OF_CHUNKS:
                        break
                    raise
                if chunk[2] & flags.CHUNK_TEXT:
                    while size <= CHAR_LIMIT:
                        try:
                            s = reader.GetText()
                        except pythoncom.com_error as exc:
                            if exc.hresult in (flags.FILTER_E_NO_MORE_TEXT, flags.FILTER_E_NO_TEXT):
                                break
                            raise
                        parts.append(s)
                        size += len(s)
        finally:
            del reader
        return "\n".join(parts)


def extract_local(ext, data, request):
    if len(data) > MAX_BYTES:
        raise FileIssue("单个附件上限是 12 MiB。")
    buf = io.BytesIO(data)
    if ext in TEXT:
        return decode(data)
    if ext in ("html", "htm"):
        from lxml import html
        tree = html.fromstring(decode(data))
        for el in tree.xpath("//script|//style|//template|//noscript|//head"):
            el.drop_tree()
        return "\n".join(line.strip() for line in tree.itertext() if line.strip())
    if ext == "rtf":
        from striprtf.striprtf import rtf_to_text
        return rtf_to_text(data.decode("latin1"), errors="replace")
    if ext in OFFICE:
        check_office(buf)
    if ext == "docx":
        from docx import Document
        from docx.table import Table
        return "\n".join("\n".join("\t".join(c.text for c in r.cells) for r in el.rows)
                         if isinstance(el, Table) else el.text for el in Document(buf).iter_inner_content())
    if ext in ("doc", "ppt"):
        return legacy_text(ext, data)
    if ext == "pdf":
        from pypdf import PdfReader
        reader = PdfReader(buf)
        if reader.is_encrypted and not reader.decrypt(""):
            raise FileIssue("PDF 有打开密码。")
        blocks = []
        for i, page in enumerate(reader.pages):
            if i >= 200:
                blocks.append("[仅检查了前 200 页]")
                break
            text = (page.extract_text() or "").strip()
            blocks.append((f"第 {i+1} 页\n" + text) if text else f"第 {i+1} 页 [无文字层]")
        if not blocks or all("[无文字层]" in line for line in blocks[:200]):
            raise FileIssue("这份 PDF 没有可提取的文字层，可能是扫描件。")
        return "\n".join(blocks)
    if ext in ("xlsx", "xls"):
        from itertools import islice
        if ext == "xlsx":
            from openpyxl import load_workbook
            book = load_workbook(buf, read_only=True, keep_links=False)
            sheets = ((s.title, s.iter_rows(values_only=True)) for s in book.worksheets)
        else:
            import xlrd
            book = xlrd.open_workbook(file_contents=data, on_demand=True)
            sheets = ((s.name, (s.row_values(i) for i in range(s.nrows))) for s in book.sheets())
        lines, length = [], 0
        for title, rows in sheets:
            lines.append(f"工作表《{title}》")
            for row in rows:
                line = "\t".join("" if v is None else str(v) for v in islice(row, 257)).rstrip()
                if len(row) > 257:
                    line += "\t[后续列略]"
                length += len(line) + 1
                lines.append(line)
                if length > CHAR_LIMIT:
                    return "\n".join(lines) + "\n[表格后续内容略]"
        return "\n".join(lines)
    if ext == "pptx":
        from pptx import Presentation
        lines = []
        for i, slide in enumerate(Presentation(buf).slides, 1):
            lines.append(f"第 {i} 张")
            for shape in slide.shapes:
                if shape.has_text_frame:
                    lines.append(shape.text)
                elif shape.has_table:
                    lines.extend("\t".join(c.text for c in row.cells) for row in shape.table.rows)
        return "\n".join(lines)
    if ext in AUDIO:
        from speech import recognize_recording
        return recognize_recording(data)
    if ext in ARCHIVE:
        return archive_entries(data, request)
    raise FileIssue("暂时不能读取这种格式。")


def worker_python():
    return str(Path(sys.executable).with_name("python.exe"))


def inspect_file(name, data, question, *, original=False, sound=False):
    # Parsers work away from the gateway and handle untrusted files with a wall-time limit.
    try:
        mode = "sound" if sound else "member" if original else "text"
        proc = subprocess.run([worker_python(), "-B", "-X", "utf8", __file__, suffix(name), mode],
                              input=json.dumps(question[:4000], ensure_ascii=True).encode() + b"\n" + data,
                              capture_output=True, timeout=45 if sound else 175, creationflags=subprocess.CREATE_NO_WINDOW)
        result = json.loads(proc.stdout.decode("utf-8"))
    except (subprocess.TimeoutExpired, ValueError, OSError) as exc:
        raise FileIssue(f"《{name}》读取超时或解析失败。") from exc
    if "error" in result:
        raise FileIssue(f"《{name}》：{result['error']}")
    if original:
        return result["name"], base64.b64decode(result["data"], validate=True)
    return result["text"]


if __name__ == "__main__":
    sys.modules.setdefault("group_files", sys.modules[__name__])
    # Optional NumPy imports (including openpyxl) must fit the worker memory cap.
    os.environ["OPENBLAS_NUM_THREADS"] = "1"
    os.environ["OPENPYXL_NUMPY"] = "False"
    try:
        import win32api
        import win32job
        job = win32job.CreateJobObject(None, "")
        limits = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
        limits["ProcessMemoryLimit"] = 512 * 1024 * 1024
        limits["BasicLimitInformation"]["LimitFlags"] |= (win32job.JOB_OBJECT_LIMIT_PROCESS_MEMORY |
                                                         win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)
        win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, limits)
        win32job.AssignProcessToJobObject(job, win32api.GetCurrentProcess())
        question = json.loads(sys.stdin.buffer.readline(64000))
        data = sys.stdin.buffer.read(MAX_BYTES+1)
        if sys.argv[-1] == "sound" and sys.argv[1] in AUDIO:
            from audio_notes import classify
            out = {"text": classify(data)}
        elif sys.argv[-1] == "member" and sys.argv[1] in ARCHIVE:
            out = archive_entries(data, question, original=True)
        else:
            body = extract_local(sys.argv[1], data, question).strip()
            if not body:
                raise FileIssue("没有读到正文。")
            out = {"text": body[:CHAR_LIMIT] + ("\n[仅提取前 60000 字]" if len(body) > CHAR_LIMIT else "")}
    except Exception as exc:
        out = {"error": str(exc) if isinstance(exc, FileIssue) else "文件损坏、加密或其编码暂不支持。"}
    sys.stdout.buffer.write(json.dumps(out, ensure_ascii=False).encode("utf-8"))
