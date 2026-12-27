"""Private Dropbox originals. No shared links, redirects or overwrite operations."""

import asyncio
import hashlib
import json
from dataclasses import dataclass
from typing import Any

import httpx

from app.application.telegram_voice_transcription import MAX_SOURCE_AUDIO_BYTES
from app.core.config import DROPBOX_CALL_INBOX_PATH, Settings
from app.infrastructure.dropbox_audio import _refresh_access_token, _verify_account_id
from app.models.domain import PhoneCallRecording, TelegramVoiceArchive
from app.models.watch_voice import WatchVoiceNote

Archive = PhoneCallRecording | TelegramVoiceArchive | WatchVoiceNote
API = "https://api.dropboxapi.com/2/files/"
CONTENT = "https://content.dropboxapi.com/2/files/"


class UnsafeOriginal(RuntimeError):
    pass


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def check_bytes(data: bytes, size: int, sha: str) -> None:
    if not 0 < size <= MAX_SOURCE_AUDIO_BYTES or len(data) != size or digest(data) != sha:
        raise UnsafeOriginal("audio_integrity")


@dataclass(frozen=True)
class Original:
    file_id: str
    revision: str
    # Only existing recordings in the two owner intake roots can bind a shared parent.
    source_path: str = ""

    def parent(self, meta: dict[str, Any]) -> str:
        shared = meta.get("sharing_info")
        legacy = meta.get("parent_shared_folder_id")
        path = meta.get("path_lower")
        if self.source_path and (
            not isinstance(path, str)
            or path.casefold() != self.source_path.casefold()
            or any(part in {"", ".", ".."} for part in path.split("/")[1:])
        ):
            raise UnsafeOriginal("untrusted_parent")
        if shared is None:
            if legacy is not None:
                raise UnsafeOriginal("ambiguous_parent")
            return ""
        folder = shared.get("parent_shared_folder_id") if isinstance(shared, dict) else None
        if (
            not isinstance(folder, str)
            or not folder
            or "\n" in folder
            or (legacy is not None and legacy != folder)
            or not self.source_path
        ):
            raise UnsafeOriginal("untrusted_parent")
        return digest(f"{folder}\n{path}".encode())

    def check(self, meta: dict[str, Any], size: int, parent_digest: str) -> None:
        if self.parent(meta) != parent_digest:
            raise UnsafeOriginal("changed_parent")
        # Generic lookup and uploads still reject all shared files.
        plain = {
            k: v for k, v in meta.items() if k not in {"sharing_info", "parent_shared_folder_id"}
        }
        if Original.parse(plain, size) != Original(self.file_id, self.revision):
            raise UnsafeOriginal("revision_changed")

    @classmethod
    def parse(cls, meta: dict[str, Any], size: int) -> "Original":
        fid, rev = meta.get("id"), meta.get("rev")
        if (
            not isinstance(fid, str)
            or not fid.startswith("id:")
            or len(fid) < 4
            or not isinstance(rev, str)
            or not rev
            or meta.get("size") != size
            or meta.get("sharing_info") is not None
            or meta.get("parent_shared_folder_id") is not None
            or meta.get("has_explicit_shared_members") is True
            or meta.get("is_downloadable") is False
            or meta.get(".tag", "file") != "file"
        ):
            raise UnsafeOriginal("dropbox_metadata")
        return cls(fid, rev)


def source(row: Archive) -> Original | None:
    if isinstance(row, PhoneCallRecording):
        path = row.source_path
        allowed = path.casefold().startswith(DROPBOX_CALL_INBOX_PATH.casefold() + "/")
        return Original(row.source_file_id, row.source_revision, path if allowed else "")
    if isinstance(row, WatchVoiceNote):
        path = row.source_path
        return Original(
            row.file_id, row.revision, path if path.casefold().startswith("/alpha/voice/") else ""
        )
    return None


class Originals:
    def __init__(self, http: httpx.AsyncClient, token: str):
        self.http = http
        self.headers = {"Authorization": f"Bearer {token}"}

    @classmethod
    async def connect(cls, settings: Settings, http: httpx.AsyncClient) -> "Originals":
        if not settings.dropbox_call_account_id:
            raise UnsafeOriginal("missing_account")
        token = await _refresh_access_token(settings, http)
        await _verify_account_id(settings, http, token)
        return cls(http, token)

    async def _rpc(self, name: str, **args: Any) -> dict[str, Any]:
        response = await self.http.post(API + name, headers=self.headers, json=args)
        response.raise_for_status()
        meta = response.json()
        if not isinstance(meta, dict):
            raise UnsafeOriginal("invalid_response")
        return meta

    async def _check_directory(self, ref: Original, meta: dict[str, Any]) -> None:
        if not ref.source_path:
            return
        # A file response alone may omit sharing_info. Never infer a private
        # source when the containing directory contradicts the file.
        path = meta["path_lower"].rsplit("/", 1)[0]
        try:
            folder = await self._rpc("get_metadata", path=path)
        except httpx.HTTPStatusError as exc:
            # protect_missing must only interpret a 409 for the file itself.
            raise UnsafeOriginal("directory_unavailable") from exc
        if folder.get(".tag") != "folder" or folder.get("path_lower") != path:
            raise UnsafeOriginal("directory_mismatch")
        shared = folder.get("sharing_info")
        parent = None
        if shared is not None:
            if not isinstance(shared, dict):
                raise UnsafeOriginal("ambiguous_parent")
            parent = shared.get("shared_folder_id") or shared.get("parent_shared_folder_id")
            if not isinstance(parent, str) or not parent:
                raise UnsafeOriginal("ambiguous_parent")
        legacy = folder.get("parent_shared_folder_id")
        if legacy is not None and legacy != parent:
            raise UnsafeOriginal("ambiguous_parent")
        if parent != (meta.get("sharing_info") or {}).get("parent_shared_folder_id"):
            raise UnsafeOriginal("directory_mismatch")

    async def bind(self, ref: Original, size: int) -> str:
        meta = await self._rpc("get_metadata", path=ref.file_id)
        pin = ref.parent(meta)
        ref.check(meta, size, pin)
        await self._check_directory(ref, meta)
        return pin

    async def read(self, ref: Original, size: int, sha: str, parent_digest: str = "") -> bytes:
        if not ref.file_id.startswith("id:") or not 0 < size <= MAX_SOURCE_AUDIO_BYTES:
            raise UnsafeOriginal("invalid_source")
        headers = {**self.headers, "Dropbox-API-Arg": json.dumps({"path": ref.file_id})}
        async with self.http.stream("POST", CONTENT + "download", headers=headers) as res:
            res.raise_for_status()
            meta = json.loads(res.headers["Dropbox-API-Result"])
            ref.check(meta, size, parent_digest)
            buf = bytearray()
            async for chunk in res.aiter_bytes():
                if len(buf) + len(chunk) > size:
                    raise UnsafeOriginal("oversize")
                buf.extend(chunk)
        data = bytes(buf)
        check_bytes(data, size, sha)
        return data

    async def confirm(self, ref: Original, size: int, parent_digest: str = "") -> None:
        meta = await self._rpc("get_metadata", path=ref.file_id)
        ref.check(meta, size, parent_digest)
        await self._check_directory(ref, meta)

    async def protect_missing(self, ref: Original, data: bytes) -> None:
        """Protect a confirmed missing source separately. Never authorize local removal."""
        try:
            await self.confirm(ref, len(data))
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 409:
                raise
            error = exc.response.json()["error"]
            if error[".tag"] != "path" or error["path"][".tag"] != "not_found":
                raise
        else:
            raise UnsafeOriginal("source_present")
        private = await self.locate(data, upload=True)
        await self.read(private, len(data), digest(data))
        await self.confirm(private, len(data))

    async def locate(self, data: bytes, *, upload: bool = False) -> Original:
        """Only for an explicitly authorized full-account search / private import."""
        block = 4 * 1024 * 1024
        content_hash = digest(
            b"".join(
                hashlib.sha256(data[i : i + block]).digest() for i in range(0, len(data), block)
            )
        )
        page = await self._rpc("list_folder", path="", recursive=True, include_mounted_folders=True)
        for _ in range(500):
            for entry in page["entries"]:
                if entry[".tag"] == "file" and entry["size"] == len(data):
                    if entry["content_hash"] == content_hash:
                        return Original.parse(entry, len(data))
            if page["has_more"] is False:
                break
            page = await self._rpc("list_folder/continue", cursor=page["cursor"])
        else:
            raise UnsafeOriginal("incomplete_inventory")
        if not upload:
            raise UnsafeOriginal("not_archived")
        # A retry starts with inventory. A racing write to this key cannot replace it.
        args = {
            "path": f"/GateAudio-{digest(data)}.bin",
            "mode": "add",
            "autorename": False,
            "strict_conflict": True,
            "mute": True,
        }
        response = await self.http.post(
            CONTENT + "upload",
            headers={
                **self.headers,
                "Dropbox-API-Arg": json.dumps(args),
                "Content-Type": "application/octet-stream",
            },
            content=data,
        )
        response.raise_for_status()
        return Original.parse(response.json(), len(data))


async def original_bytes(row: Archive, settings: Settings | None) -> bytes | None:
    """Never substitute a remote object for a present but damaged local copy."""
    data = row.data
    if data is not None:
        if not isinstance(data, bytes) or type(row.size_bytes) is not int:
            return None
        try:
            if len(data) >= 1024 * 1024:
                await asyncio.to_thread(check_bytes, data, row.size_bytes, row.sha256)
            else:
                check_bytes(data, row.size_bytes, row.sha256)
        except UnsafeOriginal:
            return None
        return data
    if settings is None:
        return None
    if isinstance(row, PhoneCallRecording) and (
        row.source_account_id != settings.dropbox_call_account_id
        or row.workspace_key != settings.gate_workspace_id
    ):
        return None
    receipt = row.original_receipt
    if (
        not isinstance(receipt, dict)
        or receipt.get("account") != settings.dropbox_call_account_id
        or (
            receipt.get("workspace") != settings.gate_workspace_id
            or receipt.get("row") != str(row.id)
            or receipt.get("sha256") != row.sha256
        )
    ):
        return None
    try:
        ref = source(row) or Original(receipt["file_id"], receipt["revision"])
        if (ref.file_id, ref.revision) != (receipt["file_id"], receipt["revision"]):
            return None
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as http:
            store = await Originals.connect(settings, http)
            return await store.read(
                ref, row.size_bytes, row.sha256, receipt.get("parent_digest", "")
            )
    except (RuntimeError, ValueError, KeyError, TypeError, AttributeError, httpx.HTTPError):
        return None
