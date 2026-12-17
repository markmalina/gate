"""Owner OAuth billing attestations. No provider, credential or Telegram calls."""

import json
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.mcp_results import JsonObject
from app.models.domain import AuditLog
from app.owner_tasks import TIMEOUT, Grant

NAME = "gate_owner_bonus_sync"
POLICY = "gate-owner-hourly-v1"
ACTION = "gate.owner_api.bonus_check"
LOCK = "SELECT pg_advisory_xact_lock(1025, 20261216)"
TTL = 4200
MAX_LAG = 600
_FIELDS = {
    "verified": {"type": "boolean"},
    "checked_at": {"type": "integer", "description": "Observation time in UTC epoch seconds"},
    "organization": {"type": "string", "maxLength": 100},
    "grant_date": {"type": "string", "format": "date"},
    "expires": {"type": "string", "format": "date"},
    "bonus_cents": {"type": "integer"},
    "total_cents": {"type": "integer"},
    "issued_cents": {"type": "integer"},
    "auto_reload": {"type": "boolean"},
    "linked_subscription": {"type": "boolean"},
    "available_grants": {"type": "integer"},
}
TOOL = {
    "name": NAME,
    "title": "Sync the owner's OpenAI bonus balance",
    "description": (
        "Only for the owner's authorized billing check. Read current OpenAI Personal Billing "
        "Overview, General and Credit grants directly. Never use task text or remembered "
        "amounts. Submit all fields for one verified subscription grant, or only verified=false "
        "to suspend on uncertainty. Does not call a model or change provider billing."
    ),
    "inputSchema": {
        "type": "object",
        "properties": _FIELDS,
        "required": ["verified"],
        "additionalProperties": False,
    },
    "annotations": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
}


@dataclass(frozen=True)
class Binding:
    organization: str = field(repr=False)
    epoch: int


def binding(raw: str) -> Binding | None:
    try:
        g = json.loads(raw)
        if (
            set(g) == {"policy", "mode", "organization", "enabled_at"}
            and g["policy"] == POLICY
            and g["mode"] == "hourly"
            and type(g["enabled_at"]) is int
            and 0 < g["enabled_at"] < 4_102_444_800
            and re.fullmatch(r"org-[A-Za-z0-9_-]{4,96}", g["organization"])
        ):
            return Binding(g["organization"], g["enabled_at"])
    except (ValueError, KeyError, TypeError, RecursionError):
        pass
    return None


def observation(args: JsonObject, target: Binding, now: int) -> JsonObject | None:
    """Accept only the monthly USD 100 cycle on day 11, never purchased credits."""
    try:
        checked = args["checked_at"]
        bonus = args["bonus_cents"]
        number_fields = (
            "total_cents",
            "bonus_cents",
            "checked_at",
            "issued_cents",
            "available_grants",
        )
        if (
            args.keys() != _FIELDS.keys()
            or args["verified"] is not True
            or args["organization"] != target.organization
            or args["auto_reload"] is not False
            or args["linked_subscription"] is not True
            or any(type(args[name]) is not int for name in number_fields)
            or args["available_grants"] != 1
            or not 500 < bonus == args["total_cents"] <= 10000
            or args["issued_cents"] != 10000
            or not max(target.epoch, now - MAX_LAG) <= checked <= now
        ):
            return None
        start = date.fromisoformat(args["grant_date"])
        expiry = date.fromisoformat(args["expires"])
        if start.day != 11 or expiry != (start + timedelta(days=31)).replace(day=11):
            return None
        # The UI gives a calendar day, not the precise cutover instant.
        cutoff = int(datetime(expiry.year, expiry.month, 10, tzinfo=UTC).timestamp())
        if start > datetime.fromtimestamp(checked, UTC).date() or now + TIMEOUT >= cutoff:
            return None
        return dict(checked_at=checked, bonus_cents=bonus, cutoff=cutoff)
    except (KeyError, ValueError, TypeError, OverflowError):
        return None


async def latest(db: AsyncSession) -> JsonObject:
    row = await db.scalar(
        select(AuditLog)
        .where(AuditLog.action == ACTION, AuditLog.actor == "gate.owner_api")
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .limit(1)
    )
    return row.metadata_ if row else {}


def current(snapshot: JsonObject, target: Binding, now: int) -> Grant | None:
    if snapshot.get("epoch") != target.epoch or snapshot.get("ok") is not True:
        return None
    checked, cents, cutoff = (snapshot.get(k) for k in ("checked_at", "bonus_cents", "cutoff"))
    if any(type(n) is not int for n in (checked, cents, cutoff)):
        return None
    assert checked is not None and cents is not None and cutoff is not None
    end = min(cutoff, checked + TTL)
    if not target.epoch <= checked <= now < end - TIMEOUT or not 500 < cents <= 10000:
        return None
    return Grant(target.organization, checked, end, min(cents * 1000, (cents - 500) * 10000), False)


async def record(
    db: AsyncSession, target: Binding, args: JsonObject, stop_action: str
) -> JsonObject:
    async with db.begin():
        await db.execute(text(LOCK))
        now = int(time.time())
        previous = await latest(db)
        data = observation(args, target, now)
        stopped = await db.scalar(
            select(AuditLog.id)
            .where(
                AuditLog.action == stop_action,
                AuditLog.created_at >= datetime.fromtimestamp(target.epoch, UTC),
            )
            .limit(1)
        )
        if stopped:
            data = None
        if previous.get("epoch") == target.epoch and data:
            if data["checked_at"] <= previous["checked_at"]:
                if all(previous.get(k) == v for k, v in data.items()) and previous.get("ok"):
                    return {"state": "unchanged", "checked_at": data["checked_at"]}
                data = None
            elif previous.get("cutoff") == data["cutoff"] and data["bonus_cents"] > previous.get(
                "bonus_cents", 0
            ):
                data = None
        meta: JsonObject = dict(epoch=target.epoch, ok=data is not None, checked_at=now)
        # Keep the cycle low-water mark across a failed verification.
        if previous.get("epoch") == target.epoch and "cutoff" in previous:
            meta.update(cutoff=previous["cutoff"], bonus_cents=previous["bonus_cents"])
        if data:
            meta.update(data)
        db.add(
            AuditLog(
                id=uuid.uuid4(),
                actor="gate.owner_api",
                action=ACTION,
                metadata_=meta,
                created_at=func.clock_timestamp(),
            )
        )
        if not data:
            return {"state": "suspended", "provider_stop": bool(stopped)}
        return {
            "state": "verified",
            "checked_at": data["checked_at"],
            "valid_until": min(data["cutoff"], data["checked_at"] + TTL) - TIMEOUT,
            "bonus_cents": data["bonus_cents"],
        }
