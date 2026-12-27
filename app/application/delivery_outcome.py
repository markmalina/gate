"""Read-only delivery classification after route-specific identity and evidence checks.

Inputs refer to one exact intent or one position of it. A provider ID alone
is never evidence. No result grants permission to issue another RPC.
"""

from dataclasses import dataclass
from enum import StrEnum


class Receipt(StrEnum):
    NONE = "none"
    PARTIAL = "partial"
    ACCEPTED = "accepted"
    VERIFIED = "verified"


class Dispatch(StrEnum):
    NOT_STARTED = "not_started"
    RESERVED = "reserved"
    POSSIBLE = "possible"
    REFUSED = "refused"  # positive evidence of rejection without an effect


class Projection(StrEnum):
    UNOBSERVED = "unobserved"
    PENDING = "pending"
    FAILED = "failed"
    COMPLETE = "complete"


class Effect(StrEnum):
    NOT_STARTED = "not_started"
    PREPARED = "prepared"
    UNKNOWN = "unknown"
    REJECTED = "rejected"
    PARTIAL = "partial"
    CONFIRMED = "confirmed"
    VERIFIED = "verified"


@dataclass(frozen=True, slots=True)
class Delivery:
    effect: Effect
    projection: Projection

    @property
    def accepted(self) -> bool:
        """All positions accepted. Partial receipts are kept by the owning journal."""
        return self.effect in (Effect.CONFIRMED, Effect.VERIFIED)


def classify_delivery(
    receipt: Receipt, dispatch_evidence: Dispatch, projection_state: Projection
) -> Delivery:
    """A durable matched receipt survives stale flags and projection failures."""
    if not (
        isinstance(receipt, Receipt)
        and isinstance(dispatch_evidence, Dispatch)
        and isinstance(projection_state, Projection)
    ):
        raise ValueError("invalid_delivery_evidence")
    if receipt is Receipt.VERIFIED:
        effect = Effect.VERIFIED
    elif receipt is Receipt.ACCEPTED:
        effect = Effect.CONFIRMED
    elif receipt is Receipt.PARTIAL:
        effect = Effect.PARTIAL
    elif dispatch_evidence is Dispatch.REFUSED:
        effect = Effect.REJECTED
    elif dispatch_evidence is Dispatch.NOT_STARTED:
        effect = Effect.NOT_STARTED
    elif dispatch_evidence is Dispatch.RESERVED:
        effect = Effect.PREPARED
    else:
        effect = Effect.UNKNOWN
    return Delivery(effect, projection_state)
