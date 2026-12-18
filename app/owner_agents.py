"""Bounded Work-only Agents session. Output is data, never an instruction."""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Final

import httpx

from app.owner_tasks import Grant

MODEL: Final[str] = "gpt-6.2-sol"
MAX_TASK_BYTES: Final[int] = 8192
MAX_ANSWER_BYTES: Final[int] = 16_384
MAX_RESPONSE_BYTES: Final[int] = 262_144
REQUEST_TIMEOUT: Final[float] = 60.0

_SESSION_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
PREFIX = "/agent-sol "
_TARGET = {
    "RAILWAY_PROJECT_ID": "972b6ab7-988a-421c-abfa-425451ad714f",
    "RAILWAY_ENVIRONMENT_ID": "a148b138-44b3-4349-9d4b-292880503055",
    "RAILWAY_SERVICE_ID": "099cbf8c-1d94-43fe-8714-90725bf93998",
}


ENDPOINT: Final[str] = "https://us.api.openai.com/v1/agents/sessions"


class _AgentIdentity:
    def __init__(self, key: str) -> None:
        self._key = key

    @asynccontextmanager
    async def agent_session(
        self, payload: dict[str, object], timeout: float
    ) -> AsyncIterator[httpx.Response]:
        """Only for the pinned Agents API adapter. No user-controlled destinations."""
        async with httpx.AsyncClient(
            trust_env=False,
            follow_redirects=False,
            timeout=timeout,
        ) as http:
            async with http.stream(
                "POST",
                ENDPOINT,
                headers={
                    "OpenAI-Beta": "agents=v1",
                    "Accept": "text/event-stream",
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self._key}",
                    "Accept-Encoding": "identity",
                },
                json=payload,
            ) as response:
                yield response


def _identity() -> _AgentIdentity | None:
    key = os.environ.get("GATE_AGENTS_API_KEY", "")
    if not re.fullmatch(r"sk-proj-[A-Za-z0-9_-]{32,512}", key):
        return None
    return _AgentIdentity(key)


def installed() -> bool:
    return all(os.environ.get(k) == v for k, v in _TARGET.items()) and _identity() is not None


def _err(code: str) -> dict[str, str]:
    return {"error": code}


_ERROR_TAGS = frozenset({
    "invalid_request_error", "invalid_value", "unknown_parameter", "unsupported_parameter",
    "unsupported_value", "missing_required_parameter", "invalid_type", "invalid_model",
    "model_not_found", "model_not_available", "model_access_denied", "access_denied",
    "insufficient_permissions", "permission_denied", "authentication_error", "invalid_api_key",
    "unsupported_country_region_territory", "organization_not_verified", "invalid_organization",
    "invalid_project", "insufficient_quota", "credit_balance_exhausted",
    "billing_hard_limit_reached", "invalid_authentication", "invalid_token",
    "invalid_organization_id", "invalid_project_id", "ip_not_allowed", "unauthorized",
    "account_deactivated", "organization_deactivated", "invalid_api_key_scope",
    "rate_limit_exceeded", "server_error", "invalid_beta", "unsupported_model", "not_found",
})
_PARAMETERS = frozenset({
    "agent", "model", "agent.model", "agent.tools", "agent.reasoning", "agent.reasoning.effort",
    "agent.instructions", "input", "stream", "environment", "environment.type", "spend_control",
    "spend_control.limit", "expires_after", "expires_after.anchor", "expires_after.minutes",
})


async def _rejection(response: httpx.Response) -> dict[str, str]:
    """Only finite labels reach the owner and ledger, never upstream free text."""
    result = f"agent_http_{response.status_code}"
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        return _err(result + "_encoded" if response.status_code == 401 else result)
    try:
        body = bytearray()
        async for part in response.aiter_bytes():
            if len(body) + len(part) > 8192:
                return _err(result)
            body.extend(part)
        if not body and response.status_code == 401:
            return _err(result + "_empty")
        payload = json.loads(body)
        error = payload.get("error", payload) if isinstance(payload, dict) else None
        if isinstance(error, str):
            error = {"message": error}
        if isinstance(error, dict):
            for field in ("code", "type"):
                value = error.get(field)
                if isinstance(value, str) and value in _ERROR_TAGS:
                    result += "_" + value
                    break
            param = error.get("param")
            if isinstance(param, str) and param in _PARAMETERS:
                result += "_" + param.replace(".", "_")
            message = error.get("message")
            if isinstance(message, str):
                lower = message.lower()
                for phrase, label in (
                    ("openai-organization", "organization_header"),
                    ("openai-project", "project_header"),
                    ("incorrect api key", "key_rejected"),
                    ("invalid api key", "key_rejected"),
                    ("missing bearer", "bearer_missing"),
                    ("authentication token", "token_error"),
                    ("ip address", "ip_policy"),
                    ("data residency", "residency"),
                    ("mutual tls", "mtls_required"),
                    ("client certificate", "client_certificate"),
                    ("missing scopes", "missing_scope"),
                    ("must be verified", "verification_required"),
                    ("does not have access to model", "model_denied"),
                    ("not supported for this model", "model_unsupported"),
                    ("not authorized", "unauthorized"),
                    ("workload identity", "workload_identity"),
                    ("openai-beta", "beta_header"),
                    ("organization must", "organization_requirement"),
                    ("not available in your region", "region_unavailable"),
                ):
                    if phrase in lower:
                        result += "_" + label
                        break
        if response.status_code == 401 and result == "agent_http_401":
            result += "_unclassified_json"
    except (ValueError, RecursionError, httpx.HTTPError):
        if response.status_code == 401:
            return _err(result + "_unreadable")
    return _err(result)


def _safe_id(value: object) -> str | None:
    if isinstance(value, str) and _SESSION_ID_RE.fullmatch(value):
        return value
    return None


def _parse_sse_events(buffer: bytearray) -> list[tuple[str | None, dict[str, object]]]:
    events: list[tuple[str | None, dict[str, object]]] = []
    while True:
        nl = buffer.find(b"\n\n")
        crlf = buffer.find(b"\r\n\r\n")
        if nl == -1 and crlf == -1:
            break
        if crlf != -1 and (nl == -1 or crlf < nl):
            sep, cut = crlf, 4
        else:
            sep, cut = nl, 2
        raw = bytes(buffer[:sep])
        del buffer[: sep + cut]

        event_name: str | None = None
        data_lines: list[bytes] = []
        for line in raw.replace(b"\r\n", b"\n").split(b"\n"):
            if not line or line.startswith(b":"):
                continue
            if line.startswith(b"event:"):
                event_name = line[6:].lstrip().decode("utf-8", "strict")
            elif line.startswith(b"data:"):
                data_lines.append(line[5:].lstrip())

        if not data_lines:
            continue
        payload = json.loads(b"\n".join(data_lines).decode("utf-8", "strict"))
        if not isinstance(payload, dict) or not isinstance(payload.get("type"), str):
            raise ValueError
        if event_name and event_name != payload["type"]:
            raise ValueError
        events.append((event_name, payload))
    return events


async def generate(task: str, grant: Grant) -> dict[str, Any]:
    if not re.fullmatch(r"org-[A-Za-z0-9_-]{4,96}", grant.organization):
        return _err("identity_unavailable")
    if not isinstance(task, str):
        return _err("invalid_task")
    try:
        task_bytes = task.encode("utf-8")
    except UnicodeError:
        return _err("invalid_task")
    if not task.strip() or "\0" in task or len(task_bytes) > MAX_TASK_BYTES:
        return _err("invalid_task")

    try:
        identity = _identity()
    except Exception:
        return _err("identity_unavailable")
    if identity is None:
        return _err("identity_unavailable")

    payload: dict[str, object] = {
        "agent": {
            "model": MODEL,
            "instructions": "Return only concise plain text.",
            "reasoning": {"effort": "low"},
            "tools": [],
        },
        "environment": {"type": "none"},
        "input": task,
        "stream": True,
        "spend_control": {"limit": 5},
        "expires_after": {"anchor": "last_active_at", "minutes": 15},
    }

    try:
        async with asyncio.timeout(REQUEST_TIMEOUT):
            async with identity.agent_session(
                payload, REQUEST_TIMEOUT
            ) as response:
                if response.status_code // 100 != 2:
                    return await _rejection(response)
                if (
                    response.headers.get("content-type", "").split(";", 1)[0].strip()
                    != "text/event-stream"
                ):
                    return _err("invalid_response")
                encoding = response.headers.get("content-encoding")
                if encoding and encoding.lower() not in {"identity"}:
                    return _err("invalid_response")

                buf = bytearray()
                total = 0
                session_id: str | None = None
                turn_id: str | None = None
                answer_parts: list[str] = []
                parts: set[tuple[str, int]] = set()

                async for chunk in response.aiter_bytes():
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > MAX_RESPONSE_BYTES:
                        return _err("response_too_large")
                    buf.extend(chunk)
                    for _, data in _parse_sse_events(buf):
                        typ = data["type"]
                        if not isinstance(typ, str) or not typ.startswith("agent.session."):
                            return _err("request_failed")
                        if typ.endswith(
                            (
                                ".failed",
                                ".cancelled",
                                ".budget_reached",
                                ".requires_action",
                                ".error",
                                ".incomplete",
                                ".interrupted",
                            )
                        ):
                            return _err("request_failed")
                        sid = data.get("session_id")
                        if typ == "agent.session.created":
                            session = data.get("session")
                            if not isinstance(session, dict):
                                return _err("invalid_response")
                            agent = session.get("agent")
                            if isinstance(agent, dict) and agent.get("model", MODEL) != MODEL:
                                return _err("mismatched_model")
                            sid = session.get("id")
                        if sid is not None:
                            if _safe_id(sid) is None:
                                return _err("invalid_response")
                            if session_id is not None and sid != session_id:
                                return _err("mismatched_session")
                            session_id = str(sid)
                        tid = data.get("turn_id")
                        if tid is not None:
                            if _safe_id(tid) is None:
                                return _err("invalid_response")
                            if turn_id is not None and tid != turn_id:
                                return _err("mismatched_turn")
                            turn_id = str(tid)
                        if typ == "agent.session.turn.output_text.done":
                            item = _safe_id(data.get("item_id"))
                            index = data.get("content_index")
                            if not sid or not tid or not item or type(index) is not int:
                                return _err("invalid_response")
                            if index < 0 or (item, index) in parts:
                                return _err("invalid_response")
                            parts.add((item, index))
                            text = data.get("text")
                            if not isinstance(text, str) or not text:
                                return _err("missing_answer")
                            if len(("".join(answer_parts) + text).encode()) > MAX_ANSWER_BYTES:
                                return _err("answer_too_large")
                            answer_parts.append(text)
                        elif typ == "agent.session.turn.completed":
                            turn = data.get("turn")
                            if not sid or not tid or not isinstance(turn, dict):
                                return _err("invalid_response")
                            if turn.get("id") != tid or turn.get("status") != "completed":
                                return _err("invalid_response")
                            answer = "".join(answer_parts)
                            if not answer.strip() or turn.get("error"):
                                return _err("missing_answer")
                            return {"answer": answer, "model": MODEL}
                return _err("stream_truncated")
    except Exception:
        return _err("request_failed")
