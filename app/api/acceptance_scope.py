"""Private status hint for #1008. Never a dispatch or authorization decision."""

from dataclasses import dataclass
from hmac import compare_digest

from app.application.acceptance_plan import PAIR
from app.core.config import Settings
from app.core.mcp_security import Principal
from app.models.domain import DEFAULT_PROJECT_ID, TELEGRAM_MARK_RU_ACCOUNT_ID
from app.personal_telegram.product_contract import PRODUCT_OWNER_SCOPE


@dataclass(slots=True)
class TrialScopeCheck:
    """Short-lived per status request. Retain neither credentials nor identifiers."""

    reason: str | None = None

    def observe(self, settings: Settings, signed: Principal, effective: Principal) -> None:
        self.reason = None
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
        elif not grant.account_ids_restricted or not grant.project_ids_restricted:
            self.reason = "explicit_grants_missing"
        elif not PAIR <= grant.account_ids:
            self.reason = "signed_pair_missing"
        elif DEFAULT_PROJECT_ID not in grant.project_ids:
            # A restricted grant cannot resolve to a project it did not include.
            return
        elif not PAIR <= live.account_ids:
            self.reason = "effective_pair_missing"
        else:
            self.reason = "scope_matches"
