"""Convert one local owner-selected video to a new Telegram Story MP4. No upload."""

import argparse
import hashlib
import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from app.personal_telegram.story_contract import video_info


def prepare(source: Path, destination: Path) -> None:
    if destination.exists() or destination.suffix.lower() != ".mp4" or not source.is_file():
        raise ValueError("Choose a local input and an unused .mp4 output")
    with TemporaryDirectory() as directory:
        path = Path(directory) / "story.mp4"
        subprocess.run([
            "ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file",
            "-i", str(source.resolve()), "-map", "0:v:0", "-map", "0:a:0?", "-map_metadata", "-1",
            "-map_chapters", "-1", "-vf",
            "scale=720:1280:force_original_aspect_ratio=decrease:force_divisible_by=2,"
            "pad=720:1280:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30",
            "-pix_fmt", "yuv420p", "-c:v", "libx265", "-preset", "fast", "-crf", "21",
            "-x265-params", "keyint=30:min-keyint=30:scenecut=0:open-gop=0:"
            "vbv-maxrate=3550:vbv-bufsize=3550:pools=4:log-level=error",
            "-c:a", "aac", "-b:a", "128k", "-tag:v", "hvc1", "-movflags", "+faststart",
            "-fs", "31000000", "-t", "61", "-n", str(path),
        ], check=True, timeout=600)
        data = path.read_bytes()
        if len(data) > 30_000_000:
            raise ValueError("Video too large. Do not truncate or publish.")
        info = video_info(data, True)
        with destination.open("xb") as out:
            out.write(data)
        print(json.dumps({**info, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    prepare(args.source, args.destination)
