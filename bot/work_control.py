"""Local controls for work initiated by QQ messages."""
import json
import re
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock

_current = ContextVar("qq_work", default=None)
_NAME = r"[@＠]?(?:老chat|哈基米)"
_PREFIX = re.compile(rf"^(?:(?:喂|嘿)[，,\s]*)?(?:{_NAME}[、，,\s：:和与跟]*)+", re.I)
_STOP = re.compile(r"(?:请|麻烦|你|先|这张图?|这次|这个任务|刚才的?|刚刚的?|上一张图?)*"
                   r"(?:(?:先别|别再|先不用|不用再|不要再|不要|别|不用)(画图?|生图|出图|生成图片|搜索|查询|查|搜|回答|回复|回|说|处理|做)"
                   r"|(?:取消|停止|停掉)(?:刚才的?|这次的?|这张|这个)?(生图|画图|绘图|图片生成|搜索|查询|回复|任务)?"
                   r"|(停一下|停下|停|打住|到此为止|闭嘴))"
                   r"(?:了[吧啦]?|吧|啦)?[。！!，,\s]*$")
_BOTH = re.compile(r"^(?:请|麻烦|那就|那|来|你们(?:两[个只位]|俩)?|你俩|两(?:个机器人|只|位)|二位)*"
                   r"(?:各自|各|每(?:人|个|只)|都|分别)(?:给我|帮我)?(?:来|出|做|画|生成|重画|绘制)"
                   r"(?:一(?:张|版|幅|个)|张|幅|个版本|一份)")
_NO_WEB = re.compile(r"(?:不(?:用|要|必)|别)(?:再)?(?:联网|上网|搜索|网搜)")
_WEB = re.compile(r"(?:请|帮我|麻烦|你)?(?:联网|上网|网搜|去网上|在网上)(?:给我|帮我|去|一下)?(?:查|搜|核实|看看)|"
                  r"(?:请|帮我|麻烦|你)(?:查|搜)(?:一下|一查|一搜)?(?:最新|实时)|"
                  r"(?:现在|今天|昨晚|昨天|今晚|最新|实时|目前).{0,24}(?:新闻|比分|赛果|赛况|几比几|汇率|股价|油价)|"
                  r"(?:比分|赛果|汇率|股价|油价).{0,12}(?:多少|如何|几比几|怎么样|现在|最新)|"
                  r"(?:现在|今天|明天|昨晚|昨天|今晚|这周).{0,20}(?:下雨[吗没嘛？?]|下雪[吗没嘛？?]|"
                  r"会不会下[雨雪]|几度|多少度|谁赢|谁夺冠|赢了[没吗]|多少比多少)")
_WEATHER_Q = re.compile(r"(?:天气|气温|天气预报|降水概率|风力).{0,15}(?:怎样|怎么样|如何|几|多少|吗|[？?])|"
                        r"(?:查|搜|报一下|预报).{0,15}(?:天气|气温)|"
                        r"^[\u4e00-\u9fffA-Za-z ·]{0,15}(?:天气|气温|天气预报)[？?。！! ]*$")
SEARCH_UNAVAILABLE = "这次没查到能核实的结果。"

STOP_REVIEW = '判断用户是否要取消或替换任务。返回 JSON {"action":"keep","target":0}。明确取消用 stop，重新指派用 replace。target 取相应编号。'


def review_stop(turn, candidates, ask):
    jobs = [{"编号": i, "任务": kind or "回复", "原话": candidate.content[:240],
             "同一位发言人": candidate.sender == turn.sender}
            for i, (kind, candidate) in enumerate(candidates, 1)]
    payload = {"机器人收到的最新消息": turn.content, "尚未完成的任务": jobs}
    decision = json.loads(ask(json.dumps(payload, ensure_ascii=False)))
    if not isinstance(decision, dict):
        return None, True
    action, index = decision.get("action"), decision.get("target")
    if action not in ("stop", "replace") or type(index) is not int or not 1 <= index <= len(candidates):
        return None, True
    return candidates[index - 1][1], action == "replace"


def stop_scope(text):
    text = _PREFIX.sub("", text.lstrip()).strip(" ，,、：:")
    match = _STOP.fullmatch(text)
    if not match:
        return None
    verb = next((word for word in match.groups() if word), "")
    if re.search("画|图|绘", verb):
        return "drawing"
    if re.search("搜|查", verb):
        return "search"
    return "all"


def wants_two_images(text, *, both_named=False):
    prefix = _PREFIX.match(text.strip())
    both_named = both_named or bool(prefix and len(set(re.findall(r"老chat|哈基米", prefix[0].casefold()))) == 2)
    parts = re.split(r"[，,。；;！!]", _PREFIX.sub("", text.strip()).lstrip(" ，,、：:"))
    for part in parts:
        part = part.strip().replace("一人画一", "各画一").replace("一人来一", "各来一")
        if _BOTH.match(part) and (both_named or re.match(r"^(?:请|麻烦|那就|那)?(?:你俩|你们|两位|两只|二位|两个机器人)", part)):
            return True
    return False


def needs_web(text, followup=False):
    if _NO_WEB.search(text):
        return False
    if re.search(r"(?:做|画|生成|改成|设计).{0,6}(?:张图|壁纸|海报|插画|表情包)|(?:找|发|搜).{0,4}一张", text):
        return False
    if followup:
        return True
    text = _PREFIX.sub("", text.lstrip()).strip(" ，,、：:")
    if re.search(r"(?:上网|联网|网上|网搜).{0,5}(?:查|搜|核实|看看)", text):
        return True
    if re.search(r"群里|群史|群聊|聊天记录|提过|说过|聊过|天气之子|天气预报员|什么是|是什么意思", text):
        return False
    if re.match(r"^(?:请|麻烦|帮我|你|给我)*(?:搜一下|搜一搜|搜索|搜搜)", text):
        return True
    if re.search(r"听说|听到|看到|刷到|看了|分享|吐槽", text) and not re.search(r"[？?]|真假|是真的|属实|核实", text):
        return False
    if re.search(r"(?:天气|下雨|下雪).{0,6}(?:真好|很好|真差|挺好|好舒服|真舒服|真糟糕)", text):
        return False
    return bool(_WEB.search(text) or _WEATHER_Q.search(text))


class WorkStopped(Exception):
    pass


class WorkControl:
    """Copies of a turn share one control across batching, model calls and sending."""
    def __init__(self):
        self.kind = None
        self.stops = set()
        self.lock = Lock()

    def stop(self, scope):
        with self.lock:
            self.stops.add(scope)

    def cancelled(self):
        with self.lock:
            return "all" in self.stops or self.kind in self.stops

    def begin(self, kind):
        with self.lock:
            self.kind = kind
            if kind in self.stops:
                self.stops.add("all")
        self.check()

    def check(self):
        if self.cancelled():
            raise WorkStopped

    @contextmanager
    def active(self):
        token = _current.set(self)
        try:
            yield
        finally:
            _current.reset(token)


def check_current(kind=None):
    task = _current.get()
    if task:
        if kind:
            task.begin(kind)
        else:
            task.check()
