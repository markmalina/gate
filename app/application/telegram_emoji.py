"""Public set names, resolved only on explicit request. Never send IDs as JSON numbers."""

import re
from typing import Any

SET_NAME = "MurMalinaHeart"
ALTS = {
    "murmalina_heart": "💚",
    "murmalina_heart_outline": "🤍",
    "murmalina_m": "Ⓜ️",
    "murmalina_signature": "💌",
    "murmalina_short_signature": "✍️",
}
HINT = (
    "Markdown custom emoji: :murmalina_heart: (original), :murmalina_heart_outline: "
    "(green outline), :murmalina_m: (raspberry script M), :murmalina_signature: "
    "(previous design), :murmalina_short_signature: (approved short signature / "
    "короткая подпись Мурмалины, one emoji). Use only on request. For separate glyphs use "
    ":murmalina_m: :murmalina_heart_outline: . Or ![💚](tg://emoji?id=ID) with the "
    "document's actual fallback. Inspect custom_emoji_id strings in preview."
)
NAME = re.compile(r":(murmalina_[a-z_]+):")
INLINE = re.compile(r"!\[([^\]\n]{1,32})\]\(tg://emoji\?id=([0-9]{1,19})\)")
type Catalog = dict[str, tuple[str, str]]


def valid_id(value: object) -> bool:
    return (isinstance(value, str) and re.fullmatch("[1-9][0-9]{0,18}", value) is not None
            and int(value) < 2**63)


# One emoji sequence, including flags, keycaps, modifiers and joined emoji.
_BASE = r"[\U0001f000-\U0001faff\u2190-\u2bff©®‼⁉™ℹ〰〽㊗㊙]"
_PART = _BASE + r"\ufe0f?[\U0001f3fb-\U0001f3ff]?"
_EMOJI = re.compile(
    rf"(?:{_PART}(?:\u200d{_PART})*|[0-9#*]\ufe0f?\u20e3|"
    r"[\U0001f1e6-\U0001f1ff]{2}|🏴[\U000e0020-\U000e007e]+\U000e007f)"
)


def valid_alt(value: object) -> bool:
    return isinstance(value, str) and len(value) <= 32 and _EMOJI.fullmatch(value) is not None


def catalog(result: Any) -> Catalog:
    """Match unique emoji associations, never mutable positions in the set."""
    if (not isinstance(result, dict) or result.get("name") != SET_NAME
            or result.get("sticker_type") != "custom_emoji"
            or not isinstance(result.get("stickers"), list)):
        return {}
    found: Catalog = {}
    for name, alt in ALTS.items():
        matches = [s for s in result["stickers"] if isinstance(s, dict)
                   and isinstance(s.get("emoji"), str)
                   and s["emoji"].rstrip("\ufe0f") == alt.rstrip("\ufe0f")]
        if len(matches) == 1:
            item = matches[0]
            key = item.get("custom_emoji_id")
            if (isinstance(key, str) and valid_id(key) and not item.get("needs_repainting")
                    and not item.get("is_animated") and not item.get("is_video")):
                found[name] = (item["emoji"], key)
    if len({key for _, key in found.values()}) != len(found):
        return {}
    return found


def match_emoji(text: str, spans: tuple[dict[str, Any], ...], result: Any) -> None:
    expected = [e for e in spans if e["type"] == "custom_emoji"]
    if not expected:
        return
    actual = result.get("entities") if isinstance(result, dict) else None
    if (not isinstance(actual, list) or result.get("text") != text
            or [e for e in actual if isinstance(e, dict) and e.get("type") == "custom_emoji"]
            != expected):
        raise RuntimeError("telegram_custom_emoji_unconfirmed")
