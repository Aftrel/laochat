"""QQ reply metadata. Public message IDs and group indexes are different namespaces."""
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class QQReference:
    own_index: str | None
    message_id: str | None
    group_index: str | None
    preview: str | None


def identifier(value):
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        text = str(value).strip()
        if 0 < len(text) <= 512:
            return text
    return None


def quoted_element(message):
    elements = message.get("msg_elements")
    if (message.get("message_type") in (103, "103") and isinstance(elements, list)
            and elements and isinstance(elements[0], dict)):
        return elements[0]
    return {}


def parse_reference(message):
    scene = message.get("message_scene") or {}
    indices = {}
    entries = scene.get("ext") if isinstance(scene, dict) else ()
    for entry in entries or ():
        if isinstance(entry, str):
            match = re.fullmatch(r"(msg_idx|ref_msg_idx|msgIdx|refMsgIdx)[=:](.{1,160})", entry)
            if match:
                indices[match[1]] = match[2]
    # QQ's send receipt exposes the newly posted message's index in ext_info.
    receipt = message.get("ext_info") or {}
    sent_index = identifier(receipt.get("ref_idx")) if isinstance(receipt, dict) else None
    own = indices.get("msg_idx") or indices.get("msgIdx") or sent_index
    reference = message.get("message_reference")
    public = identifier(reference.get("message_id")) if isinstance(reference, dict) else None
    index = indices.get("ref_msg_idx") or indices.get("refMsgIdx")
    preview = None
    if message.get("message_type") in (103, "103"):
        element = quoted_element(message)
        index = identifier(element.get("msg_idx")) or index
        text = element.get("content")
        # Empty string still denotes a QQ reply whose source is unavailable.
        preview = text[:1000] if isinstance(text, str) else ""
        if not preview and element.get("attachments"):
            preview = "[引用消息含附件]"
    return QQReference(own, public, index, preview)


def message_indices(message):
    """Compatibility with attachment routing, which also accepts a single reference key."""
    ref = parse_reference(message)
    element_index = identifier(quoted_element(message).get("msg_idx"))
    return ref.own_index, element_index or ref.message_id or ref.group_index
