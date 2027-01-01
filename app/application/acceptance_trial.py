"""Finite Business-only texts for #1008. No caller-supplied content or credentials."""

import hashlib
import re
from datetime import UTC, datetime
from urllib.parse import quote
from uuid import UUID
from zoneinfo import ZoneInfo

from app.application.acceptance_plan import (
    D2_PAIR,
    FOLLOWUP,
    MAX_ACTIONS,
    NOTICE,
    TASK,
    AcceptancePlan,
    require,
)
from app.core.owner_trial_command import owner_approval
from app.models.domain import (
    DEFAULT_PROJECT_ID,
    TELEGRAM_MARK_BY_ACCOUNT_ID,
    TELEGRAM_MARK_RU_ACCOUNT_ID,
)

MAX_TEXTS = MAX_ACTIONS - 1
_LABELS = {TELEGRAM_MARK_RU_ACCOUNT_ID: "RU", TELEGRAM_MARK_BY_ACCOUNT_ID: "BY"}


def synthetic_text(task: UUID, position: int) -> str:
    """One exact UTF-8 payload per task and one-based position."""
    require(isinstance(task, UUID) and task.int != 0)
    require(type(position) is int and 1 <= position <= MAX_TEXTS)
    return f"Gate #1008 · Тест {position} · {task}"


def validate_trial(plan: AcceptancePlan) -> None:
    plan.fingerprint()
    require(len(plan.actions) <= MAX_TEXTS, "notice_slot_required")
    if plan.task == D2_PAIR:
        require(
            len(plan.actions) == 2
            and all(a.sender == TELEGRAM_MARK_RU_ACCOUNT_ID for a in plan.actions),
            "wrong_assignment",
        )
    for position, action in enumerate(plan.actions, 1):
        content = synthetic_text(plan.task, position)
        require(
            action.project == DEFAULT_PROJECT_ID
            and re.fullmatch("[0-9a-f]{64}", action.context) is not None
            and action.payload_sha256 == hashlib.sha256(content.encode("utf-8")).hexdigest(),
            "synthetic_text_required",
        )


def _timing(plan: AcceptancePlan) -> str:
    if not plan.review_until:
        deadline = datetime.fromtimestamp(plan.expires, UTC).strftime("%d.%m.%Y %H:%M:%S UTC")
        return f"До {deadline}, не более 30 минут. Расходы 0."

    def local_time(timestamp: int) -> str:
        return datetime.fromtimestamp(timestamp, ZoneInfo("Europe/Moscow")).strftime(
            "%d.%m.%Y %H:%M:%S МСК"
        )

    return (
        f"Решение до {local_time(plan.review_until)}. После отправки согласия "
        f"до 30 минут, максимум до {local_time(plan.expires)}. Расходы 0."
    )


def render_trial(plan: AcceptancePlan) -> str:
    """Private, plain text preview. Never copy this to logs or issue comments."""
    validate_trial(plan)
    lines = [
        f"Gate #1008 · Telegram Business · {plan.task}",
        f"Исполнение Work · {plan.worker}",
        f"Установка · {plan.installation}",
        _timing(plan),
        f"Текстов {len(plan.actions)} и одно уведомление. До {len(plan.actions) + 1} действий.",
    ]
    for position, action in enumerate(plan.actions, 1):
        sender = _LABELS[action.sender]
        recipient = "BY" if sender == "RU" else "RU"
        lines.append(f"{position}. {sender} → {recipient} ({action.recipient})")
        lines.append(synthetic_text(plan.task, position))
    lines.extend(
        [
            "Уведомление владельцу в личный чат бота только после успеха всех шагов",
            NOTICE,
            "При неизвестном результате серия останавливается.",
        ]
    )
    allow, stop = f"/gate_test {plan.fingerprint()}", f"/gate_test_stop {plan.task}"
    if plan.review_until:
        lines.extend(
            [
                "Между текстами не менее 60 секунд.",
                "Только в RU. Ссылка заполнит черновик. Проверьте его и нажмите «Отправить».",
                "Разрешить один раз",
                _draft_link(allow),
                "Отозвать и остановить остаток",
                _draft_link(stop),
            ]
        )
    else:
        lines.extend(["Разрешить в личном чате бота", allow, "Отозвать", stop])
    return "\n".join(lines)


def _draft_link(command: str) -> str:
    # Not a /start link. Only an independent private owner message can decide.
    return "https://t.me/gate_m_bot?text=" + quote(command, safe="")


def trial_command(payload: object) -> str | None:
    """Reserve only these exact private command shapes, never a business message."""
    if not isinstance(payload, dict) or set(payload) != {"message", "update_id"}:
        return None
    msg = payload["message"]
    if not isinstance(msg, dict) or "business_connection_id" in msg:
        return None
    chat = msg.get("chat")
    text = msg.get("text")
    if not isinstance(chat, dict) or chat.get("type") != "private" or not isinstance(text, str):
        return None
    if text == f"/gate_test_stop {TASK}":
        return "stop"
    if text == f"/gate_test_stop {FOLLOWUP}":
        return "stop_followup"
    if text == f"/gate_test_stop {D2_PAIR}":
        return "stop_pair"
    if owner_approval(text):
        return text.split()[1]
    return None
