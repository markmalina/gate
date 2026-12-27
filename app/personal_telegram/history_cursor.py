"""Typed per-peer cursor state and compatibility decoding."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.history_contract import (
    _MAX_PEERS,
    _REFERENCE_TTL,
    HistoryQuery,
    HistoryTarget,
    InboxSource,
    ResolvedHistory,
)
from app.personal_telegram.rx_operations import RxTokens


@dataclass(slots=True)
class HistoryPosition:
    snapshot: int
    boundary: int
    exhausted: bool = False


@dataclass(slots=True)
class HistoryStream:
    dialog: ResolvedHistory
    position: HistoryPosition
    rows: list[Any]
    ends: bool
    index: int = 0

    def head(self) -> Any | None:
        if self.index < len(self.rows):
            return self.rows[self.index]
        return None

    def advance(self, message_id: int) -> None:
        self.position.boundary = message_id
        self.index += 1
        if self.index == len(self.rows) and self.ends:
            self.position.exhausted = True


type MessageOrder = tuple[datetime, int, int]


@dataclass(slots=True)
class InboxScan:
    snapshot_at: datetime
    timezone: str
    after_ref: str | None
    after: MessageOrder | None = None
    sources: list[InboxSource] | None = None
    matched: int = 0
    item_refs: list[str] = field(default_factory=list)

    def restore(self, data: dict[str, Any]) -> None:
        self.snapshot_at = datetime.fromisoformat(data["at"])
        self.timezone = data["timezone"]
        self.after_ref = data["after_ref"]
        after = data["after"]
        if after is not None:
            self.after = (datetime.fromisoformat(after[0]), after[1], after[2])
        self.sources = [InboxSource.model_validate(source) for source in data["sources"]]

    def dump(self) -> dict[str, Any]:
        assert self.sources is not None
        return {
            "at": self.snapshot_at.isoformat(),
            "timezone": self.timezone,
            "after_ref": self.after_ref,
            "after": [self.after[0].isoformat(), *self.after[1:]] if self.after else None,
            "sources": [source.model_dump(mode="json") for source in self.sources],
        }


def _continuation(
    tokens: RxTokens, query: HistoryQuery, now: int, purpose: str, inbox: InboxScan | None,
) -> tuple[HistoryQuery, list[HistoryTarget], list[HistoryPosition], int, int, int, int, str]:
    assert query.cursor is not None
    try:
        data = tokens.decode(query.cursor)
        if not 0 <= now - data["at"] <= _REFERENCE_TTL:
            raise ValueError("Expired")
        extended = data["filter"].get("continue_scan", False)
        if data["purpose"] != (purpose.removesuffix("v1") + "v2" if extended else purpose):
            raise ValueError("Wrong scope")
        if extended and (data["step"] not in {"page", "resume"}
                         or (data["step"] == "resume") != (data["scanned"] == 0)):
            raise ValueError("Invalid transition")
        targets = [HistoryTarget.load(x) for x in data["targets"]]
        positions = [HistoryPosition(*x) for x in data["positions"]]
        if not 1 <= len(targets) == len(positions) <= _MAX_PEERS:
            raise ValueError("Invalid stream count")
        restored = HistoryQuery.model_validate({
            **data["filter"], "peer_ref": "restored",
            "page_size": query.page_size if "page_size" in query.model_fields_set else data["size"],
        })
        if inbox is not None:
            inbox.restore(data["inbox"])
            if inbox.sources is None or len(inbox.sources) != len(targets):
                raise ValueError("Invalid inbox source count")
        return (restored, targets, positions, data["scanned"], data["emitted"], data["at"],
                data.get("previous", 0), data.get("visibility", "unverified"))
    except (CommandRuntimeError, KeyError, TypeError, ValueError):
        raise CommandRuntimeError("history_cursor_invalid_or_expired") from None
