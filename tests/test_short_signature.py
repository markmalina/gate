"""Public set lookup and UTF-16 boundaries with synthetic document IDs."""

from app.application.telegram_emoji import SET_NAME, catalog
from app.application.telegram_formatting import FORMAT_KEY, compile_text, stored_preview


def test_short_signature_preserves_fallback_and_legacy_name():
    for alt in ("✍", "✍️"):
        stickers = [
            {"emoji": alt, "custom_emoji_id": "9007199254740995"},
            {"emoji": "💌", "custom_emoji_id": "9007199254740996"},
            {"emoji": "💚", "custom_emoji_id": "9007199254740997"},
        ]
        data = {"name": SET_NAME, "sticker_type": "custom_emoji", "stickers": stickers}
        names = catalog(data)
        draft = compile_text(
            ":murmalina_heart: Test :murmalina_short_signature:", "markdown", emojis=names,
        )
        assert draft.text == "💚 Test " + alt
        assert [(e["offset"], e["length"], e["custom_emoji_id"]) for e in draft.entities] == [
            (0, 2, "9007199254740997"),
            (8, len(alt), "9007199254740995"),
        ]
        assert stored_preview(draft.text, {FORMAT_KEY: draft.to_dict()}) == draft
        assert names["murmalina_signature"] == ("💌", "9007199254740996")
        stickers.append({"emoji": "✍", "custom_emoji_id": "9007199254740998"})
        assert "murmalina_short_signature" not in catalog(data)
