"""Text addressing extracted from the two-assistant QQ gateway."""
import re

NAMES = {"laochat": "老chat", "hakimi": "哈基米"}
CALL_NAME = re.compile(r"[@＠]?(老chat|哈基米)", re.I)
CALL_END = re.compile(r"$|[，,。.!！?？：:\s、～~]|在吗|在不在|你|帮|请|能|来|说|觉得|怎么看|重画|再画|画|给|绘|生成|做张|做个|别|先别|停|取消|不用|不要|这张别")
JOIN = re.compile(r"(?:[、，,\s&＆和跟与]+|(?=[@＠]))")
TAIL_CALL = re.compile(r"(?P<sep>[?？，,\s]+)[@＠]?(?P<name>老chat|哈基米)[。.!！?？～~\s]*$", re.I)
QUESTION_END = re.compile(r"(?:怎么看|怎么样|多少(?:分)?|[吗么呢])$")
GROUP_COMPARE = re.compile(r"^[\s，,、]*(?:哪个|谁更|谁比较|有什么区别)")
ROLE = {name.casefold(): role for role, name in NAMES.items()}


def called_names(text):
    """Parse clear forms of address. Ambiguous mentions go to the model."""
    rest = re.sub(r"^(?:喂|嘿)[，,\s]*", "", text.lstrip())
    roles = set()
    while match := CALL_NAME.match(rest):
        after = rest[match.end():]
        if roles and GROUP_COMPARE.match(after):
            return set()
        sep = JOIN.match(after)
        more = sep and CALL_NAME.match(after[sep.end():])
        boundary = after if match[0].startswith(("@", "＠")) else after.lstrip()
        if not (more or CALL_END.match(boundary) or (roles and after.startswith(("都", "各", "一起", "分别", "两位")))):
            break
        if boundary.startswith(("说过", "说的", "说完", "说自己")):
            break
        roles.add(ROLE[match[1].casefold()])
        if not more:
            break
        rest = after[sep.end():]
    if not roles:
        tail = TAIL_CALL.search(text)
        if tail:
            lead = text[:tail.start()].rstrip()
            if lead and ("?" in tail["sep"] or "？" in tail["sep"] or QUESTION_END.search(lead)):
                roles.add(ROLE[tail["name"].casefold()])
    return roles
