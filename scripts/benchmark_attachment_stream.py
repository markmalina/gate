"""H3. Run from a checkout with PYTHONPATH=. and a synthetic local HTTP transport."""

import asyncio
import hashlib
import json
import tempfile
import time
import tracemalloc
from pathlib import Path

import httpx
from app.personal_telegram.group_attachment_transfer import GroupAttachment, download_attachment

SIZE = 100 << 20
BLOCK = bytes(range(256)) * 1024
MEDIA = GroupAttachment(
    message_id=1, filename="fixture.pdf", mime_type="application/pdf", size=SIZE,
    version="a" * 64, attachment_ref="initial",
)


class Stream(httpx.AsyncByteStream):
    async def __aiter__(self):
        for _ in range(SIZE // len(BLOCK)):
            yield BLOCK


async def sample(client: httpx.AsyncClient, transfer=download_attachment):
    with tempfile.TemporaryDirectory() as root:
        dest = Path(root) / "fixture.part"
        tracemalloc.start()
        started = time.perf_counter()
        try:
            async with asyncio.timeout(30):
                await transfer(client, "fixture", MEDIA, dest)
            elapsed = time.perf_counter() - started
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        with dest.open("rb") as source:
            result = hashlib.file_digest(source, "sha256").hexdigest()
        assert dest.stat().st_size == SIZE
        return elapsed, peak, result


async def measure(transfers):
    calls = 0
    digest = hashlib.sha256()
    for _ in range(SIZE // len(BLOCK)):
        digest.update(BLOCK)

    async def respond(request):
        nonlocal calls
        calls += 1
        assert request.method == "GET" and request.headers["Range"] == "bytes=0-"
        assert request.headers["If-Match"] == f'"{MEDIA.version}"'
        return httpx.Response(206, headers={
            "ETag": f'"{MEDIA.version}"',
            "Content-Length": str(SIZE),
            "Content-Range": f"bytes 0-{SIZE - 1}/{SIZE}",
        }, stream=Stream())

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False) as client:
        for tick in range(-4, 90):
            order = reversed(transfers) if tick % 2 else transfers
            for name in order:
                before = calls
                try:
                    elapsed, peak, value = await sample(client, transfers[name])
                except TimeoutError:
                    row = {"timeout": True}
                else:
                    assert value == digest.hexdigest() and calls == before + 1
                    row = {"ms": elapsed * 1000, "bytes_peak": peak}
                print(json.dumps({"name": name, "tick": tick, "rpc": calls - before, **row}),
                      flush=True)


if __name__ == "__main__":
    asyncio.run(measure({"current": download_attachment}))
