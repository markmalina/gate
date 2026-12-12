"""Prices in hundredths of one micro-USD per token. See the project policy."""

from typing import Any

from app.application.telegram_voice_transcription import TranscriptionProviderError

# Audio input, text input and text output are separate Costs line items.
TOKEN_RATES = {
    "gpt-4o-mini-transcribe": (300, 125, 500),
    "gpt-4o-transcribe": (600, 250, 1000),
}


def token_cost_microusd(model: str, *, input_tokens: int, output_tokens: int, details: Any) -> int:
    audio_rate, text_rate, output_rate = TOKEN_RATES[model]
    audio: Any
    text: Any
    if details is None:
        # Legacy responses omit the optional split. Never discount unclassified audio.
        audio, text = input_tokens, 0
    else:
        if not isinstance(details, dict):
            raise TranscriptionProviderError(
                "openai_transcription_usage_unknown", outcome_unknown=True
            )
        audio, text = details.get("audio_tokens"), details.get("text_tokens")
        if (
            type(audio) is not int
            or type(text) is not int
            or min(audio, text) < 0
            or audio + text != input_tokens
        ):
            raise TranscriptionProviderError(
                "openai_transcription_usage_unknown", outcome_unknown=True
            )
    cost = audio * audio_rate + text * text_rate + output_tokens * output_rate
    return int((cost + 99) // 100)
