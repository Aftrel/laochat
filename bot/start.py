import base64
import html
import io
import secrets
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlencode, urlsplit

import qrcode
import deepseek_chat
from accounts import BASE, ROOT, auth_url, bind_existing, complete_auth, qq_begin, qq_poll, read, save
from bridge import BOT_NAME, STATUS, GroupBot, get_model, http_error, answer, AMBIENT
from history import AMBIENT_LINES, RECENT_LINES
from peer_sync import PEER_CONFIG_PATH
from run_log import RunLog
import semantic_recall

BOT = GroupBot()
CSRF = secrets.token_urlsafe(32)
QR = {"image": "", "generation": 0, "message": ""}
QR_LOCK = threading.RLock()
PROVIDER_LOCK = threading.Lock()


def switch_provider(provider):
    """Validate before saving. Only the provider selection is stored by the bot."""
    with PROVIDER_LOCK:
        if provider == "deepseek":
            model = deepseek_chat.MODEL
            probe = json.dumps({"近期群聊": [{"发言人": "测试", "内容": "老chat，1+1等于几？", "本轮": True}],
                                "当前发言原文": "老chat，1+1等于几？"}, ensure_ascii=False)
            result = json.loads(answer(probe, model, AMBIENT))
            if not isinstance(result, dict) or "reply" not in result:
                raise ValueError("初筛格式验证失败")
        elif provider == "chatgpt":
            model = get_model()
        else:
            raise ValueError("未知聊天服务")
        save("chat-provider", {"provider": provider})
        BOT.model = model
        STATUS["ai"] = "当前聊天模型 · " + model
        if BOT.log:
            BOT.log.service("切换聊天模型", model=model)


def start_qr(resume=None):
    with QR_LOCK:
        if read("qq"):
            return
        if resume:
            task, key = resume["task"], base64.b64decode(resume["key"])
            url = "https://q.qq.com/qqbot/openclaw/connect.html?" + urlencode({"task_id": task, "_wv": 2})
        else:
            task, key, url = qq_begin()
            save("pending-qq", {"task": task, "key": base64.b64encode(key).decode(), "created": time.time()})
        img = io.BytesIO()
        qrcode.make(url).save(img, format="PNG")
        QR["image"] = base64.b64encode(img.getvalue()).decode()
        QR["generation"] += 1
        generation = QR["generation"]
        QR["message"] = "打开手机 QQ，扫一扫并确认绑定。"

    def poll():
        while True:
            time.sleep(2)
            with QR_LOCK:
                if generation != QR["generation"] or read("qq"):
                    return
                try:
                    status = qq_poll(task, key)
                except Exception as exc:
                    QR["message"] = "正在重试 · " + http_error(exc)
                    continue
                if status == 2:
                    save("pending-qq", {})
                    QR.update(image="", message="QQ 绑定成功")
                    return
                if status == 3:
                    save("pending-qq", {})
                    QR.update(image="", message="QQ 已报告此码过期。可刷新二维码，或使用现有机器人的凭证绑定。")
                    return
                if status == 1:
                    QR["message"] = "QQ 已收到扫码，请在手机确认绑定，直到此处显示绑定成功。"
    threading.Thread(target=poll, daemon=True).start()


def form(action, label):
    return (f'<form method="post" action="/{action}"><input type="hidden" name="csrf" value="{CSRF}">'
            f'<button>{label}</button></form>')


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def valid_host(self):
        if self.headers.get("Host") == "127.0.0.1:18471":
            return True
        self.send_error(403)
        return False

    def redirect(self, url):
        self.send_response(303)
        self.send_header("Location", url)
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def do_POST(self):
        if not self.valid_host():
            return
        n = int(self.headers.get("Content-Length", 0))
        if not 0 < n < 1024 or self.headers.get("Origin", BASE) != BASE:
            return self.send_error(403)
        fields = dict(parse_qsl(self.rfile.read(n).decode()))
        if not secrets.compare_digest(fields.get("csrf", ""), CSRF):
            if self.path == "/login" and self.headers.get("Origin") == BASE:
                return self.redirect("/")
            return self.send_error(403)
        if self.path == "/chat-provider":
            try:
                switch_provider(fields.get("provider"))
            except Exception as exc:
                return self.write_page('<!doctype html><meta charset="utf-8"><p>切换失败，请检查授权、密钥及余额。'
                                       + html.escape(http_error(exc)) + '</p><a href="/">返回</a>')
            return self.redirect("/")
        if self.path in ("/image-api", "/audio-api"):
            store = self.path[1:]
            if fields.get("action") == "disable":
                save(store, {})
            else:
                key = fields.get("key", "").strip()
                if not (key.startswith("sk-") and 20 <= len(key) <= 512 and key.isascii()
                        and key.isprintable() and not any(char.isspace() for char in key)):
                    return self.api_settings(store, "请填写完整的 OpenAI 项目 API 密钥。")
                save(store, {"key": key})
            return self.redirect(self.path)
        if self.path in ("/login", "/switch-account"):
            target = html.escape(auth_url(switch=self.path == "/switch-account"), quote=True)
            return self.write_page(f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="referrer" content="no-referrer"><meta http-equiv="refresh" content="0;url={target}">
<title>正在打开 ChatGPT 登录页</title><p><a href="{target}" rel="noreferrer">继续前往 OpenAI 登录</a></p></html>''')
        if self.path == "/existing" and not read("qq"):
            try:
                with QR_LOCK:
                    if not read("qq"):
                        bind_existing(fields.get("appid", ""), fields.get("secret", ""))
                        save("pending-qq", {})
                        QR.update(image="", message="群内现有机器人已绑定")
            except Exception as exc:
                msg = str(exc) if type(exc) is ValueError else http_error(exc)
                return self.existing_page("绑定失败 · " + msg)
            return self.redirect("/")
        if self.path == "/qr" and not read("qq"):
            try:
                start_qr()
            except Exception as exc:
                QR["message"] = "二维码生成失败 · " + http_error(exc)
        self.redirect("/")

    def api_settings(self, store, error=""):
        audio = store == "audio-api"
        title = "原生听音" if audio else "生图"
        detail = ("启用后，老 Chat 所在的任一群的群友都可在 QQ 里真正 @ 老chat 并输入 /听音，"
                  "请求将所引用或最近的一条音频发送给 OpenAI 的 GPT-6.3 Astra。每次请求单独计费，"
                  "可能消耗项目付费余额。请使用独立且有 Responses 权限的项目密钥。普通上传只在本机分类。"
                  if audio else "填入已关联 Pro 额度的组织所创建的项目密钥。群友直接叫老 Chat 画图时，图片费用计入这个组织。组织有付费余额时，赠送额度用完后会继续使用付费余额。")
        enabled = bool(read(store).get("key"))
        status = "已保存密钥" if enabled else "等待填写密钥"
        disable = (f'<form action="/{store}" method="post"><input type="hidden" name="csrf" value="{CSRF}">'
                   f'<button name="action" value="disable">停用{title}并清除密钥</button></form>') if enabled else ""
        self.write_page(f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>老 Chat 群聊{title}</title>
<meta name="viewport" content="width=device-width,initial-scale=1"><style>body{{max-width:560px;margin:8vh auto;padding:20px;font:16px/1.7 sans-serif}}input{{width:95%;font:inherit;margin:8px 0 14px}}button{{padding:8px 16px}}form{{margin:14px 0}}</style>
<h1>群聊{title}</h1><p>{status}</p><p>{detail}</p>
<p>密钥由 Windows 加密保存在本机。这里的设置不改变聊天模型。</p><p>{html.escape(error)}</p>
<form action="/{store}" method="post" autocomplete="off"><input type="hidden" name="csrf" value="{CSRF}">
<label>OpenAI 项目 API 密钥<input name="key" type="password" required maxlength="512" autocomplete="off"></label>
<button>保存并启用{title}</button></form>{disable}<p><a href="/">返回机器人配置</a></p></html>''')

    def existing_page(self, error=""):
        page = f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>绑定已有 QQ 机器人</title>
<meta name="viewport" content="width=device-width,initial-scale=1"><style>body{{max-width:560px;margin:8vh auto;padding:20px;font:16px/1.7 sans-serif}}label,input{{display:block}}input{{width:95%;font:inherit;margin-bottom:14px}}button{{padding:8px 16px}}</style>
<h1>绑定群里已有的机器人</h1><p>在 <a href="https://q.qq.com/" target="_blank" rel="noreferrer">QQ 开放平台</a> 打开群里那一个机器人，从开发设置复制 AppID 和 AppSecret。只在本机填写。</p>
<p>{html.escape(error)}</p><form action="/existing" method="post" autocomplete="off">
<input type="hidden" name="csrf" value="{CSRF}"><label>AppID<input name="appid" required maxlength="32"></label>
<label>AppSecret<input name="secret" type="password" required maxlength="256"></label>
<button>验证并绑定</button></form><p><a href="/">返回配置页</a></p></html>'''
        self.write_page(page)

    def do_GET(self):
        if not self.valid_host():
            return
        url = urlsplit(self.path)
        if url.path in ("/image-api", "/audio-api"):
            return self.api_settings(url.path[1:])
        if url.path == "/login":
            return self.redirect("/")
        if url.path == "/existing":
            return self.existing_page() if not read("qq") else self.redirect("/")
        if url.path == "/auth/callback":
            try:
                STATUS["ai"] = "正在检查授权与模型"
                model = complete_auth(dict(parse_qsl(url.query)), check_model=get_model)
                with PROVIDER_LOCK:
                    if BOT.model != deepseek_chat.MODEL:
                        BOT.model = model
                STATUS["ai"] = "ChatGPT 授权成功 · " + model
            except Exception as exc:
                STATUS["ai"] = "授权或模型检查失败 · " + (str(exc) if type(exc) is ValueError else http_error(exc))
            return self.redirect("/")
        if url.path != "/":
            return self.send_error(404)
        ai, qq = bool(read("chatgpt")), bool(read("qq"))
        using_ds = BOT.model == deepseek_chat.MODEL
        active = "DeepSeek Flash · 单次判断并回复" if using_ds else "ChatGPT Astra · 已启用的配对群使用 Neon 初筛"
        target = "chatgpt" if using_ds else "deepseek"
        switch_label = "切回 ChatGPT + Neon" if using_ds else "验证并切换到 DeepSeek Flash"
        ai_status = STATUS["ai"]
        if ai and ai_status == "等待授权":
            ai_status = "已授权"
        qr_img = f'<img width="225" alt="手机 QQ 扫码绑定" src="data:image/png;base64,{QR["image"]}">' if QR["image"] else ""
        page = f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="refresh" content="8">
<title>QQ 群机器人</title><style>
*{{box-sizing:border-box}}body{{max-width:620px;margin:8vh auto;padding:0 24px;font:16px/1.6 "Microsoft YaHei",sans-serif;color:#172b38;background:#f7f9f8}}h1{{font-size:32px}}h2{{font-size:19px;margin-top:0}}section{{background:white;border:1px solid #d7dedb;border-radius:12px;padding:18px 22px;margin:14px 0}}p{{margin:7px 0}}form{{margin-top:12px}}button{{background:#145846;color:white;border:0;border-radius:7px;padding:10px 15px;cursor:pointer;font:inherit}}img{{display:block}}
</style><h1>QQ 群机器人</h1><section><h2>当前聊天服务</h2><strong>{active}</strong><p>{html.escape(ai_status)}</p>
<p>切换会对老chat 所在的所有群生效。DeepSeek 模式读取本机的加密密钥，群聊、相关群史、图片和文件内容按需发给 DeepSeek，按 API 用量计费。自主插话即使保持沉默也有费用。不会自动改用 ChatGPT 或 Neon。</p>
<form action="/chat-provider" method="post"><input type="hidden" name="csrf" value="{CSRF}">
<button name="provider" value="{target}">{switch_label}</button></form></section>
<section><h2>ChatGPT 账号</h2><p>{"已授权" if ai else "等待授权"}</p>
<p>在 QQ 里选中并 @ 老chat，同时在这条消息里询问群聊历史，才允许把本机留存的本群全部记录发给当前聊天服务。群聊记录保留配文和看图笔记。带 QQ 表情标记的本条附件会按群收藏原图，可直接发回群聊。</p>
{form("login", "重新授权" if ai else "Continue with ChatGPT")}
{form("switch-account", "切换 ChatGPT 订阅账号") if ai else ""}
<p>切换时请在 OpenAI 页面选择目标账号。只有新账号授权成功且支持当前模型后才会切换。生图和原生听音的 API 密钥保持不变。</p></section>
<section><h2>群聊生图</h2><p><a href="/image-api">配置生图密钥</a></p></section>
<section><h2>群文件音频</h2><p>每条消息的首个音频附件自动在本机分类，最多 12 MiB、20 分钟。分类笔记随群聊提供给模型。语音转写最多 5 分钟。</p><p><a href="/audio-api">配置可选的付费原生听音</a></p></section>
<section><h2>QQ 机器人</h2><p>{html.escape(STATUS["qq"] if qq else "等待手机 QQ 绑定")}</p>
{qr_img}<p>{html.escape(QR["message"])}</p>
{"" if qq else form("qr", "刷新二维码" if qr_img else "生成绑定二维码")}
{"" if qq else '<p><a href="/existing">使用已有机器人的 AppID 和 AppSecret 绑定</a></p>'}
<p>已加群的机器人可以直接在原群测试。</p></section>
<section><h2>群聊旁听与接话</h2><p>{html.escape(STATUS["ambient"])}</p>
<p>{html.escape(STATUS["interjection"])}</p>
<p>{html.escape(STATUS.get("cache","等待首次全量请求返回缓存用量"))}</p>
<p>{html.escape(STATUS["vision"])}</p>
<p>{html.escape(STATUS["voice"])}</p>
<p>群主可在手机 QQ 的群机器人设置中选择「获取群内全部消息」，并允许机器人在群内发言。</p>
<p>每群在本机硬盘保留最近 10,000 条文字（含机器人回复），单条最多 4,000 字。重启后可继续回顾。每新增一条超出上限的记录，就自动清理该群最早的一条。</p>
<p>自主插话通常带最近 {AMBIENT_LINES} 条原文，再往前最多 {RECENT_LINES - AMBIENT_LINES} 条用摘录。普通 @ 和点名回答从最近 {RECENT_LINES} 条里挑选。两者都会按话题补充相关旧发言，命中原文的消息不重复摘录。消息较长时，实际带入的条数会减少。用 QQ 真正 @ 老chat 并明确问本群历史时，才读取本群最多 10,000 条留存消息。</p></section>
<section><h2>直接提问</h2><p>可以 @机器人，也可以直接喊「{BOT_NAME}」。同一个人接着问「在吗」，它也会应声。</p>
<p>{html.escape(STATUS["reply"])}</p></section>
<section><h2>本机明文日志</h2><p>{html.escape(str(ROOT / "logs"))}</p>
<p>每群保留最近 10,000 条来信及其处理过程。网关事件保存在 gateway.log。
当前进程未能写入的事件数：{BOT.log.dropped if BOT.log else 0}。</p></section></html>'''
        self.write_page(page)

    def write_page(self, page):
        data = page.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'none'; img-src data:; style-src 'unsafe-inline'; form-action 'self' https://auth.openai.com; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(data)


class LocalServer(ThreadingHTTPServer):
    allow_reuse_address = False

    def server_bind(self):
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


if __name__ == "__main__":
    try:
        server = LocalServer(("127.0.0.1", 18471), Handler)
    except OSError as exc:
        if exc.winerror not in (10048, 10013):
            raise
    else:
        BOT.log = RunLog(ROOT / "logs")
        if read("chat-provider").get("provider") == "deepseek":
            BOT.model = deepseek_chat.MODEL
            STATUS["ai"] = "已选择 · " + BOT.model
        BOT.log.service("老chat启动", model=BOT.model or "chatgpt")
        semantic_recall.start(BOT.history, ROOT, BOT.log)
        try:
            pairs = json.loads(PEER_CONFIG_PATH.read_text(encoding="utf-8")).get("pairs", [])
            BOT.log_room_names = {p["laochat"]: p["name"] for p in pairs if p.get("laochat") and p.get("name")}
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        threading.Thread(target=BOT.run, daemon=True).start()
        pending = read("pending-qq")
        if pending and not read("qq") and time.time() - pending["created"] < 86400:
            start_qr(pending)
        try:
            server.serve_forever()
        finally:
            BOT.log.service("老chat停止")
            BOT.log.close()
