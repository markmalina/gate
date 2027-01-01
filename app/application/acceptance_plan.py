"""Finite, exact owner test plans. This module cannot authorize a dispatch."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, replace
from uuid import NAMESPACE_URL, UUID, uuid5

from app.core.mcp_security import AccessScope, Principal
from app.models.domain import (
    DEFAULT_PROJECT_ID,
    TELEGRAM_MARK_BY_ACCOUNT_ID,
    TELEGRAM_MARK_RU_ACCOUNT_ID,
)

TASK = uuid5(NAMESPACE_URL, "https://github.com/markmalina/gate/issues/1008/owner-test/v1")
FOLLOWUP = uuid5(TASK, "1012/2026-12-31/d2-new")
D2_PAIR = uuid5(TASK, "1012/2027-01-01/isolated-pair")
PAIR = frozenset((TELEGRAM_MARK_RU_ACCOUNT_ID, TELEGRAM_MARK_BY_ACCOUNT_ID))
MAX_ACTIONS = 8
MAX_SECONDS = 1800
REVIEW_SECONDS = 12 * 60 * 60
NOTICE = "Gate #1008 · Тестовая серия завершена"


class AdmissionDenied(Exception):
    """Only stable codes are safe outside the private gate."""


def require(ok: bool, code: str = "test_scope_denied") -> None:
    if not ok:
        raise AdmissionDenied(code)


def digest(value: object) -> str:
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def exact_trial_scope(scope: AccessScope) -> bool:
    """Only the fixed pair and the single Gate project can enter this trial."""
    return (
        scope.workspace_id == "mark-personal"
        and scope.account_ids_restricted
        and scope.project_ids_restricted
        and scope.account_ids == PAIR
        and scope.project_ids == frozenset({DEFAULT_PROJECT_ID})
    )


def executor(principal: Principal, key: bytes) -> str:
    """Bind the owner-approved, per-execution proof to verified OAuth claims."""
    access = principal.access_scope
    require(
        principal.auth_method == "oauth2"
        and bool(principal.subject.strip())
        and isinstance(principal.oauth_client_id, str)
        and 0 < len(principal.oauth_client_id) <= 256
        and principal.oauth_client_id == principal.oauth_client_id.strip()
        and isinstance(principal.oauth_issuer, str)
        and 0 < len(principal.oauth_issuer) <= 2048
        and principal.oauth_issuer == principal.oauth_issuer.strip()
        and {"gate:messages:send", "gate:inbox:read"}.issubset(principal.scopes)
        and exact_trial_scope(access)
        and type(key) is bytes
        and len(key) == 32
    )
    return digest(
        [
            "gate.acceptance/v1",
            principal.subject,
            principal.oauth_issuer,
            principal.oauth_client_id,
            access.workspace_id,
            key.hex(),
        ]
    )


@dataclass(frozen=True, repr=False)
class TestAction:
    draft: UUID
    sender: UUID
    project: UUID
    recipient: int
    connection: str
    context: str
    payload_sha256: str
    operation: str = "business_text"
    cost_micros: int = 0

    def fingerprint(self) -> str:
        require(
            self.sender in PAIR
            and type(self.recipient) is int
            and 0 < self.recipient < 2**52
            and self.operation == "business_text"
            and type(self.cost_micros) is int
            and self.cost_micros == 0
            and bool(self.context and self.connection)
            and bool(re.fullmatch("[0-9a-f]{64}", self.payload_sha256))
            and all(isinstance(item, UUID) for item in (self.draft, self.sender, self.project))
        )
        return digest({k: str(v) if isinstance(v, UUID) else v for k, v in asdict(self).items()})


@dataclass(frozen=True, repr=False)
class AcceptancePlan:
    installation: UUID
    task: UUID
    worker: str
    actions: tuple[TestAction, ...]
    expires: int
    notice_owner_sha256: str = ""
    # Zero preserves v1 commitments byte for byte. A v2 review cannot be spent.
    review_until: int = 0

    def bind(self, sent: int) -> AcceptancePlan:
        """Derive the only spendable plan from the trusted owner message time."""
        require(type(sent) is int and sent > 0)
        if self.review_until:
            require(sent < self.review_until, "review_expired")
            return replace(self, review_until=0, expires=min(self.expires, sent + MAX_SECONDS))
        require(self.expires <= sent + MAX_SECONDS, "approval_invalid")
        return self

    def fingerprint(self) -> str:
        require(
            isinstance(self.installation, UUID)
            and isinstance(self.task, UUID)
            and bool(re.fullmatch("[0-9a-f]{64}", self.worker))
            and type(self.expires) is int
            and type(self.review_until) is int
            and 0 <= self.review_until < self.expires
            and (
                self.notice_owner_sha256 == ""
                or bool(re.fullmatch("[0-9a-f]{64}", self.notice_owner_sha256))
            )
            and type(self.actions) is tuple
            and 0 < len(self.actions) <= MAX_ACTIONS
            and len({item.draft for item in self.actions}) == len(self.actions)
        )
        return digest(
            [
                ["gate.acceptance/1008/review/v2", self.review_until, MAX_SECONDS]
                if self.review_until else "gate.acceptance/1008/v1",
                str(self.installation),
                str(self.task),
                self.worker,
                self.expires,
                [item.fingerprint() for item in self.actions],
                [self.notice_owner_sha256, NOTICE] if self.notice_owner_sha256 else None,
            ]
        )
