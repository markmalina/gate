"""Gate M account selector for the existing RU path and the isolated BY sender."""

import re
from typing import Any, Literal

import httpx
from pydantic import AwareDatetime, Field, ValidationError, model_validator

from app.api.mcp_results import tool_error_result, tool_result
from app.api.personal_command_mcp import personal_oauth_error
from app.api.personal_product_mcp import dialog_product_call, product_available, valid_bridge_token
from app.core.config import Settings
from app.core.mcp_oauth import McpOAuthError, authenticate_mcp_oauth
from app.models.domain import TELEGRAM_MARK_BY_ACCOUNT_ID, TELEGRAM_MARK_RU_ACCOUNT_ID
from app.personal_telegram.ru_text_contract import TEXT_EXECUTE, TEXT_PREPARE, TEXT_RESULT
from app.personal_telegram.rx_contract import RxInput
from app.personal_telegram.sender_contract import (
    BY_RECIPIENT_PATTERN,
    BY_SENDER_HEADER,
    BY_SENDER_ORIGIN,
    BY_SENDER_PATH,
    BY_USERNAME_PATTERN,
    OWNER_MAIN_RU,
    OWNER_SCOPE,
    SENDER_EXECUTE,
    SENDER_INPUTS,
    SENDER_PREPARE,
    SENDER_RESULT,
    SenderExecute,
    SenderPrepare,
    SenderResult,
)


class ByPreview(RxInput):
    account: Literal["BY"]
    recipient: str = Field(pattern=BY_RECIPIENT_PATTERN)
    text: str = Field(min_length=1, max_length=4096, repr=False)
    recipient_username: str | None = Field(default=None, pattern=rf"^{BY_USERNAME_PATTERN}$")
    account_label: str | None = Field(default=None, max_length=100)
    recipient_label: str | None = Field(default=None, max_length=100)


class ByReceipt(RxInput):
    account: Literal["BY"]
    operation_id: str = Field(pattern=r"^by_text_[0-9a-f]{32}$")
    state: Literal["prepared", "expired", "unknown", "accepted", "verified"]
    sent: bool | None
    telegram_message_id: int | None = Field(gt=0, strict=True)
    telegram_sent_at: AwareDatetime | None
    readback_verified: bool
    preview: ByPreview | None = None
    approval: str | None = Field(default=None, pattern=r"^by_text_[0-9a-f]{32}\.[0-9a-f]{64}$")

    @model_validator(mode="after")
    def evidence_matches_state(self) -> "ByReceipt":
        acknowledged = self.state in {"accepted", "verified"}
        verified = self.state == "verified"
        if (
            self.sent is not (None if self.state == "unknown" else acknowledged)
            or acknowledged != (self.telegram_message_id is not None)
            or verified != (self.telegram_sent_at is not None)
            or self.readback_verified != verified
            or (self.preview is None) != (self.approval is None)
            or (self.approval is not None and (
                self.state != "prepared"
                or not self.approval.startswith(self.operation_id + ".")
            ))
        ):
            raise ValueError("Inconsistent BY receipt")
        return self


def sender_available(settings: Settings) -> bool:
    return product_available(settings) and valid_bridge_token(
        settings.gate_personal_by_sender_bridge_token.get_secret_value()
    )


def sender_tools(settings: Settings) -> list[dict[str, Any]]:
    if not sender_available(settings):
        return []
    descriptions = {
        SENDER_PREPARE: (
            "Prepare personal Telegram text with the explicit sender account RU or BY. "
            "For RU use the exact RU dialog peer_ref. From BY to the owner's main RU account, "
            "use recipient=owner_ru. For BY Saved Messages use saved_messages. For another "
            "BY destination use its exact @username. Display the exact sender, recipient and "
            "text and obtain owner approval."
        ),
        SENDER_EXECUTE: (
            "Send the unchanged owner-approved text from the chosen RU or BY account. "
            "Use the approval token for that account. On an uncertain result, check the "
            "existing receipt rather than preparing a new send."
        ),
        SENDER_RESULT: (
            "Check an existing text receipt for the chosen RU or BY account. "
            "May verify the exact acknowledged Telegram message. Never sends a message."
        ),
    }
    return [
        {
            "name": name, "description": descriptions[name],
            "inputSchema": model.model_json_schema(),
            "securitySchemes": [{"type": "oauth2", "scopes": [OWNER_SCOPE]}],
            "annotations": {
                "readOnlyHint": name != SENDER_EXECUTE, "destructiveHint": False,
                "idempotentHint": True, "openWorldHint": name == SENDER_EXECUTE,
            },
        }
        for name, model in SENDER_INPUTS.items()
    ]


def _failure(request_id: Any, code: str, *, unknown: bool = False) -> dict[str, Any]:
    return tool_error_result(
        request_id=request_id, code=code, message=code,
        details={"sent": None if unknown else False},
    )


async def sender_call(
    settings: Settings, request_id: Any, name: str, arguments: Any, authorization: str | None,
) -> dict[str, Any]:
    if not sender_available(settings) or (
        name == SENDER_EXECUTE and not settings.gate_send_enabled
    ):
        return _failure(request_id, "personal_sender_disabled")
    try:
        query = SENDER_INPUTS[name].model_validate(arguments)
    except ValidationError:
        return _failure(request_id, "invalid_arguments")
    assert isinstance(query, (SenderPrepare, SenderExecute, SenderResult))
    if query.account == "RU":
        args: dict[str, Any]
        if isinstance(query, SenderPrepare):
            route, args = TEXT_PREPARE, {
                "request_key": query.request_key, "peer_ref": query.peer_ref, "text": query.text,
            }
        elif isinstance(query, SenderExecute):
            route, args = TEXT_EXECUTE, {"approval": query.approval.get_secret_value()}
        else:
            route, args = TEXT_RESULT, {"operation_id": query.operation_id, "reconcile": True}
        return await dialog_product_call(settings, request_id, route, args, authorization)

    try:
        principal = await authenticate_mcp_oauth(
            authorization=authorization, settings=settings, required_scope=OWNER_SCOPE,
        )
    except McpOAuthError as exc:
        return personal_oauth_error(request_id, exc.error, OWNER_SCOPE, settings)
    if (
        not authorization or principal.access_scope.workspace_id != "mark-personal"
        or not {TELEGRAM_MARK_RU_ACCOUNT_ID, TELEGRAM_MARK_BY_ACCOUNT_ID}.intersection(
            principal.access_scope.account_ids
        )
    ):
        return _failure(request_id, "by_sender_scope_denied")

    payload = query.model_dump(mode="json")
    expected_operation = None
    if isinstance(query, SenderExecute):
        approval = query.approval.get_secret_value()
        if re.fullmatch(r"by_text_[0-9a-f]{32}\.[0-9a-f]{64}", approval) is None:
            return _failure(request_id, "by_sender_approval_invalid")
        payload["approval"] = approval
        expected_operation = approval.split(".", 1)[0]
    elif isinstance(query, SenderResult):
        expected_operation = query.operation_id
    bridge_token = settings.gate_personal_by_sender_bridge_token.get_secret_value()
    try:
        async with httpx.AsyncClient(timeout=28, follow_redirects=False, trust_env=False) as http:
            response = await http.post(
                BY_SENDER_ORIGIN + BY_SENDER_PATH,
                headers={
                    "Authorization": authorization,
                    BY_SENDER_HEADER: bridge_token,
                },
                json={"tool": name, "arguments": payload},
            )
            response.raise_for_status()
            body = response.json()
        if isinstance(body, dict) and isinstance(body.get("error"), str):
            code = body["error"]
            if code in {
                "by_sender_scope_denied", "by_sender_approval_invalid",
                "by_sender_operation_not_found", "by_sender_recipient_changed",
                "by_sender_owner_mismatch", "by_sender_busy",
                "by_sender_request_key_conflict", "by_sender_recipient_not_available",
                "by_sender_recipient_excluded", "by_sender_main_ru_not_configured",
            }:
                return _failure(request_id, code)
            return _failure(request_id, "by_sender_unavailable", unknown=name == SENDER_EXECUTE)
        receipt = ByReceipt.model_validate(body)
        if expected_operation is not None and receipt.operation_id != expected_operation:
            return _failure(request_id, "by_sender_receipt_invalid", unknown=name == SENDER_EXECUTE)
        if receipt.preview is not None and (
            not isinstance(query, SenderPrepare)
            or query.recipient is None or receipt.preview.recipient != query.recipient.casefold()
            or receipt.preview.text != query.text
            or (query.recipient == OWNER_MAIN_RU and receipt.preview.recipient_username is None)
        ):
            return _failure(request_id, "by_sender_receipt_invalid", unknown=name == SENDER_EXECUTE)
    except (httpx.HTTPError, ValidationError, ValueError):
        return _failure(request_id, "by_sender_unavailable", unknown=name == SENDER_EXECUTE)
    return tool_result(receipt.model_dump(mode="json"), f"BY: {receipt.state}", request_id)
