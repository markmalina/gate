"""Common validation and immutable preview interface for the Telegram compilers."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Any, NoReturn
from urllib.parse import urlsplit


class FormattingError(ValueError):
    """Safe, bounded error containing no source text or recipient data."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _fail(message: str, code: str = "invalid_formatting") -> NoReturn:
    raise FormattingError(code, message)


def _unicode(text: str) -> None:
    if any(0xD800 <= ord(c) <= 0xDFFF or c == "\x00" for c in text):
        _fail("Text contains invalid Unicode or a NUL character")


@dataclass(frozen=True, slots=True)
class FormattingPreview:
    source_text: str
    text: str
    text_format: str
    converter_version: str
    entities: tuple[dict[str, Any], ...]
    payload_sha256: str

    def to_dict(self) -> dict[str, object]:
        return {
            "source_text": self.source_text,
            "text": self.text,
            "text_format": self.text_format,
            "converter_version": self.converter_version,
            "entities": deepcopy(list(self.entities)),
            "payload_sha256": self.payload_sha256,
        }


def _url(url: str) -> None:
    _unicode(url)
    if not url or any(c.isspace() or ord(c) < 32 for c in url):
        _fail("Links require a valid HTTP or HTTPS URL")
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            _fail("Links require a valid HTTP or HTTPS URL")
        _port = parsed.port
    except ValueError as exc:
        raise FormattingError("invalid_formatting", "Link URL is invalid") from exc
