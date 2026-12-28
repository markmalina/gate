"""Public compatibility after breaking the three remaining import cycles."""

from app.api import (
    alpha_telegram_ingress,
    become_telegram_ingress,
    beta_telegram_ingress,
    telegram_ingress,
    telegram_receipts,
)
from app.application import telegram_format_contract, telegram_formatting, telegram_rich
from app.infrastructure import watch_voice_actions, watch_voice_early_cards, watch_voice_result


def test_all_ingress_routers_share_the_same_fastapi_override() -> None:
    factory = telegram_ingress.get_telegram_receipt_store
    assert factory is telegram_receipts.get_telegram_receipt_store
    for router in (
        telegram_ingress,
        alpha_telegram_ingress,
        beta_telegram_ingress,
        become_telegram_ingress,
    ):
        assert router.receipt_store_dependency.dependency is factory


def test_compilers_share_errors_and_detach_the_snapshot() -> None:
    assert telegram_rich.FormattingError is telegram_formatting.FormattingError
    assert telegram_formatting.FormattingError is telegram_format_contract.FormattingError
    assert telegram_rich.FormattingPreview is telegram_formatting.FormattingPreview
    preview = telegram_formatting.compile_text("**x**", "markdown")
    exported = preview.to_dict()
    entities = exported["entities"]
    assert isinstance(entities, list)
    entities[0]["length"] = 0
    assert preview.entities == ({"type": "bold", "offset": 0, "length": 1},)


def test_watch_workers_share_the_same_redacted_result() -> None:
    assert watch_voice_actions.result is watch_voice_result.result
    assert watch_voice_early_cards.result is watch_voice_result.result
    assert watch_voice_actions.result("done", delivered=1, ignored=3) == {
        "schema": "watch-voice-drain.v1",
        "result": "done",
        "considered": 0,
        "published_parts": 0,
        "delivered": 1,
        "reconciled": 0,
        "private_content_exposed": False,
    }
