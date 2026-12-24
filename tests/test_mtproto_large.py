"""Large Work transfer boundaries. Never open external connections."""

import asyncio
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from app.personal_telegram import mtproto_large, rx_operations
from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.mtproto_contract import MediaPrepare
from app.personal_telegram.mtproto_transfer import MAX_BATCH, download_work_files

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def test_limit_counts_original_bytes_across_files(monkeypatch):
    assert MAX_BATCH == 104_857_600
    chunk = b"Z" * 65536
    extra = False

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(800):
                yield chunk
            if extra:
                yield b"!"

    async def download(request):
        return httpx.Response(200, stream=Stream())

    monkeypatch.setattr(rx_operations, "httpx", SimpleNamespace(
        AsyncClient=lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(download), **kw),
    ))
    names = ["Печать.cdr", "Макет.zip"]
    query = MediaPrepare(
        request_key="one", peer_ref="fixture",
        files=[dict(file_name=name, file_id="file_test",
                    download_url="https://files.oaiusercontent.com/fixture?key=1")
               for name in names],
        payload={"kind": "album", "items": [{"kind": "document"}] * 2},
    )
    files = await download_work_files(query, ())
    assert [f.filename for f in files] == names
    assert sum(len(f.data) for f in files) == MAX_BATCH
    assert all(f.sha256 == sha256(f.data).hexdigest() for f in files)
    del files
    extra = True
    with pytest.raises(CommandRuntimeError, match="rx_work_file_size_limit"):
        await download_work_files(query, ())


async def test_large_read_polls_share_one_check_and_do_not_reuse_proof():
    receipt = {"state": "succeeded", "files": [{"size": MAX_BATCH}]}
    key = uuid4(), "namespace", uuid4()
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def check():
        calls.append(True)
        started.set()
        await release.wait()
        return {**receipt, "reconciliation": {"status": "verified", "sha256_verified": True}}

    async def poll():
        return await mtproto_large.worker_call(
            "media_result", mtproto_large.verify(key, receipt, check),
        )

    assert (await poll())["reconciliation"]["status"] == "checking"
    await started.wait()
    assert (await poll())["reconciliation"]["status"] == "checking"
    assert len(calls) == 1
    release.set()
    await asyncio.sleep(0)
    assert (await poll())["reconciliation"]["sha256_verified"]
    assert key not in mtproto_large._checks


async def test_cancellation_before_claim_stops_worker():
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def action():
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            stopped.set()

    task = asyncio.create_task(mtproto_large.worker_call("media_execute", action()))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stopped.is_set()


async def test_mid_size_work_uses_supervised_transfer():
    def background(*sizes):
        return mtproto_large.large({"files": [{"size": size} for size in sizes]})

    assert not background(8 << 20)
    assert background(8 << 20, 1)
    assert background(25_121_836)
    assert background(25 << 20)
    assert background(32 << 20)


async def test_startup_owner_inspection_never_unlocks_or_logs_token(caplog):
    from contextlib import asynccontextmanager

    from app.personal_telegram.command_scope import utc_now
    from app.personal_telegram.product_bridge import inspect_startup_owner, lease_fingerprint

    owner = uuid4()
    binding = SimpleNamespace(
        id=uuid4(), lease_owner=owner, lease_generation=3, session_generation=1,
        lease_expires_at=utc_now(),
    )

    async def get(model, key):
        assert key == binding.id
        return binding

    @asynccontextmanager
    async def sessions():
        yield SimpleNamespace(get=get)

    journal = SimpleNamespace(
        scope=SimpleNamespace(binding_id=binding.id), store=SimpleNamespace(sessions=sessions),
    )
    await inspect_startup_owner(journal)
    assert binding.lease_owner == owner
    assert "expired=True" in caplog.text
    assert str(owner) not in caplog.text and owner.hex not in caplog.text
    assert lease_fingerprint(binding) in caplog.text
    binding.lease_generation += 1
    assert lease_fingerprint(binding) not in caplog.text
