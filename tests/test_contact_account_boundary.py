"""G1/T02. Run the actual snapshot writer and its account/revision filters in memory."""

import pytest
from app.application.contact_snapshots import (
    ContactSnapshotContact,
    ContactSnapshotError,
    ImportContactSnapshotCommand,
    ImportContactSnapshotService,
)
from app.infrastructure.contact_snapshots import SqlContactSnapshotWriter
from app.models.domain import Account, AuditLog, Person, PersonIdentity
from sqlalchemy import JSON, Column, MetaData, Table, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def contacts(anyio_backend):
    # This exercises the writer, not PostgreSQL locks, FKs or concurrent transactions.
    metadata = MetaData()
    for model in (Account, Person, PersonIdentity, AuditLog):
        Table(
            model.__tablename__,
            metadata,
            *(
                Column(
                    c.name,
                    JSON() if isinstance(c.type, JSONB) else c.type,
                    nullable=True,
                    server_default=c.server_default.arg if c.server_default else None,
                )
                for c in model.__table__.columns
            ),
        )
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(metadata.create_all)
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            for alias, owner_id in (("ru-fixture", 101), ("by-fixture", 102)):
                session.add(
                    Account(
                        alias=alias,
                        owner="fixture",
                        telegram_user_id=owner_id,
                        account_type="telegram",
                    )
                )
            await session.commit()
            yield session, ImportContactSnapshotService(SqlContactSnapshotWriter(session))
    finally:
        await engine.dispose()


def command(alias, owner_id, revision, labels):
    return ImportContactSnapshotCommand(
        account_alias=alias,
        revision=revision,
        source="telegram_desktop_export",
        source_account_telegram_user_id=str(owner_id),
        contacts=tuple(ContactSnapshotContact(str(i), label) for i, label in enumerate(labels, 1)),
    )


async def rows(session):
    return (
        await session.execute(
            select(Account.alias, PersonIdentity.platform_user_id, Person.display_name, Person.id)
            .select_from(PersonIdentity)
            .join(Account, Account.id == PersonIdentity.account_id)
            .join(Person, Person.id == PersonIdentity.person_id)
            .order_by(Account.alias, PersonIdentity.platform_user_id)
        )
    ).all()


@pytest.mark.anyio
async def test_same_revision_telegram_id_and_name_on_two_accounts(contacts):
    session, service = contacts
    for alias, owner_id in (("ru-fixture", 101), ("by-fixture", 102)):
        snapshot = command(alias, owner_id, "v1", ["same", "same"])
        assert (await service.execute(snapshot)).counts.created == 2
        assert (await service.execute(snapshot)).counts.unchanged == 2
    before = await rows(session)
    assert len(before) == 4 and len({row.id for row in before}) == 4
    await service.execute(command("ru-fixture", 101, "v2", ["ru-only", "same"]))
    after = await rows(session)
    assert after[:2] == before[:2]
    assert [(row.alias, row.platform_user_id, row.display_name) for row in after[2:]] == [
        ("ru-fixture", "1", "ru-only"),
        ("ru-fixture", "2", "same"),
    ]
    assert len((await session.scalars(select(AuditLog))).all()) == 3


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("owner", "revision", "labels", "code"),
    [
        (102, "v2", ["foreign"], "account_identity_mismatch"),
        (101, "v1", ["conflicting"], "revision_conflict"),
        (101, "v2", [], "invalid_contacts"),
    ],
)
async def test_rejected_snapshot_keeps_prior_rows(contacts, owner, revision, labels, code):
    session, service = contacts
    await service.execute(command("ru-fixture", 101, "v1", ["previous"]))
    before = await rows(session)
    with pytest.raises(ContactSnapshotError) as caught:
        await service.execute(command("ru-fixture", owner, revision, labels))
    assert caught.value.code == code
    assert await rows(session) == before
    assert len((await session.scalars(select(AuditLog))).all()) == 1
