"""Public set names, resolved only on explicit request. Never send IDs as JSON numbers."""

import re
from collections import Counter
from dataclasses import dataclass
from typing import Any, TypeGuard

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
    "document's actual fallback. Discover new art via gate_emoji_catalog, use "
    ":murmalina_✍️: for a unique fallback or :murmalina_id_ID: for an exact pack ID. "
    "Use gate_emoji_bind only on explicit request. Inspect IDs in preview."
)
INLINE = re.compile(r"!\[([^\]\n]{1,32})\]\(tg://emoji\?id=([0-9]{1,19})\)")
type Catalog = dict[str, tuple[str, str]]


def valid_id(value: object) -> TypeGuard[str]:
    return (isinstance(value, str) and re.fullmatch("[1-9][0-9]{0,18}", value) is not None
            and int(value) < 2**63)


# One emoji sequence, including flags, keycaps, modifiers and joined emoji.
_BASE = r"[\U0001f000-\U0001faff\u2190-\u2bff©®‼⁉™ℹ〰〽㊗㊙]"
_PART = _BASE + r"\ufe0f?[\U0001f3fb-\U0001f3ff]?"
_EMOJI = re.compile(
    rf"(?:{_PART}(?:\u200d{_PART})*|[0-9#*]\ufe0f?\u20e3|"
    r"[\U0001f1e6-\U0001f1ff]{2}|🏴[\U000e0020-\U000e007e]+\U000e007f)"
)


def valid_alt(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and len(value) <= 32 and _EMOJI.fullmatch(value) is not None


NAME = re.compile(rf":(murmalina_(?:[a-z0-9_]+|{_EMOJI.pattern})):")
ALIAS = r"murmalina_[a-z][a-z0-9_]{0,47}"


def assignable(name: object) -> bool:
    return (isinstance(name, str) and re.fullmatch(ALIAS, name) is not None
            and name not in ALTS and not name.startswith("murmalina_id_"))


def normalized(alt: str) -> str:
    return alt.replace("\ufe0f", "")


@dataclass(frozen=True)
class Pack:
    documents: dict[str, str]
    unique: dict[str, str]
    skipped: int

    def resolve(self, name: str, bindings: dict[str, str]) -> tuple[str, str] | None:
        if name in ALTS:
            key = self.unique.get(normalized(ALTS[name]))
        elif name.startswith("murmalina_id_"):
            key = name.removeprefix("murmalina_id_")
        elif assignable(name):
            key = bindings.get(name)
        else:
            key = self.unique.get(normalized(name.removeprefix("murmalina_")))
        if key and key in self.documents:
            return self.documents[key], key
        return None


def parse_pack(result: Any) -> Pack | None:
    """Never collapse duplicate associations, including unsupported variants."""
    if (not isinstance(result, dict) or result.get("name") != SET_NAME
            or result.get("sticker_type") != "custom_emoji"
            or not isinstance(result.get("stickers"), list)):
        return None
    rows = result["stickers"]
    ids: Counter[str] = Counter()
    alts: Counter[str] = Counter()
    ready = {}
    for item in rows:
        if not isinstance(item, dict):
            continue
        key, alt = item.get("custom_emoji_id"), item.get("emoji")
        if valid_id(key):
            ids[key] += 1
        if valid_alt(alt):
            alts[normalized(alt)] += 1
        if (valid_id(key) and valid_alt(alt)
                and all(item.get(f, False) is False for f in (
                    "needs_repainting", "is_animated", "is_video",
                ))):
            ready[key] = alt
    docs = {k: a for k, a in ready.items() if ids[k] == 1}
    unique = {normalized(a): k for k, a in docs.items() if alts[normalized(a)] == 1}
    return Pack(docs, unique, len(rows) - len(docs))


def catalog(result: Any) -> Catalog:
    """Backward-compatible inventory of the original names."""
    pack = parse_pack(result)
    if pack is None:
        return {}
    return {name: pair for name in ALTS if (pair := pack.resolve(name, {}))}


def match_emoji(text: str, spans: tuple[dict[str, Any], ...], result: Any) -> None:
    expected = [e for e in spans if e["type"] == "custom_emoji"]
    if not expected:
        return
    actual = result.get("entities") if isinstance(result, dict) else None
    if (not isinstance(actual, list) or result.get("text") != text
            or [e for e in actual if isinstance(e, dict) and e.get("type") == "custom_emoji"]
            != expected):
        raise RuntimeError("telegram_custom_emoji_unconfirmed")
