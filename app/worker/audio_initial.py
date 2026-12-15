"""One-time owner-reviewed cleanup before #988. Not a scheduler or upload mechanism."""

import argparse
import asyncio
import json
import sys
from typing import Literal

import httpx
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.core.config import Settings, get_settings
from app.infrastructure.audio_original import Originals, UnsafeOriginal, digest
from app.infrastructure.database import database_runtime_lifespan
from app.worker.audio_inventory import candidates
from app.worker.audio_retention import Batch, Factory, Permit, apply_one, prepare, snapshot


class InitialApproval(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    approved: str = Field(pattern=r"^[a-f0-9]{64}$")
    records: int = Field(ge=1, le=5)
    total_bytes: int = Field(gt=0, le=32 * 1024 * 1024)
    measured_at: AwareDatetime
    free_bytes: int = Field(gt=0)
    lsn: str
    without_backup: Literal["989-before-988"]

    def permit(self, batch: Batch) -> Permit:
        batch.verify(self.approved, "", initial=True)
        if self.records != len(batch.items) or self.total_bytes != sum(i.size for i in batch.items):
            raise UnsafeOriginal("different_amount")
        return Permit(
            batch=batch, measured_at=self.measured_at, free_bytes=self.free_bytes, lsn=self.lsn
        )


async def initial_plan(
    factory: Factory,
    settings: Settings,
    store: Originals,
    kind: Literal["watch", "call"],
    *,
    pilot: bool,
) -> Batch:
    if kind not in ("watch", "call"):
        raise UnsafeOriginal("unsupported_initial_source")
    keys = await candidates(factory, settings, kind, pilot=pilot)
    if not keys:
        raise UnsafeOriginal("no_candidates")
    async with factory() as session:
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        await session.execute(text("SET LOCAL statement_timeout='5s'"))
        rows = [(await snapshot(session, settings, key))[1] for key in keys]
    items = [await prepare(factory, settings, store, row) for row in rows]
    return Batch(restore_comment_988=None, items=tuple(items))


def check_pilot_parent(batch: Batch, expected: str) -> None:
    if len(batch.items) != 1 or (batch.items[0].parent_digest or "private") != expected:
        raise UnsafeOriginal("independent_parent_mismatch")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("plan", "apply"))
    parser.add_argument("--source", choices=("watch", "call"), required=True)
    parser.add_argument("--pilot", action="store_true")
    parser.add_argument("--expected-parent", help="Independent parent digest or private")
    args = parser.parse_args()
    if args.pilot != (args.expected_parent is not None) or args.expected_parent == "":
        parser.error("--pilot requires --expected-parent and vice versa")
    approval = None
    if args.mode == "apply":
        approval = InitialApproval.model_validate_json(sys.stdin.readline(2048))
    settings = get_settings()
    if (
        settings.gate_audio_retention_poll
        or settings.gate_audio_retention_permit.get_secret_value()
    ):
        raise UnsafeOriginal("regular_worker_configured")
    async with database_runtime_lifespan(settings.database_url) as runtime:
        factory = runtime.session_factory
        async with asyncio.timeout(540), httpx.AsyncClient(timeout=30) as http:
            store = await Originals.connect(settings, http)
            batch = await initial_plan(factory, settings, store, args.source, pilot=args.pilot)
            if args.pilot:
                check_pilot_parent(batch, args.expected_parent)
            if approval is None:
                # Bind scope and versions without logging file names.
                print(
                    json.dumps(
                        {
                            "source": args.source,
                            "records": len(batch.items),
                            "total_bytes": sum(i.size for i in batch.items),
                            "shared_parents": sum(bool(i.parent_digest) for i in batch.items),
                            "proposal": digest(batch.model_dump_json().encode()),
                            "backup_verified": False,
                            "committed": 0,
                        }
                    )
                )
                return
            permit = approval.permit(batch)
            for _ in batch.items:
                size = await apply_one(
                    factory, settings, store, permit, approval.approved, "", initial=True
                )
                if not size:
                    break
                print(json.dumps({"committed_bytes": size}), flush=True)
                if len(batch.items) > 1:
                    await asyncio.sleep(5)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except UnsafeOriginal as exc:
        sys.exit(f"initial cleanup stopped: {exc}")
    except Exception as exc:
        sys.exit(f"initial cleanup stopped: {type(exc).__name__}")
