"""One CLI publication, protected ASGI, a complete snapshot or no changes."""

import asyncio
import json
from uuid import uuid4

import httpx
import pytest
from app.api import contact_snapshot_routes as api
from app.application.contact_batch import MAX_BYTES
from app.contact_sync.gate_client import GatePublishError, GateSnapshotPublisher
from app.contact_sync.models import ContactReadResult, ContactSnapshotItem
from app.contact_sync.service import ContactSyncError, ContactSyncService
from app.core.config import Settings, get_settings
from app.models.domain import Account, AuditLog, Base, Person, PersonIdentity
from fastapi import FastAPI
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from test_contact_account_boundary import anyio_backend as anyio_backend
from test_contact_account_boundary import contacts as contacts
from test_contact_sync import FakeReader

pytestmark = pytest.mark.anyio
ENDPOINT = "/admin/contact-snapshots"
BATCH = ENDPOINT + "/batch"
AUTH = {"Authorization": "Bearer synthetic", "Content-Type": "application/json"}


def _app():
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[get_settings] = lambda: Settings(
        _env_file=None, ADMIN_BEARER_TOKEN="synthetic"
    )
    return app


async def _sync(
    transport,
    size=1001,
    *,
    owner="101",
    name="private",
    alias="ru-fixture",
    source_type="telegram_desktop_export",
):
    source = ContactReadResult(
        (),
        (),
        tuple(ContactSnapshotItem(str(i + 1), name) for i in range(size)),
        source=source_type,
        source_account_telegram_user_id=owner,
    )
    client = GateSnapshotPublisher(
        base_url="http://test", bearer_token="synthetic", transport=transport
    )
    return await ContactSyncService(FakeReader(source), client).execute(account_alias=alias)


async def _payload(size=1001):
    requests = []

    async def older(request):
        requests.append(request)
        return httpx.Response(404)

    with pytest.raises(GatePublishError, match="404"):
        await _sync(httpx.MockTransport(older), size)
    assert len(requests) == 1
    assert requests[0].url.path == BATCH
    return json.loads(requests[0].content)


async def test_whole_request_only_and_hard_limits():
    for size in (1001, 2000):
        batch = await _payload(size)
        assert [len(block) for block in batch["parts"]] == [1000, size - 1000]
        assert batch["count"] == size
    transport = httpx.MockTransport(lambda req: pytest.fail("No publication is allowed"))
    with pytest.raises(ContactSyncError, match="2000"):
        await _sync(transport, 2001)
    with pytest.raises(ContactSyncError, match="identity"):
        await _sync(transport, 1001, owner=None)


async def test_oversized_snapshot_is_never_transmitted():
    data = ContactReadResult(
        (),
        (),
        tuple(ContactSnapshotItem(str(i + 1), "🟦" * 255, "🟩" * 255) for i in range(2000)),
        source_account_telegram_user_id="101",
    )
    transport = httpx.MockTransport(lambda req: pytest.fail("Oversize must be local"))
    publisher = GateSnapshotPublisher(
        base_url="http://test", bearer_token="synthetic", transport=transport
    )
    with pytest.raises(GatePublishError, match="byte limit"):
        await ContactSyncService(FakeReader(data), publisher).execute(account_alias="ru-fixture")


async def test_denial_before_write_and_no_contact_echo(contacts):
    session, service = contacts
    app = _app()
    app.dependency_overrides[api.get_contact_snapshot_service] = lambda: service
    batch = await _payload()
    first, last = batch["parts"]
    schema = app.openapi()
    assert "ContactSnapshotItemRequest" in schema["components"]["schemas"]
    assert "#/$defs" not in repr(schema["paths"][BATCH])

    async def overflow():
        yield b" " * MAX_BYTES
        yield b"x"
        pytest.fail("The server should reject while streaming")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        assert (await c.post(BATCH, content=overflow())).status_code == 403
        assert (await c.post(BATCH, content=overflow(), headers=AUTH)).status_code == 413
        raw = json.dumps(batch).encode()
        for malformed in (raw[:-1], b'{"count":1001,' + raw[1:]):
            response = await c.post(BATCH, content=malformed, headers=AUTH)
            assert response.status_code == 422 and "private" not in response.text
        for changes in (
            {"count": 1002},
            {"parts": [first]},
            {"parts": [first, []]},
            {"parts": [last, first]},
            {"parts": [first, last, last]},
            {"parts": [first, [first[0]]]},
            {"parts": [first, [{**last[0], "display_name": "changed"}]]},
            {"source": "telegram_user_session"},
            {"source_account_telegram_user_id": "102"},
            {"account_alias": "by-fixture"},
            {"revision": "other"},
            {"extra": "private"},
        ):
            response = await c.post(BATCH, json={**batch, **changes}, headers=AUTH)
            assert response.status_code == 422 and "private" not in response.text
        for index, chunk in enumerate((first, last), start=1):
            legacy = {
                "account_alias": "ru-fixture",
                "source": "telegram_desktop_export",
                "source_account_telegram_user_id": "101",
                "revision": f"telegram-desktop-v1-{'a' * 32}-{index:04}-0002",
                "contacts": chunk,
            }
            response = await c.post(ENDPOINT, json=legacy, headers=AUTH)
            assert response.status_code == 422 and "private" not in response.text
    assert await session.scalar(select(func.count()).select_from(AuditLog)) == 0
    assert await session.scalar(select(func.count()).select_from(PersonIdentity)) == 0


@pytest.mark.parametrize("size", [1000, 1001])
async def test_original_client_to_real_asgi_is_atomic_and_idempotent(contacts, size):
    session, service = contacts
    app = _app()
    app.dependency_overrides[api.get_contact_snapshot_service] = lambda: service
    transport = httpx.ASGITransport(app=app)
    calls = []

    async def lose_ack(request):
        calls.append(request.url.path)
        response = await transport.handle_async_request(request)
        assert response.status_code == 200 and b"private" not in await response.aread()
        raise httpx.ReadTimeout("Lost receipt")

    with pytest.raises(GatePublishError):
        await _sync(httpx.MockTransport(lose_ack), size)
    assert calls == [ENDPOINT if size == 1000 else BATCH]
    again = await _sync(transport, size)
    assert again.import_counts.unchanged == size
    assert again.chunks == (1 if size == 1000 else 2)
    assert await session.scalar(select(func.count()).select_from(PersonIdentity)) == size
    records = (await session.scalars(select(AuditLog))).all()
    assert len(records) == 1 and records[0].metadata_["created"] == size
    assert "private" not in repr(records[0].metadata_)


async def test_postgres_whole_snapshot_race_revoke_and_rollback():
    url = get_settings().database_url
    if not url:
        pytest.skip("Disposable DATABASE_URL required")
    schema = f"contact_batch_{uuid4().hex}"
    admin = create_async_engine(url)
    async with admin.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions.begin() as db:
            db.add(
                Account(
                    alias="ru-fixture",
                    owner="fixture",
                    country_code="RU",
                    telegram_user_id=101,
                    account_type="telegram",
                )
            )

        async def state():
            async with sessions() as reader:
                return (
                    await reader.scalar(select(func.count()).select_from(PersonIdentity)),
                    await reader.scalar(select(func.count()).select_from(Person)),
                    await reader.scalar(select(func.count()).select_from(AuditLog)),
                    await reader.scalar(select(Person.display_name).limit(1)),
                )

        failure = None

        async def db_session():
            async with sessions() as session:
                if failure is not None:

                    async def interrupt():
                        await session.flush()
                        assert await state() == (1, 1, 1, "old")
                        raise failure

                    session.commit = interrupt
                yield session

        app = _app()
        app.dependency_overrides[api.get_db_session] = db_session
        transport = httpx.ASGITransport(app=app)
        await _sync(transport, 1, name="old")
        for failure in (RuntimeError("fixture"), asyncio.CancelledError()):
            with pytest.raises(type(failure)):
                await _sync(transport)
            assert await state() == (1, 1, 1, "old")
        failure = None

        async def revoke_stream():
            data = json.dumps(await _payload()).encode()
            yield data[: len(data) // 2]
            async with sessions.begin() as session:
                await session.execute(update(Account).values(is_active=False))
            yield data[len(data) // 2 :]

        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            response = await c.post(BATCH, headers=AUTH, content=revoke_stream())
            assert response.status_code == 404
        assert await state() == (1, 1, 1, "old")
        async with sessions.begin() as session:
            await session.execute(update(Account).values(is_active=True))
        with pytest.raises(GatePublishError, match="409"):
            await _sync(transport, owner="102")
        results = await asyncio.gather(_sync(transport), _sync(transport))
        assert sorted(r.import_counts.created for r in results) == [0, 1000]
        assert sorted(r.import_counts.updated for r in results) == [0, 1]
        assert sorted(r.import_counts.unchanged for r in results) == [0, 1001]
        assert await state() == (1001, 1001, 2, "private")
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await admin.dispose()


async def test_exact_v1_revision_from_previous_client_and_tamper(contacts):
    session, service = contacts
    app = _app()
    app.dependency_overrides[api.get_contact_snapshot_service] = lambda: service
    transport = httpx.ASGITransport(app=app)
    old = {
        "account_alias": "ru-fixture",
        "source": "telegram_desktop_export",
        "source_account_telegram_user_id": "101",
        "revision": "telegram-desktop-v1-09a3d51ca5673383ae12d0e2e7cde2a2-0001-0001",
        "contacts": [{"telegram_user_id": "1", "display_name": "private", "username": None}],
    }
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        wrong = {**old, "contacts": [{"telegram_user_id": "2", "display_name": "private"}]}
        assert (await client.post(ENDPOINT, json=wrong, headers=AUTH)).status_code == 422
        assert (await client.post(ENDPOINT, json=old, headers=AUTH)).status_code == 200
    assert (await _sync(transport, 1)).import_counts.unchanged == 1
    assert await session.scalar(select(func.count()).select_from(AuditLog)) == 1


async def test_exact_limit_user_session_and_strict_response_receipt():
    from app.application.contact_snapshots import ContactSnapshotCounts, ContactSnapshotResult

    accepted = []

    class WrongReceipt:
        async def write(self, command):
            accepted.append(command)
            count = len(command.contacts)
            return ContactSnapshotResult(
                command.account_alias, "a" * 64, ContactSnapshotCounts(count, count, 0, 0)
            )

    app = _app()
    app.dependency_overrides[api.get_contact_snapshot_service] = lambda: (
        api.ImportContactSnapshotService(WrongReceipt())
    )
    with pytest.raises(GatePublishError, match="invalid aggregate"):
        await _sync(httpx.ASGITransport(app=app), 2000, source_type="telegram_user_session")
    assert len(accepted) == 1
    assert len(accepted[0].contacts) == 2000
    assert accepted[0].source_account_telegram_user_id == "101"
