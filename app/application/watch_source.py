"""Watch source validation shared by queue consumers and one-off commands."""

from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import TypedDict, cast

from app.models.watch_voice import WATCH_VOICE_SOURCE_LIMIT_BYTES

PATH = "/Alpha/Voice"
SOURCE_LIMIT = WATCH_VOICE_SOURCE_LIMIT_BYTES
RECOVERY_SOURCE_LIMIT = 25 * 1024 * 1024
MAX_DURATION = 60 * 60


class WatchVoiceError(RuntimeError):
    def __init__(self, code: str, *, unknown: bool = False) -> None:
        self.code = code
        self.unknown = unknown
        super().__init__(code)


class WatchEntry(TypedDict):
    id: str
    rev: str
    server_modified: str
    path_display: str
    name: str
    size: int


def source_entry(entry: object) -> WatchEntry | None:
    if not isinstance(entry, dict) or entry.get(".tag") != "file":
        return None
    path, name = entry.get("path_display"), entry.get("name")
    if not isinstance(path, str) or not path.casefold().startswith(PATH.casefold() + "/"):
        return None
    if not isinstance(name, str) or PurePosixPath(name).suffix.lower() not in {
        ".m4a",
        ".mp4",
        ".mp3",
        ".wav",
        ".ogg",
        ".webm",
        ".flac",
    }:
        return None
    if len(path) > 1024 or len(name) > 255:
        raise WatchVoiceError("watch_voice_source_name_limit")
    if type(entry.get("size")) is not int or not 0 < entry["size"] <= SOURCE_LIMIT:
        raise WatchVoiceError("watch_voice_source_size_limit")
    for key in ("id", "rev", "server_modified"):
        if not isinstance(entry.get(key), str) or not entry[key] or len(entry[key]) > 255:
            raise WatchVoiceError("watch_voice_source_metadata_invalid")
    return cast(WatchEntry, entry)


def timestamp(value: str) -> datetime:
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise WatchVoiceError("watch_voice_source_time_invalid") from None
    if result.tzinfo is None:
        raise WatchVoiceError("watch_voice_source_time_invalid")
    return result.astimezone(UTC)
