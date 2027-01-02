"""Bounded, owner-scoped dialog discovery. Never projects messages."""

from __future__ import annotations

import base64
import logging
import struct
import unicodedata
import zlib
from datetime import UTC, datetime
from re import fullmatch
from typing import Any, Literal

from pydantic import AwareDatetime, Field, ValidationError, field_validator, model_validator

from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.group_telegram import TelegramOwnerGroup
from app.personal_telegram.rx_contract import RX, RxInput
from app.personal_telegram.rx_operations import RxTokens

DIALOGS_TOOL = "gate_personal_ru_dialogs"
DIALOGS_PATH = "/gate-m/personal/ru-dialogs"
CONTROL_GROUP_TITLE = "Gate 924 — RU и BY"
SAVED_LABEL = "Избранное"
BY_LABEL = "Мой аккаунт BY"
SCAN_SIZE = 50
SCAN_LIMIT = 400
SNAPSHOT_SECONDS = 1800

DialogKind = Literal["saved", "person", "bot", "group", "supergroup", "channel"]
Folder = Literal["main", "archive"]
Coverage = Literal["complete", "more", "scan_limit", "telegram_changed"]


class DialogQuery(RxInput):
    continue_scan: bool = Field(default=False, strict=True)
    query: str | None = Field(default=None, min_length=1, max_length=128)
    kind: DialogKind | None = None
    folder: Literal["all", "main", "archive"] = "all"
    page_size: int = Field(default=10, ge=1, le=20)
    cursor: str | None = Field(default=None, min_length=1, max_length=32000)
    peer_ref: str | None = Field(default=None, min_length=1, max_length=1600)
    owner_view: bool = False

    @model_validator(mode="after")
    def validate_selection(self) -> DialogQuery:
        if self.query is not None and not normalize(self.query).strip():
            raise ValueError("A search query must contain a name")
        if self.continue_scan and (self.cursor or self.peer_ref):
            raise ValueError("Choose continuation mode on the first scan only")
        if self.cursor is not None and self.peer_ref is not None:
            raise ValueError("Choose either a page or one target")
        if self.peer_ref is not None and (
            self.query is not None or self.kind is not None or self.folder != "all"
        ):
            raise ValueError("Select the peer reference by itself")
        return self

    def filters(self) -> dict[str, Any]:
        filters: dict[str, Any] = {
            "query": normalize(self.query) if self.query else None,
            "kind": self.kind,
            "folder": self.folder,
        }
        if self.owner_view:
            filters["owner_view"] = True
        return filters


class CatalogEntry(RxInput):
    kind: DialogKind
    folder: Folder | None
    label: str | None = Field(max_length=128)

    @field_validator("label")
    @classmethod
    def enrolled_label(cls, label: str | None) -> str | None:
        if label not in {None, SAVED_LABEL, BY_LABEL, RX, CONTROL_GROUP_TITLE}:
            raise ValueError("A catalog label must be an enrolled control label")
        return label


class DialogCard(CatalogEntry):
    peer_ref: str = Field(max_length=1600)


class OwnerDialogCard(DialogCard):
    display_name: str | None = Field(max_length=64)
    username: str | None = Field(max_length=32)
    last_activity_at: AwareDatetime | None
    latest_is_outgoing: bool | None


class DialogPage(RxInput):
    state: Literal["ok", "selected"]
    as_of: AwareDatetime
    coverage: Coverage
    order: Literal["telegram_main_then_archive"] = "telegram_main_then_archive"
    items: list[OwnerDialogCard | DialogCard] = Field(max_length=20)
    next_cursor: str | None = Field(max_length=32000)
    scanned: int = Field(ge=0, le=SCAN_LIMIT)
    resume_cursor: str | None = Field(default=None, max_length=32000, exclude_if=lambda x: not x)
    scanned_total: int | None = Field(default=None, ge=0, exclude_if=lambda x: x is None)
    catalog_rpc_count: int = Field(ge=0, le=2)


def normalize(value: str) -> str:
    # Voice transcription often varies dash characters, whitespace and е/ё.
    value = unicodedata.normalize("NFKC", value).casefold().replace("ё", "е")
    return " ".join(
        "".join(" " if unicodedata.category(char) == "Pd" else char for char in value).split()
    )


def _classify(entity: Any, owner_id: int) -> DialogKind | None:
    from telethon.tl import types  # type: ignore[import-untyped]

    if isinstance(entity, types.User) and not entity.deleted:
        if entity.id == owner_id:
            return "saved"
        return "bot" if entity.bot else "person"
    if isinstance(entity, types.Chat):
        return "group" if not (entity.left or entity.deactivated or entity.migrated_to) else None
    if isinstance(entity, types.Channel) and not entity.left:
        if entity.megagroup or entity.gigagroup:
            return "supergroup"
        if entity.broadcast:
            return "channel"
    return None


def _public_label(
    kind: DialogKind, entity: Any, by_id: int | None, bot_id: int | None,
) -> str | None:
    if kind == "saved":
        return SAVED_LABEL
    if kind == "person" and entity.id == by_id:
        return BY_LABEL
    if kind == "bot" and entity.id == bot_id:
        return RX
    return None


def _dialog_name(kind: DialogKind, entity: Any) -> str:
    if kind in {"saved", "person", "bot"}:
        return " ".join(value for value in (entity.first_name, entity.last_name) if value)
    return str(entity.title)


def _matches_name(search: str, kind: DialogKind, entity: Any, label: str | None) -> bool:
    name = _dialog_name(kind, entity)
    username = getattr(entity, "username", None)
    return any(
        search in normalize(value)
        for value in (label, name, username, f"@{username}" if username else None)
        if value
    )


def _owner_metadata(
    kind: DialogKind, entity: Any, latest: Any, *, include_channel_names: bool,
) -> list[Any] | None:
    from telethon.tl import types

    if kind not in {"person", "bot", "group", "supergroup"} and not (
        kind == "channel" and include_channel_names
    ):
        return None
    name = " ".join(_dialog_name(kind, entity).split())
    # Metadata also travels in a bounded opaque cursor.
    name = name[:64].encode()[:96].decode(errors="ignore")
    username = getattr(entity, "username", None)
    if not isinstance(username, str) or not fullmatch(r"[A-Za-z0-9_]{1,32}", username):
        username = None
    date = getattr(latest, "date", None)
    if not isinstance(date, datetime) or date.utcoffset() is None:
        return [name or None, username, None, None]
    outgoing = bool(latest.out) if isinstance(latest, types.Message) else None
    return [name or None, username, int(date.timestamp()), outgoing]


def _owner_card(card: DialogCard, metadata: list[Any] | None) -> DialogCard:
    if metadata is None:
        return card
    name, username, latest, outgoing = metadata
    return OwnerDialogCard(
        **card.model_dump(), display_name=name, username=username,
        last_activity_at=datetime.fromtimestamp(latest, UTC) if latest is not None else None,
        latest_is_outgoing=outgoing,
    )


def _message_key(peer: Any, message_id: int) -> tuple[int, int]:
    from telethon import utils  # type: ignore[import-untyped]

    # A pagination anchor must match both the message and its exact dialog.
    return utils.get_peer_id(peer), message_id


def _get_offset_peer(data: list[Any] | None) -> Any:
    from telethon.tl import types

    if data is None:
        return types.InputPeerEmpty()
    kind, peer_id, access_hash = data
    if kind == "user":
        return types.InputPeerUser(peer_id, access_hash)
    if kind == "channel":
        return types.InputPeerChannel(peer_id, access_hash)
    if kind == "chat":
        return types.InputPeerChat(peer_id)
    return types.InputPeerSelf()


def _offset_from_page(
    dialogs: list[Any], messages: list[Any], entities: dict[int, Any],
) -> list[Any] | None:
    from telethon import utils
    from telethon.tl import types

    dates = {
        _message_key(message.peer_id, message.id): message.date
        for message in messages
        if isinstance(message, (types.Message, types.MessageService))
    }
    for dialog in reversed(dialogs):
        if dialog.pinned:
            continue
        date = dates.get(_message_key(dialog.peer, dialog.top_message))
        entity = entities.get(utils.get_peer_id(dialog.peer))
        if date is None or entity is None:
            continue
        try:
            peer = utils.get_input_peer(entity)
        except (TypeError, ValueError):
            continue
        anchor = [dialog.top_message, int(date.timestamp())]
        if isinstance(peer, types.InputPeerUser):
            return [*anchor, ["user", peer.user_id, peer.access_hash]]
        if isinstance(peer, types.InputPeerChannel):
            return [*anchor, ["channel", peer.channel_id, peer.access_hash]]
        if isinstance(peer, types.InputPeerChat):
            return [*anchor, ["chat", peer.chat_id, 0]]
        if isinstance(peer, types.InputPeerSelf):
            return [*anchor, ["self", 0, 0]]
    return None


def _seal(state: dict[str, Any], tokens: RxTokens, resume: bool) -> str:
    if state["purpose"] == "ru-dialog-page-v2":
        # Exact signed peer IDs, including type. No probabilistic deduplication.
        raw = b"".join(struct.pack(">q", peer) for peer in state["seen"])
        compact = base64.b64encode(zlib.compress(raw)).decode()
        state = {**state, "seen": compact, "step": "resume" if resume else "page"}
        if resume:
            state["previous"] += state["scanned"]
            state["scanned"] = 0
    token = tokens.encode(state)
    if len(token) > 32000 and "main_pins" in state:
        # Optional evidence must not reduce the existing scan capacity.
        state = {key: value for key, value in state.items() if key != "main_pins"}
        token = tokens.encode(state)
    if len(token) > 32000 and "archive_seen" in state:
        # Keep the original cursor capacity and first-match information.
        # An absent mask falls back to counting only proven local repeats.
        state = {key: value for key, value in state.items() if key != "archive_seen"}
        token = tokens.encode(state)
    if len(token) > 32000 and "unmatched" in state:
        # Preserve the old capacity and conservative duplicate handling.
        # Reuse the packed state so a resume window is counted only once.
        token = tokens.encode({key: value for key, value in state.items() if key != "unmatched"})
    if len(token) > 32000:
        raise CommandRuntimeError("dialog_cursor_capacity")
    return token


def _continuation(query: DialogQuery, tokens: RxTokens, now: int) -> dict[str, Any]:
    filters = query.filters()
    if query.cursor is None:
        folder = "archive" if query.folder == "archive" else "main"
        return {
            "purpose": "ru-dialog-page-v2" if query.continue_scan else "ru-dialog-page-v1",
            "previous": 0, "folder_count": 0, "as_of": now, "filter": filters,
            "folder": folder, "offset": None, "seen": [], "pending": [],
            "coverage": "more", "exhausted": False, "scanned": 0,
        }
    try:
        state = tokens.decode(query.cursor)
        if state.get("purpose") == "ru-dialog-page-v2":
            # An empty main RPC advances to archive without consuming a row.
            # This can also be the first RPC after a full 400-row window.
            at_archive = (
                state.get("step") == "page" and state["filter"]["folder"] == "all"
                and state["folder"] == "archive" and state["folder_count"] == 0
                and state["offset"] is None and not state["pending"] and not state["exhausted"]
            )
            if (query.model_fields_set - {"cursor", "page_size"}
                    or not 0 <= now - state["as_of"] <= SNAPSHOT_SECONDS
                    or state.get("step") not in {"page", "resume"}
                    or (state["step"] == "resume" and state["scanned"] != 0)
                    or (state["step"] == "page" and state["scanned"] == 0 and not at_archive)):
                raise ValueError("Invalid continuation")
            raw = zlib.decompress(base64.b64decode(state["seen"], validate=True))
            state["seen"] = [peer for peer, in struct.iter_unpack(">q", raw)]
            return state
        filters_in_request = query.model_fields_set & (filters.keys() | {"owner_view"})
        if (
            state.get("purpose") == "ru-dialog-page-v1"
            and 0 <= now - state["as_of"] <= SNAPSHOT_SECONDS
            and all(
                filters.get(key) == state["filter"].get(key) for key in filters_in_request
            )
        ):
            return state
    except (CommandRuntimeError, KeyError, TypeError, ValueError, zlib.error, struct.error):
        pass
    raise CommandRuntimeError("dialog_cursor_invalid_or_expired")


def make_dialog_card(
    peer_id: int, entry: CatalogEntry, tokens: RxTokens, as_of: int, *,
    access_hash: int | None = None,
    owner_metadata: list[Any] | None = None,
) -> DialogCard:
    fields = entry.model_dump()
    reference = {
        "purpose": "ru-dialog-peer-v1", "peer": peer_id, "entry": fields,
        "as_of": as_of, "access_hash": access_hash,
    }
    if owner_metadata is not None:
        reference["owner_meta"] = owner_metadata
    return _owner_card(DialogCard(**fields, peer_ref=tokens.encode(reference)), owner_metadata)


def read_dialog_peer(peer_ref: str, tokens: RxTokens, now: int) -> dict[str, Any]:
    try:
        ref = tokens.decode(peer_ref)
        access_hash = ref.get("access_hash")
        if (
            ref.get("purpose") == "ru-dialog-peer-v1"
            and type(ref.get("peer")) is int
            and (access_hash is None or type(access_hash) is int)
            and 0 <= now - ref["as_of"] <= SNAPSHOT_SECONDS
        ):
            CatalogEntry.model_validate(ref["entry"])
            return ref
    except (CommandRuntimeError, KeyError, TypeError, ValidationError):
        pass
    raise CommandRuntimeError("dialog_peer_ref_invalid_or_expired")


def decode_dialog_ref(
    reference: str, tokens: RxTokens, now: int,
) -> tuple[int, CatalogEntry, int | None, int]:
    ref = read_dialog_peer(reference, tokens, now)
    entry = CatalogEntry.model_validate(ref["entry"])
    return ref["peer"], entry, ref.get("access_hash"), ref["as_of"]


async def _select(
    client: Any, query: DialogQuery, tokens: RxTokens, now: int, *,
    owner_id: int, by_id: int | None, group_peer_id: int | None,
) -> DialogPage:
    assert query.peer_ref is not None
    reference = read_dialog_peer(query.peer_ref, tokens, now)
    peer_id, as_of = reference["peer"], reference["as_of"]
    entry = CatalogEntry.model_validate(reference["entry"])
    label, calls = await _catalog_label(
        client, peer_id, entry, owner_id=owner_id, by_id=by_id, group_peer_id=group_peer_id,
    )
    return DialogPage(
        state="selected", as_of=datetime.fromtimestamp(as_of, UTC), coverage="complete",
        items=[_owner_card(
            DialogCard(kind=entry.kind, folder=entry.folder, label=label, peer_ref=query.peer_ref),
            reference.get("owner_meta") if query.owner_view else None,
        )],
        next_cursor=None, scanned=0, catalog_rpc_count=calls,
    )


def dialog_access_hash(entity: Any) -> int | None:
    from telethon import utils
    from telethon.tl import types

    try:
        peer = utils.get_input_peer(entity)
    except (TypeError, ValueError):
        return None
    if isinstance(peer, (types.InputPeerUser, types.InputPeerChannel)):
        return int(peer.access_hash)
    return None


def _mark_changed(
    state: dict[str, Any],
    reason: Literal[
        "folder_conflict", "archive_overlap", "duplicate_peer", "missing_entity",
        "legacy_count", "pin_overflow", "folder_shrank", "invalid_offset",
    ],
    *,
    summary: str = "",
) -> None:
    # Log only the first transition. Never include a peer, query, offset or cursor.
    if state["coverage"] != "telegram_changed":
        logging.getLogger(__name__).warning("dialog_catalog_partial %s%s", reason, summary)
        state["coverage"] = "telegram_changed"


def _archive_summary(
    flags: list[tuple[bool, bool]], peer_ids: list[int], main: list[int], *,
    sliced: bool, overflow: bool,
) -> str:
    # First consumed archive prefix only. Count each shared peer once, even
    # if the same row appears twice. Never include identifiers in diagnostics.
    archive = set(peer_ids)
    shared = archive.intersection(main)
    explicit: set[int] = set()
    pinned: set[int] = set()
    for (in_archive, is_pinned), peer in zip(flags, peer_ids, strict=True):
        if peer in shared:
            if in_archive:
                explicit.add(peer)
            if is_pinned:
                pinned.add(peer)
    return (
        f" unique={len(archive)} shared={len(shared)} new={len(archive - shared)}"
        f" repeats={len(peer_ids) - len(archive)} explicit={len(explicit)} pinned={len(pinned)}"
        f" slice={int(sliced)} overflow={int(overflow)}"
    )


def _read_mask(state: dict[str, Any], key: str) -> set[int]:
    # Older workers may omit the mask or grow the sorted set without updating it.
    saved = state.pop(key, None)
    if saved is None or saved[0] != len(state["seen"]):
        return set()
    mask = base64.b64decode(saved[1], validate=True)
    return {
        peer for index, peer in enumerate(state["seen"])
        if mask[index // 8] & (1 << (index % 8))
    }


def _save_mask(state: dict[str, Any], key: str, peers: set[int]) -> None:
    # One bit per sorted peer in the sealed cursor, no second list of IDs.
    if peers:
        count = len(state["seen"])
        mask = bytearray((count + 7) // 8)
        for index, peer in enumerate(state["seen"]):
            if peer in peers:
                mask[index // 8] |= 1 << (index % 8)
        state[key] = [count, base64.b64encode(mask).decode()]


def _save_unmatched(state: dict[str, Any], unmatched: set[int]) -> None:
    _save_mask(state, "unmatched", unmatched)


async def _check_pins(client: Any, state: dict[str, Any]) -> None:
    """One read per continuation. Never emit cards from corroborating reads."""
    from telethon import utils
    from telethon.tl import functions, types

    phase = state.pop("pin_check")
    log = logging.getLogger(__name__)
    if phase == "ordinary":
        result = await client(functions.messages.GetDialogsRequest(
            offset_date=None, offset_id=0, offset_peer=types.InputPeerEmpty(),
            limit=1, hash=0, exclude_pinned=True, folder_id=1,
        ))
        if isinstance(result, types.messages.Dialogs) and result.dialogs == []:
            log.info("dialog_catalog_pins confirmed_main_only")
            state["coverage"] = "complete"
        else:
            log.warning("dialog_catalog_pins ordinary_unconfirmed")
        return

    response = await client(functions.messages.GetPinnedDialogsRequest(
        folder_id=0 if phase == "main" else 1,
    ))
    if not isinstance(response, types.messages.PeerDialogs):
        log.warning("dialog_catalog_pins invalid_response")
        return
    if phase == "archive":
        if response.dialogs == []:
            state["pin_check"] = "ordinary"
        else:
            archive = [r for r in response.dialogs if isinstance(r, types.Dialog)]
            shared = {utils.get_peer_id(r.peer) for r in archive} & dict(state["main_pins"]).keys()
            log.warning(
                "dialog_catalog_pins archive_nonempty rows=%d shared=%d explicit=%d",
                len(response.dialogs), len(shared), sum(r.folder_id == 1 for r in archive),
            )
        return

    pins: dict[int, int] = {}
    for row in response.dialogs:
        # The archive shortcut itself is not a conversation.
        if isinstance(row, types.DialogFolder) and row.folder.id == 1:
            continue
        if not isinstance(row, types.Dialog) or not row.pinned or row.folder_id not in (0, None):
            log.warning("dialog_catalog_pins main_conflict")
            return
        peer = utils.get_peer_id(row.peer)
        if peer in pins:
            log.warning("dialog_catalog_pins main_duplicate")
            return
        pins[peer] = row.top_message
    if pins and pins == dict(state["main_pins"]):
        state["pin_check"] = "archive"
    else:
        log.warning(
            "dialog_catalog_pins main_changed before=%d after=%d shared=%d",
            len(state["main_pins"]), len(pins), len(pins.keys() & dict(state["main_pins"]).keys()),
        )


async def _scan(
    client: Any, state: dict[str, Any], *, owner_id: int, by_id: int | None, bot_id: int | None,
    group_peer_id: int | None, include_channel_names: bool,
) -> None:
    from telethon import utils
    from telethon.tl import functions, types

    offset = state["offset"]
    offset_id, offset_time, offset_peer = offset or (0, None, None)
    extended = state["purpose"] == "ru-dialog-page-v2"
    limit = min(SCAN_SIZE, SCAN_LIMIT - state["scanned"])
    if extended and len(state["seen"]) >= SCAN_LIMIT:
        limit = min(limit, 20 if len(state["seen"]) < 1500 else 5)
    folder_id = int(state["folder"] == "archive")
    response = await client(functions.messages.GetDialogsRequest(
        offset_date=datetime.fromtimestamp(offset_time, UTC) if offset_time is not None else None,
        offset_id=offset_id, offset_peer=_get_offset_peer(offset_peer), limit=limit,
        hash=0, exclude_pinned=offset is not None, folder_id=folder_id,
    ))
    if not isinstance(response, (types.messages.Dialogs, types.messages.DialogsSlice)):
        raise CommandRuntimeError("dialog_catalog_provider_response_invalid")
    rows = []
    for row in response.dialogs[:limit]:
        if not isinstance(row, types.Dialog):
            continue
        # The provider may omit folder_id. An explicit contradiction cannot
        # supply a card, a deduplication key or an offset for this folder.
        if row.folder_id is not None and (
            type(row.folder_id) is not int or row.folder_id != folder_id
        ):
            _mark_changed(state, "folder_conflict")
            continue
        rows.append(row)
    entities = {
        utils.get_peer_id(entity): entity for entity in [*response.users, *response.chats]
        if isinstance(entity, (types.User, types.Chat, types.Channel))
    }
    filters = state["filter"]
    latest_by_key = {
        _message_key(item.peer_id, item.id): item
        for item in response.messages
        if isinstance(item, (types.Message, types.MessageService))
    } if filters.get("owner_view") else {}
    seen = set(state["seen"])
    unmatched = _read_mask(state, "unmatched")
    peer_ids: list[int] = [utils.get_peer_id(row.peer) for row in rows]
    # Main and archive share card deduplication but have separate count bounds.
    # Only the combined archive needs another bit per peer across pages.
    combined_archive = folder_id == 1 and filters["folder"] == "all"
    archive_seen = _read_mask(state, "archive_seen") if combined_archive else set()
    distinct = set(peer_ids)
    repeats = len(peer_ids) - len(distinct - (archive_seen if combined_archive else seen))
    if extended and filters["folder"] == "all" and not folder_id and offset is None:
        pins = [[p, r.top_message] for p, r in zip(peer_ids, rows, strict=True) if r.pinned]
        if pins:
            state["main_pins"] = pins
    # Only a complete, otherwise clean archive consisting exclusively of
    # unchanged main pins with omitted folder IDs can be an echo.
    check_pins = (
        extended and combined_archive and offset is None and state["coverage"] == "more"
        and isinstance(response, types.messages.Dialogs) and 0 < len(rows) == len(response.dialogs)
        and len(distinct) == len(rows) and distinct <= seen
        and all(r.pinned and r.folder_id is None and p in entities
                and [p, r.top_message] in state.get("main_pins", ())
                for p, r in zip(peer_ids, rows, strict=True))
    )
    for row, peer_id in zip(rows, peer_ids, strict=True):
        if peer_id in seen:
            overlap = folder_id == 1 and offset is None and peer_id in state["seen"]
            if overlap and not check_pins and state["coverage"] != "telegram_changed":
                summary = _archive_summary(
                    [(r.folder_id == 1, bool(r.pinned)) for r in rows], peer_ids, state["seen"],
                    sliced=isinstance(response, types.messages.DialogsSlice),
                    overflow=len(response.dialogs) > limit,
                )
                _mark_changed(state, "archive_overlap", summary=summary)
                if extended and all(r.pinned and r.folder_id is None for r in rows):
                    saved = dict(state.get("main_pins", ()))
                    logging.getLogger(__name__).warning(
                        "dialog_catalog_pins unproven main=%d shared=%d stable=%d",
                        len(saved), len(saved.keys() & distinct),
                        sum(saved.get(p) == r.top_message
                            for p, r in zip(peer_ids, rows, strict=True)),
                    )
            elif not overlap:
                _mark_changed(state, "duplicate_peer")
            if peer_id not in unmatched:
                continue
        entity = entities.get(peer_id)
        if entity is None:
            _mark_changed(state, "missing_entity")
            continue
        seen.add(peer_id)
        unmatched.add(peer_id)
        kind = _classify(entity, owner_id)
        if kind is None or (filters["kind"] is not None and kind != filters["kind"]):
            continue
        label = _public_label(kind, entity, by_id, bot_id)
        search = filters["query"]
        search_label = (
            CONTROL_GROUP_TITLE if kind == "group" and peer_id == group_peer_id
            and by_id is not None else label
        )
        if search is not None and not _matches_name(search, kind, entity, search_label):
            continue
        entry = CatalogEntry(kind=kind, folder=state["folder"], label=label)
        pending = [peer_id, entry.model_dump(), dialog_access_hash(entity)]
        if filters.get("owner_view"):
            latest = latest_by_key.get(_message_key(row.peer, row.top_message))
            if latest is not None and latest.peer_id != row.peer:
                latest = None
            pending.append(_owner_metadata(
                kind, entity, latest, include_channel_names=include_channel_names,
            ))
        state["pending"].append(pending)
        unmatched.remove(peer_id)
    progressed = len(seen) > len(state["seen"])
    stall = state.pop("stall", None)
    state["seen"] = sorted(seen)
    _save_unmatched(state, unmatched)
    # Old v1 cursors did not track the number consumed in each folder.
    # Only the archive of a combined scan has an unknown starting count.
    if not extended and not state.get("folder_count"):
        if offset and state["folder"] == "archive" and filters["folder"] == "all":
            _mark_changed(state, "legacy_count")
        state["folder_count"] = state["scanned"] if offset else 0
    consumed = min(len(response.dialogs), limit)
    state["scanned"] += consumed
    # Telegram may prepend pins outside the requested limit. Advance only
    # through the consumed prefix so unprocessed ordinary rows return again.
    # An unseen pin cannot be recovered with exclude_pinned on the next RPC.
    overflow = response.dialogs[limit:]
    if any(not isinstance(item, types.Dialog) or item.pinned for item in overflow):
        _mark_changed(state, "pin_overflow")
        state["exhausted"] = True
        return
    # A later terminal page can shrink silently after a deletion or move.
    # Keep the largest observed lower bound across windows, per folder.
    expected = state.pop("folder_expected", 0)
    if overflow:
        expected = max(expected, state["folder_count"] + len(response.dialogs))
    if isinstance(response, types.messages.DialogsSlice):
        expected = max(expected, response.count)
    # Persist the correction across short slices and resume windows. Raw
    # scan limits still charge every row, including duplicates.
    state["folder_count"] += consumed - repeats
    more = bool(overflow)
    if isinstance(response, types.messages.DialogsSlice):
        more = len(response.dialogs) >= limit or response.count > state["folder_count"]
    # A satisfied bound need not travel with every pending card or the next folder.
    if state["folder_count"] < expected:
        if more:
            state["folder_expected"] = expected
        else:
            _mark_changed(state, "folder_shrank")
    to_archive = state["folder"] == "main" and filters["folder"] == "all"
    if not extended and state["scanned"] >= SCAN_LIMIT and (more or to_archive):
        if state["coverage"] == "more":
            state["coverage"] = "scan_limit"
        state["exhausted"] = True
    elif more:
        next_offset = _offset_from_page(rows, response.messages, entities)
        # Checkpoint after 2, 4, 8, ... stagnant steps. This catches cycles
        # even after a non-repeating prefix, with one extra offset per cursor.
        cycle = False
        if not progressed and offset is not None and next_offset is not None:
            checkpoint, steps = stall or (offset, 0)
            cycle = next_offset == checkpoint
            steps += 1
            if steps >= 2 and steps & (steps - 1) == 0:
                checkpoint = next_offset
            state["stall"] = [checkpoint, steps]
        if next_offset is None or next_offset == offset or cycle:
            _mark_changed(state, "invalid_offset")
            state["exhausted"] = True
        else:
            state["offset"] = next_offset
            if combined_archive:
                _save_mask(state, "archive_seen", (archive_seen | distinct) & seen)
    elif to_archive:
        state.update(folder="archive", offset=None, folder_count=0)
    else:
        state["exhausted"] = True
        if check_pins:
            # A previous worker must see a terminal partial result on rollback.
            state["coverage"] = "telegram_changed"
            if not state["pending"]:
                state["pin_check"] = "main"
                state["seen"] = []
                state.pop("unmatched", None)
            else:
                logging.getLogger(__name__).warning("dialog_catalog_pins match_changed")


async def _catalog_label(
    client: Any, peer_id: int, entry: CatalogEntry, *,
    owner_id: int, by_id: int | None, group_peer_id: int | None,
) -> tuple[str | None, int]:
    if entry.kind != "group":
        return entry.label, 0
    if peer_id != group_peer_id or by_id is None:
        return None, 0
    return await control_group_label(client, owner_id, peer_id, by_id), 1


async def control_group_label(client: Any, owner_id: int, peer_id: int, by_id: int) -> str | None:
    from telethon.errors import (  # type: ignore[import-untyped]
        ChatAdminRequiredError,
        ChatIdInvalidError,
        PeerIdInvalidError,
        UserNotParticipantError,
    )

    try:
        await TelegramOwnerGroup(client, owner_id, peer_id, by_id).resolve()
    except (
        CommandRuntimeError, ChatAdminRequiredError, ChatIdInvalidError, PeerIdInvalidError,
        UserNotParticipantError,
    ):
        return None
    return CONTROL_GROUP_TITLE


async def read_dialog_catalog(
    client: Any, query: DialogQuery, tokens: RxTokens, *,
    owner_id: int, by_id: int | None, bot_id: int | None, group_peer_id: int | None = None,
    include_channel_names: bool = False,
) -> DialogPage:
    now = int(datetime.now(UTC).timestamp())
    if query.peer_ref is not None:
        return await _select(
            client, query, tokens, now, owner_id=owner_id, by_id=by_id, group_peer_id=group_peer_id,
        )
    state = _continuation(query, tokens, now)
    calls = 0
    # Drain each bounded Telegram page before fetching more. Newly active
    # dialogs cannot displace already observed entries from this snapshot.
    if "pin_check" in state:
        await _check_pins(client, state)
        calls += 1
    elif not state["pending"] and not state["exhausted"]:
        await _scan(
            client, state, owner_id=owner_id, by_id=by_id, bot_id=bot_id,
            group_peer_id=group_peer_id, include_channel_names=include_channel_names,
        )
        calls += 1
    pending = state["pending"][:query.page_size]
    state["pending"] = state["pending"][query.page_size:]
    verifying = "pin_check" in state
    has_next = verifying or bool(state["pending"]) or not state["exhausted"]
    extended = state["purpose"] == "ru-dialog-page-v2"
    resume = (extended and has_next and not verifying and not state["pending"]
              and state["scanned"] == SCAN_LIMIT)
    coverage: Coverage = "more" if verifying else state["coverage"]
    if resume and coverage == "more":
        coverage = "scan_limit"
    if not has_next and coverage == "more":
        coverage = "complete"
    items = []
    for peer_id, fields, *hashes in pending:
        entry = CatalogEntry.model_validate({
            key: value for key, value in fields.items() if key != "access_hash"
        })
        access_hash = hashes[0] if hashes else fields.get("access_hash")
        label, label_calls = await _catalog_label(
            client, peer_id, entry, owner_id=owner_id, by_id=by_id, group_peer_id=group_peer_id,
        )
        calls += label_calls
        items.append(make_dialog_card(
            peer_id, entry.model_copy(update={"label": label}), tokens, state["as_of"],
            access_hash=access_hash,
            owner_metadata=hashes[1] if len(hashes) > 1 else None,
        ))
    return DialogPage(
        state="ok", as_of=datetime.fromtimestamp(state["as_of"], UTC), coverage=coverage,
        items=items,
        next_cursor=_seal(state, tokens, False) if has_next and not resume else None,
        resume_cursor=_seal(state, tokens, True) if resume else None,
        scanned_total=state["previous"] + state["scanned"] if extended else None,
        scanned=state["scanned"], catalog_rpc_count=calls,
    )
