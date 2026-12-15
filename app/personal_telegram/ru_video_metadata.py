"""Read Telegram video metadata from the bytes that will be approved."""

import asyncio
import json
import math
import subprocess
from tempfile import NamedTemporaryFile
from typing import TypedDict

from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.rx_telegram import Upload


class VideoMetadata(TypedDict):
    duration: float
    width: int
    height: int
    has_audio: bool
    supports_streaming: bool


def _fast_start(data: bytes) -> bool:
    """The MP4 index must precede media data for progressive playback."""
    offset = 0
    while offset + 8 <= len(data):
        size = int.from_bytes(data[offset:offset + 4])
        kind = data[offset + 4:offset + 8]
        header = 8
        if size == 1:
            header = 16
            size = int.from_bytes(data[offset + 8:offset + 16])
        if not header <= size <= len(data) - offset:
            return False
        if kind in (b"moov", b"mdat"):
            return kind == b"moov"
        offset += size
    return False


async def probe_mp4(file: Upload) -> VideoMetadata:
    if not file.filename.lower().endswith(".mp4"):
        raise CommandRuntimeError("ru_video_mp4_required")
    return await asyncio.to_thread(_probe_mp4, file.data)


def _probe_mp4(data: bytes) -> VideoMetadata:
    try:
        with NamedTemporaryFile(suffix=".mp4") as source:
            source.write(data)
            source.flush()
            result = subprocess.run(
                [
                    "ffprobe", "-v", "error", "-protocol_whitelist", "file",
                    "-f", "mov", "-enable_drefs", "0", "-show_entries",
                    "stream=codec_name,codec_type,width,height,duration:"
                    "stream_disposition=attached_pic:format=duration:format_tags=major_brand",
                    "-of", "json", source.name,
                ],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=5,
            )
    except OSError:
        raise CommandRuntimeError("ru_video_probe_unavailable") from None
    except subprocess.SubprocessError:
        raise CommandRuntimeError("ru_video_mp4_unreadable") from None

    try:
        report = json.loads(result.stdout)
        streams, container = report["streams"], report["format"]
        brand = container["tags"]["major_brand"]
        if brand in {"qt  ", "mjp2"} or brand.startswith(("3gp", "3g2")):
            raise ValueError
        video = next(
            stream for stream in streams if stream["codec_type"] == "video"
            and stream.get("codec_name") and not stream["disposition"]["attached_pic"]
        )
        stream_duration = video.get("duration")
        duration = float(
            container["duration"] if stream_duration in (None, "N/A") else stream_duration
        )
        width, height = video["width"], video["height"]
        if not math.isfinite(duration) or duration <= 0 or min(width, height) <= 0:
            raise ValueError
        return {
            "duration": duration, "width": width, "height": height,
            "has_audio": any(stream["codec_type"] == "audio" for stream in streams),
            "supports_streaming": _fast_start(data),
        }
    except (KeyError, StopIteration, TypeError, ValueError):
        raise CommandRuntimeError("ru_video_mp4_unreadable") from None
