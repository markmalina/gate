"""One exact account, route, audience and immutable Work file per owner decision."""

import asyncio
import hashlib
import io
import json
import subprocess
from tempfile import NamedTemporaryFile
from typing import Literal, TypedDict

from PIL import Image
from pydantic import Field, StrictBool, model_validator

from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.ru_video_metadata import _fast_start
from app.personal_telegram.rx_contract import RxInput, WorkFile
from app.personal_telegram.rx_operations import canonical, load_work_files
from app.personal_telegram.rx_telegram import Upload


class Preview(TypedDict):
    account: str
    route: str
    kind: str
    request_key: str
    caption: str
    audience: str
    hours: int
    protect_content: bool
    pinned: bool
    file: dict[str, object]


class StoryCheck(RxInput):
    route: Literal["business", "mtproto"]


class StoryPrepare(StoryCheck):
    request_key: str = Field(pattern=r"^[a-zA-Z0-9._:-]{8,96}$")
    files: list[WorkFile] = Field(min_length=1, max_length=1)
    kind: Literal["photo", "video"]
    caption: str = Field(max_length=2048)
    audience: Literal["telegram_default", "everyone", "contacts", "close_friends"]
    hours: Literal[6, 12, 24, 48]
    protect_content: StrictBool

    @model_validator(mode="after")
    def validate_story(self) -> "StoryPrepare":
        if (self.route == "business") != (self.audience == "telegram_default"):
            raise ValueError("Business cannot select viewers. MTProto requires explicit privacy.")
        if "\x00" in self.caption or len(self.caption.encode("utf-16-le")) > 4096:
            raise ValueError("Invalid caption")
        return self


class StoryExecute(StoryPrepare):
    operation_id: str = Field(pattern=r"^story_[0-9a-f]{32}$")
    approval: str = Field(min_length=64, max_length=1400, repr=False)
    confirm_publication: StrictBool

    @model_validator(mode="after")
    def confirm(self) -> "StoryExecute":
        if not self.confirm_publication:
            raise ValueError("Owner confirmation required")
        return self


class StoryResult(StoryCheck):
    operation_id: str = Field(pattern=r"^story_[0-9a-f]{32}$")


STORIES: dict[str, type[StoryCheck]] = {"story_check": StoryCheck, "story_prepare": StoryPrepare,
           "story_execute": StoryExecute, "story_result": StoryResult}


def video_info(data: bytes, business: bool) -> dict[str, object]:
    if not _fast_start(data):
        raise ValueError
    with NamedTemporaryFile(suffix=".mp4") as source:
        source.write(data)
        source.flush()
        out = subprocess.run([
            "ffprobe", "-v", "error", "-protocol_whitelist", "file", "-f", "mov",
            "-enable_drefs", "0", "-select_streams", "v:0", "-show_entries",
            "stream=codec_name,width,height:format=duration:packet=pts_time,flags",
            "-read_intervals", "%+#8000", "-of", "json", source.name,
        ], check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=6)
    report = json.loads(out.stdout)
    stream, = report["streams"]
    w, h = stream["width"], stream["height"]
    codec = stream["codec_name"]
    duration = float(report["format"]["duration"])
    if not (0 < duration <= 60 and 0 < w < h <= 3840 and codec in {"hevc", "h264"}):
        raise ValueError
    if business:
        keys = sorted(float(p["pts_time"]) for p in report["packets"] if "K" in p["flags"])
        if ((w, h, codec) != (720, 1280, "hevc") or not keys or abs(keys[0]) > 0.05
                or any(b - a > 1.05 for a, b in zip(keys, keys[1:] + [duration], strict=True))):
            raise ValueError
    return {"width": w, "height": h, "duration": duration, "codec": codec}


def inspect_story(file: Upload, query: StoryPrepare) -> dict[str, object]:
    try:
        if query.kind == "video":
            return video_info(file.data, query.route == "business")
        with Image.open(io.BytesIO(file.data), formats=["JPEG", "PNG"]) as image:
            if image.size != (1080, 1920) or getattr(image, "is_animated", False):
                raise ValueError
            fmt = image.format
            image.verify()
        return {"width": 1080, "height": 1920, "codec": fmt}
    except (OSError, ValueError, IndexError, KeyError, TypeError, subprocess.SubprocessError,
            Image.DecompressionBombError, SyntaxError):
        raise CommandRuntimeError("story_invalid_" + query.kind) from None


async def prepare_file(
    account: str, query: StoryPrepare, hosts: tuple[str, ...],
) -> tuple[Upload, Preview, str]:
    limit = 30_000_000 if query.kind == "video" else 10_000_000
    async with asyncio.timeout(22):
        file, = await load_work_files(query.files, hosts, limit=limit)
        media = await asyncio.to_thread(inspect_story, file, query)
    preview = Preview(
        account=account, route=query.route, kind=query.kind, request_key=query.request_key,
        caption=query.caption, audience=query.audience, hours=query.hours,
        protect_content=query.protect_content, file={**file.public(), **media}, pinned=False,
    )
    return file, preview, hashlib.sha256(canonical(preview)).hexdigest()
