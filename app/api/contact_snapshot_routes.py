"""Protected admin boundary for account-scoped Telegram contact snapshots."""

import json
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin_auth import require_admin_bearer
from app.api.deps import get_db_session
from app.application.contact_batch import BLOCK, MAX_BYTES, MAX_CONTACTS
from app.application.contact_snapshots import (
    ContactSnapshotContact,
    ContactSnapshotError,
    ImportContactSnapshotCommand,
    ImportContactSnapshotService,
)
from app.core.config import Settings, get_settings
from app.infrastructure.contact_snapshots import SqlContactSnapshotWriter

router = APIRouter()


class ContactSnapshotItemRequest(BaseModel):
    """One sanitized Telegram contact accepted by the admin boundary."""

    model_config = ConfigDict(extra="forbid")

    telegram_user_id: str = Field(min_length=1, max_length=255, pattern=r"^[0-9]+$")
    display_name: str = Field(min_length=1, max_length=255)
    username: str | None = Field(default=None, max_length=255)


class _Origin(BaseModel):
    """One bounded snapshot for a single existing Gate account."""

    model_config = ConfigDict(extra="forbid")

    account_alias: str = Field(min_length=1, max_length=128)
    revision: str = Field(min_length=1, max_length=128)
    source: str = Field(default="telegram_user_session", min_length=1, max_length=64)
    source_account_telegram_user_id: str | None = Field(
        default=None,
        max_length=255,
        pattern=r"^[0-9]+$",
    )


class ContactSnapshotRequest(_Origin):
    """Legacy one-block wire contract."""

    contacts: list[ContactSnapshotItemRequest] = Field(min_length=1, max_length=BLOCK)


class _Batch(_Origin):
    source: str = Field(min_length=1, max_length=64)
    source_account_telegram_user_id: str = Field(max_length=255, pattern=r"^[1-9][0-9]*$")
    count: int = Field(strict=True, gt=BLOCK, le=MAX_CONTACTS)
    parts: tuple[
        Annotated[list[ContactSnapshotItemRequest], Field(min_length=BLOCK, max_length=BLOCK)],
        Annotated[list[ContactSnapshotItemRequest], Field(min_length=1, max_length=BLOCK)],
    ]


class ContactSnapshotCountsResponse(BaseModel):
    """Aggregate counts that reveal no contact data."""

    received: int
    created: int
    updated: int
    unchanged: int


class ContactSnapshotResponse(BaseModel):
    """Sanitized response for a successful atomic import."""

    status: str
    account_alias: str
    revision_sha256: str
    counts: ContactSnapshotCountsResponse


def get_contact_snapshot_service(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ImportContactSnapshotService:
    """Build the contact snapshot application service for one request."""

    return ImportContactSnapshotService(SqlContactSnapshotWriter(session))


@router.post(
    "/admin/contact-snapshots",
    response_model=ContactSnapshotResponse,
)
async def import_contact_snapshot(
    payload: ContactSnapshotRequest,
    settings: Annotated[Settings, Depends(get_settings)],
    service: Annotated[
        ImportContactSnapshotService,
        Depends(get_contact_snapshot_service),
    ],
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
) -> ContactSnapshotResponse:
    """Atomically upsert a sanitized contact snapshot without returning contact data."""

    require_admin_bearer(authorization=authorization, settings=settings)
    return await _publish(service, payload, payload.contacts)


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate field")
    return result


def _batch_schema() -> dict[str, object]:
    # The single-block route already registers ContactSnapshotItemRequest.
    schema = _Batch.model_json_schema(ref_template="#/components/schemas/{model}")
    schema.pop("$defs", None)
    return schema


@router.post(
    "/admin/contact-snapshots/batch",
    response_model=ContactSnapshotResponse,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": _batch_schema()}},
        }
    },
)
async def import_whole_snapshot(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
    service: Annotated[ImportContactSnapshotService, Depends(get_contact_snapshot_service)],
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
) -> ContactSnapshotResponse:
    """Authenticate and bound the stream before JSON parsing or database access."""
    require_admin_bearer(authorization=authorization, settings=settings)
    if (
        request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json"
        or request.headers.get("content-encoding", "identity") != "identity"
    ):
        raise HTTPException(415, "Expected uncompressed JSON")
    length = request.headers.get("content-length")
    if length is not None:
        if len(length) > 10 or not length.isascii() or not length.isdecimal():
            raise HTTPException(400, "Invalid Content-Length")
        if int(length) > MAX_BYTES:
            raise HTTPException(413, "Whole snapshot exceeds the byte limit")
    raw = bytearray()
    async for block in request.stream():
        if len(raw) + len(block) > MAX_BYTES:
            raise HTTPException(413, "Whole snapshot exceeds the byte limit")
        raw.extend(block)
    if length is not None and len(raw) != int(length):
        raise HTTPException(400, "Incomplete body")
    try:
        payload = _Batch.model_validate(json.loads(raw.decode("utf-8"), object_pairs_hook=_unique))
        contacts = payload.parts[0] + payload.parts[1]
        if len(contacts) != payload.count:
            raise ValueError("Incomplete batch")
    except (ValueError, RecursionError):
        # Never include rejected values or validation paths in the response.
        raise HTTPException(422, "Invalid whole snapshot") from None
    return await _publish(service, payload, contacts)


async def _publish(
    service: ImportContactSnapshotService,
    payload: _Origin,
    contacts: list[ContactSnapshotItemRequest],
) -> ContactSnapshotResponse:
    try:
        command = ImportContactSnapshotCommand(
            account_alias=payload.account_alias,
            revision=payload.revision,
            source=payload.source,
            source_account_telegram_user_id=payload.source_account_telegram_user_id,
            contacts=tuple(
                ContactSnapshotContact(item.telegram_user_id, item.display_name, item.username)
                for item in contacts
            ),
        )
        result = (
            await service.execute_batch(command)
            if isinstance(payload, _Batch)
            else await service.execute(command)
        )
    except ContactSnapshotError as exc:
        error_status = {
            "account_not_found": status.HTTP_404_NOT_FOUND,
            "account_identity_unavailable": status.HTTP_409_CONFLICT,
            "account_identity_mismatch": status.HTTP_409_CONFLICT,
            "revision_conflict": status.HTTP_409_CONFLICT,
        }.get(exc.code, 422)
        raise HTTPException(
            status_code=error_status,
            detail={"code": exc.code, "message": exc.message},
        ) from exc

    return ContactSnapshotResponse(
        status="ok",
        account_alias=result.account_alias,
        revision_sha256=result.revision_sha256,
        counts=ContactSnapshotCountsResponse(
            received=result.counts.received,
            created=result.counts.created,
            updated=result.counts.updated,
            unchanged=result.counts.unchanged,
        ),
    )
