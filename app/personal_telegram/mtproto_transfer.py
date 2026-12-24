"""Bounded MTProto upload. No operation here can publish a message."""

import asyncio
import hashlib
import secrets
from typing import Any

import httpx

from app.personal_telegram import mtproto_large
from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.rx_contract import MediaSend
from app.personal_telegram.rx_operations import load_work_files
from app.personal_telegram.rx_telegram import Upload

MAX_BATCH = 100 * 1024 * 1024
PART = 512 * 1024
WINDOW = 4


async def download_work_files(query: MediaSend, hosts: tuple[str, ...]) -> list[Upload]:
    for attempt in range(2):
        try:
            async with asyncio.timeout(15):
                return await load_work_files(query.files, hosts, limit=MAX_BATCH)
        except (httpx.TransportError, TimeoutError):
            if attempt:
                raise CommandRuntimeError("media_work_download_timeout") from None
    raise AssertionError


async def upload_parts(client: Any, file: Upload) -> Any:
    from telethon.tl import functions, types  # type: ignore[import-untyped]

    size = len(file.data)
    if size <= PART:
        return await client.upload_file(file.data, file_name=file.filename)
    count = (size + PART - 1) // PART
    big = size > 10 * 1024 * 1024
    identifier = secrets.randbits(63) or 1

    async def save(index: int) -> None:
        block = file.data[index * PART:(index + 1) * PART]
        request = (
            functions.upload.SaveBigFilePartRequest(identifier, index, count, block) if big
            else functions.upload.SaveFilePartRequest(identifier, index, block)
        )
        for attempt in range(2):
            try:
                async with asyncio.timeout(14 if size > mtproto_large.INLINE else 6):
                    if await client(request):
                        return
                raise CommandRuntimeError("media_part_rejected")
            except OSError:
                if attempt:
                    raise

    for start in range(0, count, WINDOW):
        results = await asyncio.gather(
            *(save(i) for i in range(start, min(start + WINDOW, count))),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result
    if big:
        return types.InputFileBig(identifier, count, file.filename)
    # Telegram's small-file wire format requires this checksum.
    checksum = hashlib.md5(file.data, usedforsecurity=False).hexdigest()
    return types.InputFile(identifier, count, file.filename, checksum)
