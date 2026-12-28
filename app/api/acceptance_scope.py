"""Private status hint for #1008. Never a dispatch or authorization decision."""

from dataclasses import dataclass
from hmac import compare_digest
from uuid import UUID

from app.application.acceptance_plan import PAIR, exact_trial_scope
from app.core.config import Settings
from app.core.mcp_security import Principal
from app.models.domain import DEFAULT_PROJECT_ID, TELEGRAM_MARK_RU_ACCOUNT_ID
from app.personal_telegram.product_contract import MCP_RESOURCE, PRODUCT_OWNER_SCOPE

_NAMESPACE = MCP_RESOURCE.removesuffix("/mcp") + "/claims/"


def _coverage(restricted: bool, actual: frozenset[UUID], target: frozenset[UUID]) -> str:
    """Compare only the verified token with the fixed trial boundary, never the DB."""
    if not restricted:
        return "missing"
    if actual == target:
        return "exact"
    if actual < target:
        return "partial"
    return "extra" if target < actual else "different"


def _key_profile(configured: str, suffix: str) -> str:
    if configured == _NAMESPACE + suffix:
        return "runbook"
    if configured == "gate_" + suffix:
        return "default"
    return "custom"


@dataclass(slots=True)
class TrialScopeCheck:
    """Short-lived per status request. Retain neither credentials nor identifiers."""

    reason: str | None = None
    grants: str | None = None

    @property
    def status_hint(self) -> str | None:
        if self.reason is None or self.grants is None:
            return self.reason
        return f"{self.reason}\n- owner_trial_grants: {self.grants}"

    def observe(self, settings: Settings, signed: Principal, effective: Principal) -> None:
        self.reason = None
        self.grants = None
        owner = settings.gate_watch_voice_work_owner_subject.get_secret_value()
        live = effective.access_scope
        grant = signed.access_scope
        if (
            signed.auth_method != "oauth2"
            or effective.auth_method != "oauth2"
            or not owner.strip()
            or not compare_digest(owner.encode(), signed.subject.encode())
            or signed.subject != effective.subject
            or effective.scopes != signed.scopes
            or not {PRODUCT_OWNER_SCOPE, "gate:status:read"}.issubset(signed.scopes)
            or not (grant.workspace_id == live.workspace_id == settings.gate_workspace_id
                    == "mark-personal")
            or TELEGRAM_MARK_RU_ACCOUNT_ID not in live.account_ids
            or DEFAULT_PROJECT_ID not in live.project_ids
        ):
            return
        if not {"gate:inbox:read", "gate:drafts:write", "gate:messages:send"} <= signed.scopes:
            self.reason = "action_scope_missing"
            return
        if not grant.account_ids_restricted or not grant.project_ids_restricted:
            self.reason = "explicit_grants_missing"
        elif not PAIR <= grant.account_ids:
            self.reason = "signed_pair_missing"
        elif DEFAULT_PROJECT_ID not in grant.project_ids:
            # A restricted grant cannot resolve to a project it did not include.
            return
        elif not exact_trial_scope(grant):
            self.reason = "signed_scope_too_broad"
        elif not PAIR <= live.account_ids:
            self.reason = "effective_pair_missing"
        else:
            self.reason = "scope_matches"

        # Never echo claim names, values, subject, client or workspace identifiers.
        accounts = _coverage(grant.account_ids_restricted, grant.account_ids, PAIR)
        projects = _coverage(
            grant.project_ids_restricted, grant.project_ids, frozenset({DEFAULT_PROJECT_ID})
        )
        self.grants = (
            f"accounts={accounts} projects={projects} "
            f"account_key={_key_profile(settings.mcp_oauth_account_ids_claim, 'account_ids')} "
            f"project_key={_key_profile(settings.mcp_oauth_project_ids_claim, 'project_ids')}"
        )
