"""Explicit typed context objects passed through the QQ message dispatch pipeline."""
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Optional
from work_control import WorkControl


class ReplyAction(Enum):
    READ_HISTORY = "read_group_history"
    SILENT = "stay_silent"


HISTORY_INSTRUCTION = '当需要查阅本群存档时，调用 read_group_history。'
NAME_INSTRUCTION = '对方未向你提问时，可调用 stay_silent。'


@dataclass(frozen=True)
class AddressInfo:
    """Resolved mention and wake-word addressing for an incoming QQ message."""
    native_mention: bool = False
    targets: frozenset = frozenset()
    unknown_bot: bool = False
    display_text: str = ""
    mentioned_names: frozenset = frozenset()

    def __iter__(self):
        return iter((self.native_mention, self.targets, self.unknown_bot, self.display_text))


@dataclass
class RoutePlan:
    """Routing decision produced during dispatch before history persistence and execution."""
    direct: bool = False
    waiting_for_peer: bool = False
    has_file_request: bool = False
    files: tuple = ()
    drawing_request: bool = False
    separate_drawings: bool = False
    web_image_request: bool = False
    previous_drawing: Optional[str] = None
    require_redraw: bool = False
    weather_followup: bool = False


@dataclass
class TurnContext:
    """Typed runtime context for a single incoming group turn (human or synced peer)."""
    group_openid: str
    message_id: str
    sender: str = "未知"
    content: str = ""
    raw: dict = field(default_factory=dict)

    # Addressing & peer turn-taking coordination
    qq_mentioned: bool = False
    explicit_call: bool = False
    name_candidate: bool = False
    answer_started: bool = False
    turn_since: Optional[float] = None
    turn_signature: str = ""
    from_peer: Optional[str] = None
    log_mid: Optional[str] = None

    # Media & async enrichment
    has_image: bool = False
    voice_unreadable: bool = False
    picture_jobs: tuple = ()
    has_audio_file: bool = False
    sound_jobs: dict = field(default_factory=dict, repr=False)
    edit_candidates: tuple = ()
    reply_pictures: tuple = field(default=(), repr=False)
    can_request_drawing: bool = False

    # Routing & ambient pacing
    route: RoutePlan = field(default_factory=RoutePlan)
    task: WorkControl = field(default_factory=WorkControl, compare=False, repr=False)
    arrived: float = 0.0

    @property
    def log_id(self):
        return self.log_mid or self.message_id

    @property
    def author(self):
        author = self.raw.get("author")
        if isinstance(author, dict):
            return author
        return {"id": self.sender} if self.sender else {}

    @property
    def message_reference_id(self):
        ref = self.raw.get("message_reference")
        return ref.get("message_id") if isinstance(ref, dict) else None

    def with_route(self, **changes):
        return replace(self, route=replace(self.route, **changes))

    def with_ambient(self, *, content, arrived):
        return replace(self, content=content, arrived=arrived)


def ensure_turn(message):
    """Accept either a TurnContext or a legacy QQ message dict at public boundaries."""
    if isinstance(message, TurnContext):
        return message
    if not isinstance(message, dict):
        raise TypeError("Expected TurnContext or dict")
    author = message.get("author") or {}
    sender = author.get("member_openid") or author.get("id") or "未知"
    has_files = "_files" in message
    files = tuple(message["_files"]) if has_files and message["_files"] is not None else ()
    route = RoutePlan(
        direct=bool(message.get("_explicit_call") or has_files or message.get("_drawing_request")
                    or message.get("_web_image_request") or message.get("_previous_drawing")
                    or message.get("_weather_followup")),
        has_file_request=has_files,
        files=files,
        drawing_request=bool(message.get("_drawing_request")),
        web_image_request=bool(message.get("_web_image_request")),
        previous_drawing=message.get("_previous_drawing"),
        require_redraw=bool(message.get("_require_redraw")),
        weather_followup=bool(message.get("_weather_followup")),
    )
    return TurnContext(
        group_openid=message.get("group_openid", ""),
        message_id=message.get("id", ""),
        sender=sender,
        content=message.get("content", "") or "",
        raw=message,
        qq_mentioned=bool(message.get("_qq_mentioned")),
        explicit_call=bool(message.get("_explicit_call")),
        turn_since=message.get("_turn_since"),
        turn_signature=message.get("_turn_signature") or "",
        from_peer=message.get("_from_peer"),
        log_mid=message.get("_log_mid"),
        has_image=bool(message.get("_has_image")),
        voice_unreadable=bool(message.get("_voice_unreadable")),
        picture_jobs=tuple(message.get("_picture_jobs") or ()),
        edit_candidates=tuple(message.get("_edit_candidates") or ()),
        can_request_drawing=bool(message.get("_can_request_drawing")),
        route=route,
        arrived=float(message.get("_arrived") or 0.0),
    )
