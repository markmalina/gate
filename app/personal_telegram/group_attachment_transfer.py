"""Resume an owner-authorized Gate attachment and copy it to Dropbox once."""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import os
import re
import tempfile
from hashlib import sha256
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

import httpx
from pydantic import ValidationError

from app.personal_telegram.product_contract import MCP_RESOURCE
from app.personal_telegram.ru_group_attachment import (
    ATTACHMENT_PATH,
    ATTACHMENT_PROTECTION_MESSAGES,
    ATTACHMENT_REF_HEADER,
    ATTACHMENT_TOOL,
    GroupAttachment,
    GroupAttachmentQuery,
    checked_attachment_filename,
)

_BLOCK = 4 * 1024 * 1024  # Dropbox content_hash uses 4 MiB blocks.
_API = "https://api.dropboxapi.com/2"
_CONTENT_API = "https://content.dropboxapi.com/2"


class TransferError(Exception):
    pass


def dropbox_destination(folder: str, filename: str) -> str:
    if not folder.startswith("/"):
        raise TransferError("dropbox_destination_invalid")
    try:
        parts = [checked_attachment_filename(part) for part in folder[1:].split("/")]
        return "/" + "/".join([*parts, checked_attachment_filename(filename)])
    except ValueError:
        raise TransferError("dropbox_destination_invalid") from None


async def _lookup(
    client: httpx.AsyncClient, bearer: str, query: GroupAttachmentQuery,
) -> GroupAttachment:
    try:
        response = await client.post(
            MCP_RESOURCE,
            headers={"Authorization": f"Bearer {bearer}", "Accept": "application/json"},
            json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {
                    "name": ATTACHMENT_TOOL, "arguments": query.model_dump(exclude_none=True),
                },
            },
        )
        if response.status_code in {401, 403}:
            raise TransferError("group_attachment_access_denied")
        response.raise_for_status()
        result = response.json()["result"]
        data = result["structuredContent"]
        if result.get("isError"):
            code = data.get("error")
            if isinstance(code, str) and code.startswith(("group_attachment_", "ru_")):
                raise TransferError(code)
            raise TransferError("group_attachment_lookup_failed")
        return GroupAttachment.model_validate({
            key: data[key] for key in GroupAttachment.model_fields
        })
    except (httpx.HTTPError, KeyError, TypeError, ValueError):
        raise TransferError("group_attachment_lookup_failed") from None


def _prefix_path(partial: Path) -> Path:
    return partial.with_name(f".{partial.name}.verified.json")


def _binding(media: GroupAttachment) -> str:
    fields = [media.version, media.message_id, media.size, media.filename, media.mime_type]
    return sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()


def _save_prefix(partial: Path, media: GroupAttachment, offset: int, digest: str) -> None:
    _save_state(_prefix_path(partial), {
        "source": _binding(media), "offset": offset, "sha256": digest,
    })


def _verified_prefix(partial: Path, media: GroupAttachment) -> tuple[int, str]:
    # Losing a checkpoint cannot turn an arbitrary local file into a proven source.
    checkpoint = _prefix_path(partial)
    try:
        if partial.is_symlink() or checkpoint.is_symlink() or checkpoint.stat().st_size > 512:
            raise ValueError
        data = json.loads(checkpoint.read_text())
        offset, digest = data["offset"], data["sha256"]
        if (
            data["source"] != _binding(media) or type(offset) is not int
            or not 0 <= offset <= partial.stat().st_size <= media.size
            or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)
        ):
            raise ValueError
        return offset, digest
    except (OSError, ValueError, KeyError, TypeError):
        raise TransferError("group_attachment_checkpoint_reread_required") from None


async def download_attachment(
    client: httpx.AsyncClient, bearer: str, media: GroupAttachment, partial: Path,
) -> None:
    start = 0
    digest = sha256()
    if partial.is_symlink():
        raise TransferError("group_attachment_checkpoint_reread_required")
    if partial.exists() and partial.stat().st_size:
        start, saved_digest = _verified_prefix(partial, media)
        remaining = start
        with partial.open("rb") as source:
            while remaining:
                chunk = source.read(min(_BLOCK, remaining))
                if not chunk:
                    raise TransferError("group_attachment_checkpoint_truncated")
                digest.update(chunk)
                remaining -= len(chunk)
        if digest.hexdigest() != saved_digest:
            raise TransferError("group_attachment_checkpoint_mismatch")
        if start == media.size:
            return
    etag = '"' + media.version + '"'
    try:
        async with client.stream(
            "GET", MCP_RESOURCE.removesuffix("/mcp") + ATTACHMENT_PATH,
            headers={
                "Authorization": f"Bearer {bearer}",
                ATTACHMENT_REF_HEADER: media.attachment_ref,
                "Range": f"bytes={start}-",
                "If-Match": etag,
                "Accept-Encoding": "identity",
            },
        ) as response:
            if response.status_code != 206:
                if response.status_code == 403:
                    try:
                        await response.aread()
                        detail = response.json().get("detail")
                    except (ValueError, AttributeError):
                        detail = None
                    if isinstance(detail, str) and detail in ATTACHMENT_PROTECTION_MESSAGES:
                        raise TransferError(detail)
                code = {
                    401: "group_attachment_access_denied",
                    403: "group_attachment_access_denied",
                    404: "group_attachment_unavailable",
                    410: "group_attachment_ref_invalid_or_expired",
                    412: "group_attachment_changed",
                    429: "group_attachment_rate_limited",
                }.get(response.status_code, "group_attachment_interrupted")
                raise TransferError(code)
            expected_range = f"bytes {start}-{media.size - 1}/{media.size}"
            if (
                response.headers.get("ETag") != etag
                or response.headers.get("Content-Length") != str(media.size - start)
                or response.headers.get("Content-Range") != expected_range
                or response.headers.get("Content-Encoding", "identity") != "identity"
            ):
                raise TransferError("group_attachment_range_invalid")
            with partial.open("r+b" if partial.exists() else "xb") as output:
                # A crash can leave an uncommitted tail beyond the last synced
                # checkpoint. Replace that tail only after validating the new 206.
                output.seek(start)
                output.truncate()
                offset = synced = start

                def sync() -> None:
                    output.flush()
                    os.fsync(output.fileno())
                    _save_prefix(partial, media, offset, digest.hexdigest())

                if not start:
                    sync()
                try:
                    async for data in response.aiter_bytes():
                        if offset + len(data) > media.size:
                            raise TransferError("group_attachment_range_invalid")
                        # Slice the transport buffer without assembling a second copy.
                        # A single large read may span multiple durable checkpoints.
                        view = memoryview(data)
                        while view:
                            length = min(len(view), 256 * 1024, _BLOCK - (offset - synced))
                            part = view[:length]
                            if output.write(part) != length:
                                raise TransferError("group_attachment_write_failed")
                            digest.update(part)
                            offset += length
                            view = view[length:]
                            if offset < media.size and offset - synced == _BLOCK:
                                sync()
                                synced = offset
                finally:
                    if synced < offset < media.size:
                        sync()
                if offset != media.size:
                    raise TransferError(
                        f"group_attachment_interrupted ({offset}/{media.size} bytes)"
                    )
                # Only a clean end of the range makes its final byte authoritative.
                sync()
    except httpx.HTTPError:
        saved = partial.stat().st_size if partial.exists() else start
        raise TransferError(f"group_attachment_interrupted ({saved}/{media.size} bytes)") from None


async def _download_with_refresh(
    client: httpx.AsyncClient, bearer: str, query: GroupAttachmentQuery,
    media: GroupAttachment, partial: Path,
) -> None:
    # Once HTTP headers are sent, expiry mid-stream looks like a short body.
    # A fresh lookup also checks current access before reusing a saved prefix.
    for attempt in range(3):
        try:
            await download_attachment(client, bearer, media, partial)
            return
        except TransferError as exc:
            reason = str(exc).split(" ", 1)[0]
            if attempt == 2 or reason not in {
                "group_attachment_ref_invalid_or_expired", "group_attachment_interrupted",
            }:
                raise
            if reason == "group_attachment_interrupted":
                await asyncio.sleep(2**attempt)
        refreshed = await _lookup(client, bearer, query)
        if refreshed.model_copy(update={"attachment_ref": media.attachment_ref}) != media:
            raise TransferError("group_attachment_changed")
        media = refreshed


def _file_hashes(source: Path, expected_size: int) -> tuple[str, str, list[bytes]]:
    blocks: list[bytes] = []
    original_digest = sha256()
    dropbox_digest = sha256()
    size = 0
    with source.open("rb") as stream:
        while chunk := stream.read(_BLOCK):
            size += len(chunk)
            original_digest.update(chunk)
            blocks.append(sha256(chunk).digest())
            dropbox_digest.update(blocks[-1])
    if size != expected_size:
        raise TransferError("group_attachment_local_size_mismatch")
    return original_digest.hexdigest(), dropbox_digest.hexdigest(), blocks


class _SessionExpired(TransferError):
    pass


def _save_state(checkpoint: Path, cursor: dict[str, Any]) -> None:
    # Only the local transfer client holds the opaque cursor. Never log it.
    encoded = json.dumps(cursor, separators=(",", ":")).encode()
    fd, name = tempfile.mkstemp(dir=checkpoint.parent)
    staging = Path(name)
    try:
        with os.fdopen(fd, "wb") as temp:
            if temp.write(encoded) != len(encoded):
                raise TransferError("group_attachment_write_failed")
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(staging, checkpoint)
        parent_fd = os.open(checkpoint.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)
    finally:
        staging.unlink(missing_ok=True)


def _load_cursor(checkpoint: Path, size: int) -> tuple[str, int]:
    try:
        cursor = json.loads(checkpoint.read_text())
        session, offset = cursor["session_id"], cursor["offset"]
        if (
            not isinstance(session, str) or not session
            or type(offset) is not int or not _BLOCK <= offset < size or offset % _BLOCK
        ):
            raise ValueError
        return session, offset
    except (ValueError, KeyError, TypeError):
        raise TransferError("dropbox_checkpoint_invalid") from None


class DropboxTransfer:
    def __init__(self, client: httpx.AsyncClient, bearer: str) -> None:
        self.client = client
        self.auth = {"Authorization": f"Bearer {bearer}"}

    async def _stat(self, path: str) -> dict[str, Any] | None:
        try:
            response = await self.client.post(
                _API + "/files/get_metadata", headers=self.auth, json={"path": path},
            )
            if response.status_code in {401, 403}:
                raise TransferError("dropbox_access_denied")
            payload = response.json()
            if response.status_code == 409 and payload.get("error", {}).get(".tag") == "path":
                if payload["error"].get("path", {}).get(".tag") == "not_found":
                    return None
            response.raise_for_status()
            if not isinstance(payload, dict):
                raise ValueError("Invalid Dropbox metadata")
            return payload
        except (httpx.HTTPError, ValueError, AttributeError):
            raise TransferError("dropbox_metadata_unavailable") from None

    async def _upload(self, endpoint: str, fields: dict[str, Any], data: bytes) -> dict[str, Any]:
        try:
            response = await self.client.post(
                _CONTENT_API + "/files/" + endpoint,
                headers={
                    **self.auth,
                    "Content-Type": "application/octet-stream",
                    "Dropbox-API-Arg": json.dumps(fields, ensure_ascii=True, separators=(",", ":")),
                },
                content=data,
            )
            if response.status_code in {401, 403}:
                raise TransferError("dropbox_access_denied")
            if response.status_code == 409 and endpoint == "upload_session/append_v2":
                error = response.json().get("error", {})
                if isinstance(error, dict):
                    if error.get(".tag") == "not_found":
                        raise _SessionExpired("dropbox_session_expired")
                    if not data and error.get(".tag") == "incorrect_offset":
                        return {"correct_offset": error.get("correct_offset")}
            response.raise_for_status()
            if not response.content:
                return {}
            result = response.json()
            if result is None and endpoint == "upload_session/append_v2":
                return {}
            if not isinstance(result, dict):
                raise ValueError("Invalid Dropbox upload response")
            return result
        except (httpx.HTTPError, ValueError, AttributeError):
            raise TransferError("dropbox_upload_unconfirmed") from None

    async def _resume(self, checkpoint: Path, size: int) -> tuple[str, int]:
        session, offset = _load_cursor(checkpoint, size)
        # An empty append reconciles a lost ACK without sending any bytes twice.
        result = await self._upload("upload_session/append_v2", {
            "cursor": {"session_id": session, "offset": offset},
        }, b"")
        confirmed = result.get("correct_offset", offset)
        if (
            type(confirmed) is not int or confirmed not in (offset, offset + _BLOCK)
            or confirmed >= size
        ):
            raise TransferError("dropbox_session_offset_invalid")
        return session, confirmed

    async def _send(
        self, path: str, source: Path, size: int, checkpoint: Path,
        *, verified: list[bytes] | None = None,
    ) -> None:
        commit = {
            "path": path, "mode": "add", "autorename": False, "strict_conflict": True, "mute": True,
        }
        with source.open("rb") as stream:
            def read_block(offset: int) -> bytes:
                length = min(_BLOCK, size - offset)
                chunk = stream.read(length)
                if len(chunk) != length:
                    raise TransferError("group_attachment_local_size_mismatch")
                if verified is not None and sha256(chunk).digest() != verified[offset // _BLOCK]:
                    raise TransferError("group_attachment_checkpoint_mismatch")
                return chunk

            if size <= _BLOCK:
                chunk = read_block(0)
                await self._upload("upload", commit, chunk)
                return
            resume = None
            if checkpoint.exists():
                try:
                    resume = await self._resume(checkpoint, size)
                except _SessionExpired:
                    # Only an explicit not_found allows a new session.
                    checkpoint.unlink()
            if resume is None:
                chunk = read_block(0)
                started = await self._upload("upload_session/start", {}, chunk)
                session = started.get("session_id")
                if not isinstance(session, str) or not session:
                    raise TransferError("dropbox_upload_unconfirmed")
                offset = len(chunk)
            else:
                session, offset = resume
                stream.seek(offset)
            while offset < size:
                cursor = {"session_id": session, "offset": offset}
                _save_state(checkpoint, cursor)
                chunk = read_block(offset)
                offset += len(chunk)
                if offset == size:
                    await self._upload("upload_session/finish", {
                        "cursor": cursor, "commit": commit,
                    }, chunk)
                else:
                    await self._upload("upload_session/append_v2", {"cursor": cursor}, chunk)

    async def copy(
        self, source: Path, media: GroupAttachment, folder: str, *,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        path = dropbox_destination(folder, media.filename)
        offset, pinned = _verified_prefix(source, media)
        original_digest, dropbox_digest, blocks = _file_hashes(source, media.size)
        if offset != media.size or pinned != original_digest:
            raise TransferError("group_attachment_checkpoint_mismatch")
        if expected_sha256 is not None and original_digest != expected_sha256:
            raise TransferError("group_attachment_sha256_mismatch")
        binding = sha256(json.dumps([media.version, path, original_digest]).encode()).hexdigest()
        checkpoint = source.with_name(f".dropbox-{binding}.json")
        prior = await self._stat(path)
        outcome = "already_present"
        if prior is None:
            try:
                await self._send(path, source, media.size, checkpoint, verified=blocks)
                outcome = "uploaded"
            except TransferError as exc:
                if str(exc) != "dropbox_upload_unconfirmed":
                    raise
                # A lost response or a competing upload can have committed the file.
                outcome = "verified_after_unknown"
            prior = await self._stat(path)
            if prior is None:
                raise TransferError("dropbox_upload_unconfirmed")
        receipt = self._verified(
            prior, path, media, original_digest, dropbox_digest, outcome,
        )
        checkpoint.unlink(missing_ok=True)
        return receipt

    async def reuse(
        self, hashes: Path, media: GroupAttachment, folder: str, expected_sha256: str | None,
    ) -> dict[str, Any] | None:
        if not hashes.exists():
            return None
        try:
            saved = json.loads(hashes.read_text())
            original, digest = saved["sha256"], saved["dropbox_content_hash"]
            if not all(
                isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value)
                for value in (original, digest)
            ):
                return None
        except (ValueError, KeyError, TypeError):
            return None
        if expected_sha256 is not None and original != expected_sha256:
            raise TransferError("group_attachment_sha256_mismatch")
        path = dropbox_destination(folder, media.filename)
        prior = await self._stat(path)
        if prior is None:
            return None
        return self._verified(prior, path, media, original, digest, "already_present")

    @staticmethod
    def _verified(
        prior: dict[str, Any], path: str, media: GroupAttachment,
        original_digest: str, dropbox_digest: str, outcome: str,
    ) -> dict[str, Any]:
        filename = path.rsplit("/", 1)[-1]
        if (
            prior.get(".tag") != "file" or prior.get("name") != filename
            or prior.get("size") != media.size or prior.get("content_hash") != dropbox_digest
        ):
            raise TransferError("dropbox_destination_conflict_or_mismatch")
        display_path = prior.get("path_display")
        if not isinstance(display_path, str) or display_path.casefold() != path.casefold():
            raise TransferError("dropbox_destination_conflict_or_mismatch")
        return {
            "state": outcome,
            "filename": filename,
            "size_bytes": media.size,
            "sha256": original_digest,
            "dropbox_content_hash": dropbox_digest,
            "dropbox_path": display_path,
            "dropbox_url": "https://www.dropbox.com/home" + quote(
                display_path.rsplit("/", 1)[0], safe="/",
            ) + "?" + urlencode({"preview": filename}),
        }


async def _run(args: argparse.Namespace) -> dict[str, Any]:
    expected_sha256 = args.expected_sha256
    if expected_sha256 is not None:
        if re.fullmatch(r"[0-9a-fA-F]{64}", expected_sha256) is None:
            raise TransferError("group_attachment_expected_sha256_invalid")
        expected_sha256 = expected_sha256.lower()
    gate_token = os.environ.get("GATE_M_OAUTH_TOKEN")
    dropbox_token = os.environ.get("GATE_ATTACHMENT_DROPBOX_TOKEN")
    if not gate_token or not dropbox_token:
        raise TransferError("gate_or_dropbox_oauth_token_missing")
    query = GroupAttachmentQuery(
        message_link=args.message_link, message_ref=args.message_ref, peer_ref=args.peer_ref,
        peer_id=args.peer_id, message_id=args.message_id,
    )
    async with httpx.AsyncClient(timeout=35, follow_redirects=False, trust_env=False) as client:
        media = await _lookup(client, gate_token, query)
        # Reject the destination before a network transfer and keep partials owner-private.
        dropbox_destination(args.dropbox_folder, media.filename)
        working = args.work_dir / media.version
        working.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (working / "lock").open("ab") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise TransferError("group_attachment_transfer_running") from None
            partial = working / "original.part"
            dropbox = DropboxTransfer(client, dropbox_token)
            hashes = working / "hashes.json"
            if not partial.exists():
                existing = await dropbox.reuse(hashes, media, args.dropbox_folder, expected_sha256)
                if existing is not None:
                    return existing
                if _prefix_path(partial).exists():
                    raise TransferError("group_attachment_checkpoint_reread_required")
            await _download_with_refresh(client, gate_token, query, media, partial)
            # A long download or restart may span a change in permissions.
            current = await _lookup(client, gate_token, query)
            if current.model_copy(update={"attachment_ref": media.attachment_ref}) != media:
                raise TransferError("group_attachment_changed")
            try:
                receipt = await dropbox.copy(
                    partial, media, args.dropbox_folder, expected_sha256=expected_sha256,
                )
            except TransferError as exc:
                if str(exc) == "group_attachment_sha256_mismatch":
                    partial.unlink()
                    _prefix_path(partial).unlink(missing_ok=True)
                raise
            _save_state(hashes, {
                "sha256": receipt["sha256"],
                "dropbox_content_hash": receipt["dropbox_content_hash"],
            })
            partial.unlink()
            _prefix_path(partial).unlink(missing_ok=True)
            return receipt


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--message-link")
    source.add_argument("--message-ref")
    source.add_argument("--peer-ref")
    source.add_argument("--peer-id", type=int)
    parser.add_argument("--message-id", type=int)
    parser.add_argument("--dropbox-folder", required=True)
    parser.add_argument("--expected-sha256", help="SHA-256 of the known original")
    parser.add_argument("--work-dir", type=Path, default=Path.home() / ".cache/gate-attachments")
    args = parser.parse_args()
    try:
        receipt = asyncio.run(_run(args))
    except ValidationError:
        parser.exit(2, "Invalid Telegram message selector.\n")
    except (OSError, TransferError) as exc:
        reason = "local_transfer_io_error" if isinstance(exc, OSError) else str(exc)
        parser.exit(1, reason + "\n")
    print(json.dumps(receipt, ensure_ascii=False))


if __name__ == "__main__":
    main()
