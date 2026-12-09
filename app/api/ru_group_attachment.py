"""Owner-authenticated HTTP byte ranges for Telegram RU group attachments."""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse

from app.api.personal_product_mcp import (
    PRODUCT_OWNER_SCOPE,
    _dialog_bridge_response,
    _media_range,
    product_available,
)
from app.core.config import Settings, get_settings
from app.core.mcp_oauth import McpOAuthError, authenticate_mcp_oauth
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID
from app.personal_telegram.ru_group_attachment import (
    ATTACHMENT_PATH,
    ATTACHMENT_READ,
    ATTACHMENT_REF_HEADER,
    GroupAttachment,
    GroupAttachmentRead,
    GroupAttachmentReadback,
    checked_attachment_filename,
)
from app.personal_telegram.ru_history import HISTORY_PATH
from app.personal_telegram.saved_messages_history import MEDIA_BLOCK

router = APIRouter()
settings_dependency = Depends(get_settings)


@router.get(ATTACHMENT_PATH, include_in_schema=False)
async def mcp_group_attachment_download(
    request: Request,
    settings: Settings = settings_dependency,
) -> Response:
    return await download_group_attachment(
        settings, reference=request.headers.get(ATTACHMENT_REF_HEADER),
        authorization=request.headers.get("Authorization"),
        byte_range=request.headers.get("Range"), if_match=request.headers.get("If-Match"),
    )


async def _group_attachment_read(
    client: httpx.AsyncClient, settings: Settings, authorization: str,
    reference: str, offset: int | None = None,
) -> tuple[GroupAttachment, bytes]:
    try:
        query = GroupAttachmentRead(attachment_ref=reference, offset=offset)
        response = await _dialog_bridge_response(
            client, settings, authorization, HISTORY_PATH, ATTACHMENT_READ, query,
        )
        payload = response.json()
        if isinstance(payload, dict) and isinstance(payload.get("error"), str):
            error = payload["error"]
            status = {
                "ru_scope_denied": 403,
                "group_attachment_access_denied": 403,
                "group_attachment_protected": 403,
                "group_attachment_unavailable": 404,
                "group_attachment_ref_invalid_or_expired": 410,
                "group_attachment_rate_limited": 429,
                "group_attachment_interrupted": 503,
            }.get(error, 503)
            retry = payload.get("retry_after")
            headers = {"Retry-After": str(retry)} if type(retry) is int and retry > 0 else None
            if status == 503:
                error = "group_attachment_interrupted"
            raise HTTPException(status, detail=error, headers=headers)
        result = GroupAttachmentReadback.model_validate(payload)
        media = GroupAttachment.model_validate(result.model_dump(exclude={"data", "offset"}))
        checked_attachment_filename(media.filename)
        data = base64.b64decode(result.data, validate=True) if result.data is not None else b""
        expected = 0 if offset is None else min(MEDIA_BLOCK, media.size - offset)
        if media.attachment_ref != reference or result.offset != offset or len(data) != expected:
            raise ValueError("Invalid group attachment block")
        return media, data
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in {401, 403}:
            raise HTTPException(403, detail="group_attachment_access_denied") from None
        raise HTTPException(503, detail="group_attachment_interrupted") from None
    except (httpx.HTTPError, ValueError):
        raise HTTPException(503, detail="group_attachment_interrupted") from None


async def download_group_attachment(
    settings: Settings, *, reference: str | None, authorization: str | None,
    byte_range: str | None, if_match: str | None,
) -> StreamingResponse:
    if not product_available(settings) or not settings.gate_personal_ru_history_enabled:
        raise HTTPException(404)
    try:
        principal = await authenticate_mcp_oauth(
            authorization=authorization, settings=settings, required_scope=PRODUCT_OWNER_SCOPE,
        )
    except McpOAuthError as exc:
        raise HTTPException(401, headers={"WWW-Authenticate": "Bearer"}) from exc
    if (
        not authorization
        or principal.access_scope.workspace_id != "mark-personal"
        or TELEGRAM_MARK_RU_ACCOUNT_ID not in principal.access_scope.account_ids
    ):
        raise HTTPException(403, detail="group_attachment_access_denied")
    try:
        ref = GroupAttachmentRead.model_validate({"attachment_ref": reference}).attachment_ref
    except ValueError:
        raise HTTPException(404, detail="group_attachment_ref_invalid_or_expired") from None

    access = authorization
    async with httpx.AsyncClient(timeout=27, follow_redirects=False, trust_env=False) as client:
        media, _ = await _group_attachment_read(client, settings, access, ref)
        etag = '"' + media.version + '"'
        if if_match is not None and if_match != etag:
            raise HTTPException(412, detail="group_attachment_changed")
        start, end = _media_range(byte_range, media.size)
        block_start = start - start % MEDIA_BLOCK
        current, first = await _group_attachment_read(client, settings, access, ref, block_start)
        if current != media:
            raise HTTPException(412, detail="group_attachment_changed")

    async def blocks() -> AsyncIterator[bytes]:
        yield first[start - block_start:end - block_start + 1]
        async with httpx.AsyncClient(timeout=27, follow_redirects=False, trust_env=False) as client:
            for offset in range(block_start + MEDIA_BLOCK, end + 1, MEDIA_BLOCK):
                try:
                    current, data = await _group_attachment_read(
                        client, settings, access, ref, offset,
                    )
                except HTTPException:
                    # An already-started response is incomplete. Content-Length lets
                    # the client detect this and request the remaining range.
                    return
                if current != media:
                    return
                yield data[:end - offset + 1]

    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, no-store",
        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(media.filename, safe=""),
        "Content-Length": str(end - start + 1),
        "ETag": etag,
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
    }
    if byte_range is not None:
        headers["Content-Range"] = f"bytes {start}-{end}/{media.size}"
    return StreamingResponse(
        blocks(), status_code=206 if byte_range is not None else 200,
        media_type="application/octet-stream", headers=headers,
    )
