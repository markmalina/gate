"""Deterministic orchestration for Telegram contact snapshot synchronization."""

from __future__ import annotations

from collections.abc import Iterable

from app.application.contact_batch import BLOCK, MAX_CONTACTS, batch_revision, single_revision
from app.contact_sync.models import (
    ContactReader,
    ContactSnapshotItem,
    ContactSyncResult,
    SavedPhoneContact,
    SnapshotImportCounts,
    SnapshotPublisher,
    TelegramContactUser,
)


class ContactSyncError(Exception):
    """Expected synchronization error safe to show without contact data."""


class ContactSyncService:
    """Match saved labels to Telegram identities and publish a single bounded snapshot."""

    MAX_CHUNK_SIZE = BLOCK

    def __init__(self, reader: ContactReader, publisher: SnapshotPublisher) -> None:
        self._reader = reader
        self._publisher = publisher

    async def execute(self, *, account_alias: str) -> ContactSyncResult:
        normalized_alias = account_alias.strip()
        if not normalized_alias or len(normalized_alias) > 128:
            raise ContactSyncError("Account alias must contain 1 to 128 characters")

        source = await self._reader.read_contacts()
        contacts = _merge_contacts(
            build_snapshot(source.saved_contacts, source.telegram_users),
            source.direct_contacts,
        )
        size = len(contacts)
        if size > MAX_CONTACTS:
            raise ContactSyncError("Snapshot exceeds 2000 matches. Nothing published")
        totals = SnapshotImportCounts(received=0, created=0, updated=0, unchanged=0)
        if size:
            owner = source.source_account_telegram_user_id
            if size > BLOCK:
                if not owner:
                    raise ContactSyncError("Whole snapshot requires an account identity")
                revision = batch_revision(
                    normalized_alias,
                    source.source,
                    owner,
                    ((c.telegram_user_id, c.display_name, c.username) for c in contacts),
                )
            else:
                revision = single_revision(
                    source.source,
                    ((c.telegram_user_id, c.display_name, c.username) for c in contacts),
                )
            totals = await self._publisher.publish(
                account_alias=normalized_alias,
                revision=revision,
                source=source.source,
                source_account_telegram_user_id=owner,
                contacts=contacts,
            )
            if (
                totals.received != size
                or totals.created + totals.updated + totals.unchanged != size
            ):
                raise ContactSyncError("Gate returned inconsistent aggregate import counts")

        saved_count = (
            source.source_contacts
            if source.source_contacts is not None
            else len(source.saved_contacts)
        )
        matched_count = len(contacts)
        return ContactSyncResult(
            account_alias=normalized_alias,
            source=source.source,
            saved_contacts=saved_count,
            matched_contacts=matched_count,
            skipped_contacts=max(saved_count - matched_count, 0),
            chunks=(size + BLOCK - 1) // BLOCK,
            import_counts=totals,
        )


def build_snapshot(
    saved_contacts: Iterable[SavedPhoneContact],
    telegram_users: Iterable[TelegramContactUser],
) -> tuple[ContactSnapshotItem, ...]:
    """Join private saved labels to Telegram user IDs by normalized phone number."""

    saved_by_phone: dict[str, SavedPhoneContact] = {}
    for contact in saved_contacts:
        phone = _normalize_phone(contact.phone)
        display_name = _display_name(contact.first_name, contact.last_name)
        if not phone or not display_name:
            continue
        current = saved_by_phone.get(phone)
        if current is None or _saved_contact_order(contact) > _saved_contact_order(current):
            saved_by_phone[phone] = contact

    by_user_id: dict[str, ContactSnapshotItem] = {}
    for user in telegram_users:
        user_id = user.telegram_user_id.strip()
        saved = saved_by_phone.get(_normalize_phone(user.phone))
        if saved is None or not user_id.isdecimal():
            continue
        display_name = _display_name(saved.first_name, saved.last_name)
        if not display_name:
            continue
        username = _normalize_username(user.username)
        by_user_id[user_id] = ContactSnapshotItem(
            telegram_user_id=user_id,
            display_name=display_name,
            username=username,
        )

    return tuple(sorted(by_user_id.values(), key=lambda contact: int(contact.telegram_user_id)))


def _normalize_phone(value: str) -> str:
    return "".join(character for character in value if character.isdecimal())


def _display_name(first_name: str, last_name: str) -> str:
    return " ".join(part.strip() for part in (first_name, last_name) if part.strip())[:255]


def _normalize_username(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip().removeprefix("@").strip()
    return normalized[:255] or None


def _saved_contact_order(contact: SavedPhoneContact) -> tuple[int, str, str]:
    return contact.saved_at, contact.first_name, contact.last_name


def _merge_contacts(
    matched_contacts: tuple[ContactSnapshotItem, ...],
    direct_contacts: tuple[ContactSnapshotItem, ...],
) -> tuple[ContactSnapshotItem, ...]:
    by_user_id = {contact.telegram_user_id: contact for contact in matched_contacts}
    for contact in direct_contacts:
        user_id = contact.telegram_user_id.strip()
        display_name = _display_name(contact.display_name, "")
        if not user_id.isdecimal() or not display_name:
            continue
        by_user_id[user_id] = ContactSnapshotItem(
            telegram_user_id=user_id,
            display_name=display_name,
            username=_normalize_username(contact.username),
        )
    return tuple(sorted(by_user_id.values(), key=lambda contact: int(contact.telegram_user_id)))
