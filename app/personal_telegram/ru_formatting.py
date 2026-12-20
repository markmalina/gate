"""One checked UTF-16 representation for RU previews, dispatch and exact reads."""

from typing import Any, Literal

from pydantic import Field, StrictInt, ValidationError

from app.application.telegram_formatting import FormattingError, compile_text, validate_entities
from app.personal_telegram.rx_contract import RxInput
from app.personal_telegram.rx_telegram import _ENTITY_NAMES

type TextFormat = Literal["plain", "markdown", "entities", "rich_text"]
type Mark = Literal["bold", "italic", "underline", "strikethrough", "spoiler", "code"]
type Entities = tuple[dict[str, Any], ...]
_NAMES = {**_ENTITY_NAMES, "custom_emoji": "MessageEntityCustomEmoji",
          "underline": "MessageEntityUnderline",
          "strikethrough": "MessageEntityStrike"}
_KINDS = {name: kind for kind, name in _NAMES.items()}


class TextEntity(RxInput):
    type: Literal[Mark, "text_link", "pre", "blockquote", "custom_emoji"]
    custom_emoji_id: str | None = Field(default=None, pattern=r"^[1-9][0-9]{0,18}$")
    offset: StrictInt = Field(ge=0, le=4096, description="UTF-16 code units")
    length: StrictInt = Field(gt=0, le=4096, description="UTF-16 code units")
    url: str | None = Field(default=None, max_length=2048)
    language: str | None = Field(default=None, max_length=64)


class RichRun(RxInput):
    custom_emoji_id: str | None = Field(default=None, pattern=r"^[1-9][0-9]{0,18}$")
    text: str = Field(min_length=1, max_length=4096)
    marks: list[Mark] = Field(default_factory=list, max_length=6)
    url: str | None = Field(default=None, max_length=2048)


class RichBlock(RxInput):
    type: Literal["paragraph", "heading", "bullet", "numbered", "blockquote"]
    runs: list[RichRun] = Field(min_length=1, max_length=100)


def _rich(blocks: list[RichBlock]) -> tuple[str, Entities]:
    parts: list[str] = []
    entities: list[dict[str, Any]] = []
    offset = number = 0

    def append(value: str) -> None:
        nonlocal offset
        offset += len(value.encode("utf-16-le", errors="surrogatepass")) // 2
        if offset > 4096:
            raise FormattingError("text_too_long", "Rich Text exceeds 4096 UTF-16 units")
        parts.append(value)

    for i, block in enumerate(blocks):
        if i:
            same_list = block.type in {"bullet", "numbered"} and blocks[i-1].type == block.type
            append("\n" if same_list else "\n\n")
        number = number + 1 if block.type == "numbered" else 0
        if number:
            append(f"{number}. ")
        elif block.type == "bullet":
            append("• ")
        start = offset
        for run in block.runs:
            at = offset
            append(run.text)
            span = {"offset": at, "length": offset - at}
            if run.custom_emoji_id is not None:
                entities.append({
                    "type": "custom_emoji", **span, "custom_emoji_id": run.custom_emoji_id,
                })
            for mark in run.marks:
                if block.type != "heading" or mark != "bold":
                    entities.append({"type": mark, **span})
            if run.url is not None:
                entities.append({"type": "text_link", **span, "url": run.url})
        if block.type in {"heading", "blockquote"}:
            kind = "bold" if block.type == "heading" else "blockquote"
            entities.append({"type": kind, "offset": start, "length": offset - start})
    text = "".join(parts)
    compile_text(text)  # Same Unicode and message limits as the literal route.
    return text, validate_entities(text, entities)


def render(
    mode: TextFormat, text: str | None, entities: list[TextEntity] | None,
    rich_text: list[RichBlock] | None,
) -> tuple[str, Entities]:
    if mode == "rich_text":
        if not rich_text or text is not None or entities is not None:
            raise FormattingError("invalid_rich_text", "Use rich_text blocks alone, without text")
        body, spans = _rich(rich_text)
    else:
        if text is None or rich_text is not None or (mode == "entities") != (entities is not None):
            raise FormattingError(
                "invalid_text_format", "Supply text, plus entities only for text_format=entities",
            )
        preview = compile_text(text, "plain" if mode == "entities" else mode)
        body, spans = preview.text, preview.entities
        if entities is not None:
            spans = validate_entities(body, [e.model_dump(exclude_none=True) for e in entities])
    if any(len(span.get("url", "")) > 2048 for span in spans):
        raise FormattingError("invalid_link", "Link exceeds 2048 characters")
    return body, ordered(spans)


def ordered(spans: Entities) -> Entities:
    return tuple(sorted(spans, key=lambda e: (e["offset"], -e["length"], e["type"])))


def native(spans: Entities) -> list[Any]:
    from telethon.tl import types  # type: ignore[import-untyped]

    result = []
    for span in spans:
        kind = span["type"]
        fields = {k: v for k, v in span.items() if k != "type"}
        if kind == "custom_emoji":
            fields["document_id"] = int(fields.pop("custom_emoji_id"))
        if kind == "pre":
            fields.setdefault("language", "")
        result.append(getattr(types, _NAMES[kind])(**fields))
    return result


def observed(row: Any) -> Entities:
    result = []
    for entity in getattr(row, "entities", None) or ():
        kind = _KINDS.get(type(entity).__name__)
        if not kind:
            continue  # Ignore Telegram's own detected URLs, mentions, phone numbers, etc.
        span = {"type": kind, "offset": entity.offset, "length": entity.length}
        if kind == "custom_emoji":
            span["custom_emoji_id"] = str(entity.document_id)
        if kind == "text_link":
            span["url"] = entity.url
        elif kind == "pre" and entity.language:
            span["language"] = entity.language
        result.append(span)
    return ordered(tuple(result))


def format_error(exc: ValidationError) -> str | None:
    """Only schema field names, indices and fixed diagnostics may leave validation."""
    for error in exc.errors(include_input=False, include_url=False):
        reason = error.get("ctx", {}).get("error")
        if isinstance(reason, FormattingError):
            if reason.message == "Link URL is invalid":
                return "Invalid link. Supply an absolute HTTP or HTTPS URL with a host."
            return reason.message
        loc = error["loc"]
        if loc and loc[0] in {"text_format", "entities", "rich_text", "text"}:
            path = ".".join(str(k) for k in loc if isinstance(k, int) or k in {
                "text_format", "rich_text", "entities", "runs", "type", "marks",
                "text", "offset", "length", "language", "url", "custom_emoji_id",
            })
            if error["type"] == "extra_forbidden":
                return f"{path}: unsupported field"
            return f"{path}: {error['msg']}"
    return None
