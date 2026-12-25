"""C24. Owner-visible bot content. A description never authorizes an action."""

import re
from typing import Any
from urllib.parse import urlsplit

from pydantic import Field

from app.personal_telegram.rx_contract import RxInput

_KEYBOARDS = {
    "ReplyInlineMarkup": "inline", "ReplyKeyboardMarkup": "reply",
    "ReplyKeyboardHide": "hide", "ReplyKeyboardForceReply": "force_reply",
}
_BUTTONS = {
    "KeyboardButton": "text", "KeyboardButtonCallback": "callback",
    "KeyboardButtonUrl": "url", "KeyboardButtonUrlAuth": "url_auth",
    "KeyboardButtonWebView": "web_app", "KeyboardButtonSimpleWebView": "simple_web_app",
    "KeyboardButtonRequestPhone": "phone", "KeyboardButtonRequestGeoLocation": "location",
    "KeyboardButtonRequestPeer": "peer", "KeyboardButtonRequestPoll": "poll",
    "KeyboardButtonSwitchInline": "switch_inline", "KeyboardButtonBuy": "payment",
    "KeyboardButtonGame": "game", "KeyboardButtonCopy": "copy",
    "KeyboardButtonUserProfile": "profile",
}
_LINK = re.compile(r"(?i)(?:https?://|tg://|www\.)[^\s<>]+")
# Only plain, short public paths are displayed. Query, fragment, credentials,
# invites, high entropy paths and non-web protocols stay inside the worker.
_PATH = re.compile(r"(?:/[a-zA-Z][a-zA-Z_-]{0,20}){0,6}/?")
_SENSITIVE = re.compile(
    r"(?i)(?:auth|grant|access|login|invite|reset|secret|token|redeem|verify|magic|joinchat)"
)


class Destination(RxInput):
    origin: str | None = None
    url: str | None = None
    withheld: bool = True


class Button(RxInput):
    row: int
    column: int
    label: str
    kind: str
    action: str
    destination: Destination | None = None


class Span(RxInput):
    kind: str
    offset: int
    length: int
    destination: Destination | None = None
    language: str | None = None
    collapsed: bool = False


class BotContent(RxInput):
    keyboard: str
    single_use: bool = False
    selective: bool = False
    persistent: bool = False
    buttons: list[Button] = Field(default_factory=list, max_length=100)
    spans: list[Span] = Field(default_factory=list, max_length=100)
    incomplete: bool = False
    offsets_match_text: bool = True


def destination(value: str) -> Destination:
    if len(value) > 4096 or re.search(r"[\s\\\x00-\x1f\x7f]", value):
        return Destination()
    try:
        parts = urlsplit(value)
        if (parts.scheme not in {"https", "http"} or not parts.hostname
                or parts.netloc.lower() != parts.hostname
                or not re.fullmatch(r"[a-z0-9.-]{1,253}", parts.hostname)):
            return Destination()
    except ValueError:
        return Destination()
    origin = parts.scheme + "://" + parts.hostname
    if ("?" in value or "#" in value or not _PATH.fullmatch(parts.path)
            or _SENSITIVE.search(parts.path)):
        return Destination(origin=origin)
    return Destination(origin=origin, url=value, withheld=False)


def visible_text(body: str) -> str:
    def clean(match: re.Match[str]) -> str:
        value = match.group()
        shown = destination("https://" + value if value.startswith("www.") else value)
        return value if shown.url else (shown.origin or "") + "[…]"

    return _LINK.sub(clean, body)


def ordinary_callback(button: Any) -> bool:
    # Gate delivery, consent and pilot controls have their own approval routes.
    data = getattr(button, "data", None)
    return bool(isinstance(data, bytes) and 0 < len(data) <= 64
                and not getattr(button, "requires_password", False)
                and not data.startswith((b"gate:", b"beta:", b"b1:", b"b2:", b"b3:")))


def describe(row: Any, raw: str, content: str) -> BotContent:
    markup = getattr(row, "reply_markup", None)
    keyboard = _KEYBOARDS.get(type(markup).__name__, "unknown" if markup else "none")
    result = BotContent(
        keyboard=keyboard, single_use=bool(getattr(markup, "single_use", False)),
        selective=bool(getattr(markup, "selective", False)),
        persistent=bool(getattr(markup, "persistent", False)),
        incomplete=keyboard == "unknown" or raw != content,
        offsets_match_text=raw == content,
    )
    for i, line in enumerate(getattr(markup, "rows", ())):
        for j, button in enumerate(line.buttons):
            if len(result.buttons) == 100:
                result.incomplete = True
                break
            kind = _BUTTONS.get(type(button).__name__, "unsupported")
            if kind == "callback" and getattr(button, "requires_password", False):
                kind = "password_callback"
            dest = destination(button.url) if kind == "url" else None
            action = {"text": "send_label", "callback": "callback",
                      "url": "review_link"}.get(kind, "stop")
            if dest is not None and dest.withheld:
                action = "restricted_link"
            label = str(getattr(button, "text", ""))
            if (kind == "callback" and not ordinary_callback(button)) or (
                kind in {"callback", "text"} and (not label.strip() or visible_text(label) != label)
            ):
                action = "stop"
            if len(label) > 256 or kind == "unsupported":
                result.incomplete = True
                action = "stop"
            result.buttons.append(Button(
                row=i, column=j, label=visible_text(label)[:256], kind=kind,
                destination=dest, action=action,
            ))
    utf16 = raw.encode("utf-16-le", "surrogatepass")
    for item in getattr(row, "entities", None) or ():
        if len(result.spans) == 100:
            result.incomplete = True
            break
        start, length = item.offset, item.length
        if start < 0 or length < 1 or start + length > min(4096, len(utf16) // 2):
            result.incomplete = True
            continue
        kind = type(item).__name__.removeprefix("MessageEntity")
        target = None
        if kind == "TextUrl":
            target = destination(item.url)
        elif kind == "Url":
            piece = utf16[start * 2:(start + length) * 2]
            target = destination(piece.decode("utf-16-le", "replace"))
        # Offsets refer to the unmodified Telegram string, never apply them to redacted text.
        result.spans.append(Span(
            kind=kind, offset=start, length=length, destination=target,
            language=visible_text(item.language)[:64] if kind == "Pre" and item.language else None,
            collapsed=bool(getattr(item, "collapsed", False)),
        ))
    return result
