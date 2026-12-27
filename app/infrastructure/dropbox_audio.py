"""Shared Dropbox account, bounded download and local audio adapters."""

from __future__ import annotations

import asyncio
import json
import math
import mimetypes
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any

import httpx

from app.application.telegram_voice_transcription import MAX_SOURCE_AUDIO_BYTES
from app.core.config import Settings
from app.infrastructure.audio_duration import (
    MAX_DECODED_AUDIO_SECONDS,
    container_duration_seconds,
    decoded_duration_microseconds,
    start_duration_decode,
    start_duration_probe,
)

_DROPBOX_API = "https://api.dropboxapi.com/2"
_DROPBOX_CONTENT_API = "https://content.dropboxapi.com/2"
DROPBOX_CALL_DOWNLOAD_LIMIT_BYTES = MAX_SOURCE_AUDIO_BYTES

_AUDIO_MEDIA_TYPES = {
    ".3gp": "audio/3gpp",
    ".aac": "audio/aac",
    ".amr": "audio/amr",
    ".flac": "audio/flac",
    ".m4a": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".mp4": "audio/mp4",
    ".mpeg": "audio/mpeg",
    ".mpga": "audio/mpeg",
    ".oga": "audio/ogg",
    ".ogg": "audio/ogg",
    ".opus": "audio/opus",
    ".wav": "audio/wav",
    ".webm": "audio/webm",
}


class DropboxCallWorkerError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


async def _refresh_access_token(
    settings: Settings,
    http: httpx.AsyncClient,
) -> str:
    try:
        response = await http.post(
            "https://api.dropboxapi.com/oauth2/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": settings.dropbox_call_refresh_token.get_secret_value(),
            },
            auth=(
                settings.dropbox_call_app_key,
                settings.dropbox_call_app_secret.get_secret_value(),
            ),
        )
    except httpx.HTTPError:
        raise DropboxCallWorkerError("dropbox_call_oauth_transport_failed") from None
    if response.is_error:
        raise DropboxCallWorkerError("dropbox_call_oauth_rejected")
    try:
        payload: Any = response.json()
    except ValueError:
        raise DropboxCallWorkerError("dropbox_call_oauth_invalid") from None
    token = payload.get("access_token") if isinstance(payload, dict) else None
    if not isinstance(token, str) or not token:
        raise DropboxCallWorkerError("dropbox_call_oauth_invalid")
    return token


async def _verify_account_id(
    settings: Settings,
    http: httpx.AsyncClient,
    access_token: str,
) -> None:
    try:
        response = await http.post(
            f"{_DROPBOX_API}/users/get_current_account",
            headers={"Authorization": f"Bearer {access_token}"},
        )
    except httpx.HTTPError:
        raise DropboxCallWorkerError("dropbox_call_identity_transport_failed") from None
    if response.is_error:
        raise DropboxCallWorkerError("dropbox_call_identity_rejected")
    try:
        payload: Any = response.json()
    except ValueError:
        raise DropboxCallWorkerError("dropbox_call_identity_invalid") from None
    account_id = payload.get("account_id") if isinstance(payload, dict) else None
    if account_id != settings.dropbox_call_account_id:
        raise DropboxCallWorkerError("dropbox_call_identity_mismatch")


async def _download_revision(
    *,
    http: httpx.AsyncClient,
    access_token: str,
    revision: str,
    expected_size: int,
    fallback_name: str,
    max_bytes: int = DROPBOX_CALL_DOWNLOAD_LIMIT_BYTES,
) -> tuple[bytes, str]:
    try:
        data = bytearray()
        async with http.stream(
            "POST",
            f"{_DROPBOX_CONTENT_API}/files/download",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Dropbox-API-Arg": json.dumps({"path": f"rev:{revision}"}),
            },
        ) as response:
            if response.is_error:
                raise DropboxCallWorkerError("dropbox_call_download_rejected")
            media_type = response.headers.get("content-type", "").split(";", 1)[0]
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > max_bytes:
                    raise DropboxCallWorkerError("dropbox_call_download_limit_exceeded")
    except httpx.HTTPError:
        raise DropboxCallWorkerError("dropbox_call_download_transport_failed") from None
    if not data or len(data) != expected_size:
        raise DropboxCallWorkerError("dropbox_call_download_size_mismatch")
    if not media_type.startswith("audio/"):
        media_type = _audio_media_type(fallback_name)
    return bytes(data), media_type


def _audio_media_type(filename: str) -> str:
    suffix = PurePosixPath(filename).suffix.lower()
    return (
        _AUDIO_MEDIA_TYPES.get(suffix)
        or mimetypes.guess_type(filename)[0]
        or "application/octet-stream"
    )


async def _probe_duration_seconds(data: bytes) -> int | None:
    if not data or len(data) > DROPBOX_CALL_DOWNLOAD_LIMIT_BYTES:
        return None
    # MP4/M4A may keep its moov atom at the end. A pipe is not seekable, so
    # probing identical bytes through pipe:0 can return no duration.
    with tempfile.TemporaryDirectory(prefix="gate-call-probe-") as directory:
        source = Path(directory) / "source.m4a"
        await asyncio.to_thread(source.write_bytes, data)
        try:
            process = await start_duration_probe(source)
        except OSError:
            process = None
        if process is not None:
            try:
                stdout, _ = await asyncio.wait_for(process.communicate(), timeout=15)
            except (TimeoutError, asyncio.CancelledError) as exc:
                process.kill()
                await process.wait()
                if isinstance(exc, asyncio.CancelledError):
                    raise
            else:
                if process.returncode == 0:
                    duration = container_duration_seconds(stdout)
                    if duration is not None and duration <= MAX_DECODED_AUDIO_SECONDS:
                        return max(1, math.ceil(duration))

        # Some files contain decodable audio but no container duration. Decode
        # only to a null sink; progress reports the decoded audio end timestamp.
        try:
            process = await start_duration_decode(source)
        except OSError:
            return None
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), timeout=120)
        except (TimeoutError, asyncio.CancelledError) as exc:
            process.kill()
            await process.wait()
            if isinstance(exc, asyncio.CancelledError):
                raise
            return None
        if process.returncode != 0:
            return None
        duration_us = decoded_duration_microseconds(stdout)
        if duration_us is None:
            return None
        return max(1, math.ceil(duration_us / 1_000_000))
