"""Private Business administration. Telegram alone supplies connection rights."""


def private_business_command(update: object) -> bool:
    """Do not use the legacy sender fallback or an indirect delivery context."""
    if not isinstance(update, dict):
        return False
    message = update.get("message")
    if not isinstance(message, dict) or any(
        field in message for field in ("business_connection_id", "sender_chat", "via_bot")
    ):
        return False
    sender, chat = message.get("from"), message.get("chat")
    return (
        isinstance(sender, dict)
        and isinstance(chat, dict)
        and chat.get("type") == "private"
        and sender.get("is_bot", False) is False
        and type(sender.get("id")) is int
        and type(chat.get("id")) is int
        and sender["id"] == chat["id"]
        and sender["id"] > 0
    )
