"""Gate M account selection and calls to the isolated BY session."""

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
from app.personal_telegram.by_reader_contract import (
    BY_DIALOGS,
    BY_MESSAGES,
    BY_READER_INPUTS,
    BY_READER_OUTPUTS,
)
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


class ByReadFailure(RxInput):
    error: str = Field(pattern=r"^[a-z][a-z0-9_]{0,95}$")
    sent: Literal[False] = False
    retry_after: int | None = Field(default=None, ge=1, strict=True)


_BY_READ_ERRORS = frozenset({
    "by_reader_rate_limited", "by_sender_busy", "by_sender_owner_mismatch",
    "dialog_cursor_invalid_or_expired", "dialog_peer_ref_invalid_or_expired",
    "history_cursor_invalid_or_expired",
    "history_dialog_unavailable", "history_message_not_found",
    "history_message_ref_invalid_or_expired", "history_peer_mismatch", "history_reselect_dialog",
    "history_search_requires_control_dialog", "ru_session_login_required",
})


def _by_reader_tools() -> list[dict[str, Any]]:
    descriptions = {
        BY_DIALOGS: (
            "Find or list chats from the owner's actual Belarusian Telegram BY account via "
            "MTProto. Search existing chats by display name, Telegram username, kind or folder. "
            "An empty page can have a next_cursor. Pass the cursor alone to continue. "
            "If several contacts match, identify the exact chat before reading. "
            "Use the returned BY peer_ref with gate_personal_by_messages. "
            "Search returns dialog metadata and does not open or mark messages as read."
        ),
        BY_MESSAGES: (
            "For the owner's explicit read request, read history from one selected Telegram BY "
            "chat via MTProto. Pass peer_ref from the BY catalog, message_ref from BY history "
            "for one exact message, or next_cursor as cursor for more. Use count=1 for one "
            "latest message. Date filters require a UTC offset. Check both text and caption. "
            "Protected, temporary and forwarded content stays redacted. Broadcast channels "
            "return metadata only. Report incomplete coverage and distinguish redacted content "
            "from empty history. Never sends or marks messages read."
        ),
    }
    tools = []
    for name, model in BY_READER_INPUTS.items():
        output = BY_READER_OUTPUTS[name].model_json_schema()
        definitions = output.pop("$defs")
        tools.append({
            "name": name,
            "description": descriptions[name],
            "inputSchema": model.model_json_schema(),
            "outputSchema": {
                "type": "object", "$defs": definitions,
                "oneOf": [output, ByReadFailure.model_json_schema()],
            },
            "securitySchemes": [{"type": "oauth2", "scopes": [OWNER_SCOPE]}],
            "annotations": {
                "readOnlyHint": True, "destructiveHint": False,
                "idempotentHint": True, "openWorldHint": False,
            },
        })
    return tools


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
    ] + _by_reader_tools()


def _failure(request_id: Any, code: str, *, unknown: bool = False) -> dict[str, Any]:
    return tool_error_result(
        request_id=request_id, code=code, message=code,
        details={"sent": None if unknown else False},
    )


async def sender_call(
    settings: Settings, request_id: Any, name: str, arguments: Any, authorization: str | None,
) -> dict[str, Any]:
    read_output = BY_READER_OUTPUTS.get(name)
    if not sender_available(settings) or (
        name == SENDER_EXECUTE and not settings.gate_send_enabled
    ):
        code = "by_reader_disabled" if read_output is not None else "personal_sender_disabled"
        return _failure(request_id, code)
    try:
        model = BY_READER_INPUTS.get(name) or SENDER_INPUTS[name]
        query = model.model_validate(arguments)
    except ValidationError:
        return _failure(request_id, "invalid_arguments")
    if isinstance(query, (SenderPrepare, SenderExecute, SenderResult)) and query.account == "RU":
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
        code = "by_reader_scope_denied" if read_output is not None else "by_sender_scope_denied"
        return _failure(request_id, code)

    payload = query.model_dump(mode="json", by_alias=True, exclude_unset=read_output is not None)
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
            if read_output is not None and response.status_code == 403:
                return _failure(request_id, "by_reader_scope_denied")
            response.raise_for_status()
            body = response.json()
        if read_output is not None:
            if isinstance(body, dict) and "error" in body:
                failure = ByReadFailure.model_validate(body)
                code = failure.error
                if code not in _BY_READ_ERRORS:
                    code = "by_reader_unavailable"
                elif code == "ru_session_login_required":
                    code = "by_session_login_required"
                if code == "by_reader_rate_limited" and failure.retry_after is not None:
                    return tool_error_result(
                        request_id=request_id, code=code, message=code,
                        details={"sent": False, "retry_after": failure.retry_after},
                    )
                return _failure(request_id, code)
            page = read_output.model_validate(body)
            return tool_result(
                page.model_dump(mode="json"),
                f"Telegram BY (MTProto): {len(page.items)}", request_id,
            )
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
        code = "by_reader_unavailable" if read_output is not None else "by_sender_unavailable"
        return _failure(request_id, code, unknown=name == SENDER_EXECUTE)
    return tool_result(receipt.model_dump(mode="json"), f"BY: {receipt.state}", request_id)
