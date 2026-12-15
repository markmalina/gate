"""OpenAI transcription HTTP adapter remains explicit and dormant by default."""

import logging
import ssl
from unittest.mock import AsyncMock

import httpx
import pytest
from app.application.billing import UsageUnit
from app.application.telegram_voice_transcription import (
    NormalizedVoice,
    TranscriptionProviderError,
)
from app.infrastructure.openai_transcription import (
    WATCH_BENCHMARK_MAX_SECONDS,
    WATCH_CANARY_MAX_SECONDS,
    WATCH_CANARY_RESPONSE_MAX_BYTES,
    OpenAITranscriptionClient,
    OpenAITranscriptionConfig,
)
from app.infrastructure.openai_transcription_wif import (
    MTLS_TRANSCRIPTIONS,
    TranscriptionWorkloadIdentity,
)


@pytest.mark.anyio
async def test_watch_canary_with_missing_certificate_never_uses_api_key(monkeypatch) -> None:
    request = AsyncMock(side_effect=AssertionError("Unexpected provider request"))
    monkeypatch.setattr(
        "app.infrastructure.openai_transcription.transcription_workload_identity",
        lambda _: None,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(request)) as http:
        client = OpenAITranscriptionClient(
            config=OpenAITranscriptionConfig(
                api_key="synthetic", enabled=True, model="gpt-transcribe", watch_canary=True,
            ),
            http=http,
        )
        voice = NormalizedVoice(b"audio", "test.m4a", "audio/mp4")
        with pytest.raises(
            TranscriptionProviderError, match="workload_identity_unavailable",
        ) as err:
            await client.transcribe(voice, language="ru")
    assert not err.value.outcome_unknown
    request.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("usage", [
    {"type": "duration", "seconds": 2.43},
    {"type": "duration", "seconds": 159.48},
    {"type": "duration", "seconds": True},
    {"type": "duration", "seconds": 31.01},
    {"type": "tokens", "input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
    None,
])
async def test_watch_canary_settles_duration_via_certificate_only(monkeypatch, usage) -> None:
    with pytest.raises(ValueError, match="model_unsupported"):
        OpenAITranscriptionConfig(api_key="synthetic", enabled=True, model="gpt-transcribe")
    requests = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if usage is None:
            return httpx.Response(200, content=b"x" * (WATCH_CANARY_RESPONSE_MAX_BYTES + 1))
        return httpx.Response(200, json={"text": " synthetic ", "usage": usage})

    identity = TranscriptionWorkloadIdentity(ssl.create_default_context(), "test", "test")
    is_benchmark = bool(usage and usage.get("seconds") == 159.48)
    monkeypatch.setattr(identity, "_authorization", AsyncMock(return_value="synthetic-wif"))
    monkeypatch.setattr(
        "app.infrastructure.openai_transcription.transcription_workload_identity",
        lambda _: identity,
    )
    async with httpx.AsyncClient() as unused_http:
        wif_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        monkeypatch.setattr(
            "app.infrastructure.openai_transcription_wif.httpx.AsyncClient", lambda **_: wif_http,
        )
        client = OpenAITranscriptionClient(
            config=OpenAITranscriptionConfig(
                api_key="should-not-be-sent", enabled=True, model="gpt-transcribe",
                watch_canary=True,
                watch_canary_max_seconds=(
                    WATCH_BENCHMARK_MAX_SECONDS if is_benchmark else WATCH_CANARY_MAX_SECONDS
                ),
            ),
            http=unused_http,
        )
        voice = NormalizedVoice(b"audio", "watch.m4a", "audio/mp4")
        if usage and usage.get("seconds") == 2.43:
            result = await client.transcribe(voice, language="ru")
            assert result.text == "synthetic"
            assert result.billed_unit is UsageUnit.SECONDS
            assert result.billed_quantity == 3
            assert result.actual_microusd == 183
        elif is_benchmark:
            result = await client.transcribe(voice, language="ru")
            assert result.billed_unit is UsageUnit.SECONDS
            assert result.billed_quantity == 160
            assert result.actual_microusd == 11_961
        else:
            with pytest.raises(TranscriptionProviderError) as failure:
                await client.transcribe(voice, language="ru")
            assert failure.value.outcome_unknown
        assert len(requests) == 1
        assert requests[0].url == MTLS_TRANSCRIPTIONS
        assert requests[0].headers["authorization"] == "Bearer synthetic-wif"
        assert b"gpt-transcribe" in requests[0].content


@pytest.mark.anyio
async def test_disabled_adapter_never_calls_openai() -> None:
    calls = 0

    async def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"text": "unexpected"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = OpenAITranscriptionClient(
            config=OpenAITranscriptionConfig(api_key="", enabled=False),
            http=http,
        )
        with pytest.raises(
            TranscriptionProviderError,
            match="openai_transcription_disabled",
        ):
            await client.transcribe(
                NormalizedVoice(b"wav", "voice.wav", "audio/wav"),
                language="ru",
            )
    assert calls == 0


@pytest.mark.anyio
async def test_adapter_posts_multipart_audio_and_returns_normalized_text() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "text": "  распознанный текст  ",
                "usage": {
                    "type": "tokens",
                    "input_tokens": 800,
                    "output_tokens": 20,
                    "total_tokens": 820,
                },
            },
            headers={"x-request-id": "provider-request-1"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = OpenAITranscriptionClient(
            config=OpenAITranscriptionConfig(api_key="secret", enabled=True),
            http=http,
        )
        result = await client.transcribe(
            NormalizedVoice(b"wav", "voice.wav", "audio/wav"),
            language="ru",
        )

    assert result.text == "распознанный текст"
    assert result.provider_operation_ref == "provider-request-1"
    assert result.billed_quantity == 820
    assert result.actual_microusd == 2_500
    assert requests[0].url.path == "/v1/audio/transcriptions"
    body = requests[0].content
    assert b'gpt-4o-mini-transcribe' in body
    assert b'name="language"' in body
    assert b"voice.wav" in body
    assert requests[0].headers["authorization"] == "Bearer secret"


@pytest.mark.anyio
async def test_transport_failure_is_unknown_and_sanitized() -> None:
    async def handler(_: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("contains-sensitive-url")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = OpenAITranscriptionClient(
            config=OpenAITranscriptionConfig(api_key="secret", enabled=True),
            http=http,
        )
        with pytest.raises(TranscriptionProviderError) as caught:
            await client.transcribe(
                NormalizedVoice(b"wav", "voice.wav", "audio/wav"),
                language=None,
            )

    assert caught.value.outcome_unknown is True
    assert str(caught.value) == "openai_transcription_transport_unknown"


@pytest.mark.anyio
async def test_success_without_billable_usage_fails_closed() -> None:
    async def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"text": "текст без usage"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = OpenAITranscriptionClient(
            config=OpenAITranscriptionConfig(api_key="secret", enabled=True),
            http=http,
        )
        with pytest.raises(
            TranscriptionProviderError,
            match="openai_transcription_usage_unknown",
        ) as caught:
            await client.transcribe(
                NormalizedVoice(b"wav", "voice.wav", "audio/wav"),
                language="ru",
            )

    assert caught.value.outcome_unknown is True


def test_diarization_model_requires_a_separate_response_contract() -> None:
    with pytest.raises(
        ValueError,
        match="openai_transcription_model_unsupported",
    ):
        OpenAITranscriptionConfig(
            api_key="secret",
            enabled=True,
            model="gpt-4o-transcribe-diarize",
        )



@pytest.mark.anyio
@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (
            "This model's maximum context length was exceeded.",
            "openai_transcription_rejected_context_limit",
        ),
        (
            "Audio duration is longer than the maximum limit.",
            "openai_transcription_rejected_duration_limit",
        ),
        (
            "Maximum file size is 25 MB.",
            "openai_transcription_rejected_file_size_limit",
        ),
        (
            "Invalid audio format.",
            "openai_transcription_rejected_unsupported_format",
        ),
        (
            "The audio file failed to decode.",
            "openai_transcription_rejected_invalid_audio",
        ),
    ],
)
async def test_provider_rejection_is_safely_classified(
    message: str,
    expected: str,
) -> None:
    async def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": {"message": message, "private": "must-not-leak"}},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = OpenAITranscriptionClient(
            config=OpenAITranscriptionConfig(api_key="secret", enabled=True),
            http=http,
        )
        with pytest.raises(TranscriptionProviderError) as caught:
            await client.transcribe(
                NormalizedVoice(b"wav", "voice.wav", "audio/wav"),
                language="ru",
            )

    assert str(caught.value) == expected
    assert "private" not in str(caught.value)


@pytest.mark.anyio
async def test_structured_provider_rejection_is_safely_classified() -> None:
    async def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": "Request rejected.",
                    "type": "invalid_request_error",
                    "code": "audio_decode_error",
                    "param": "file",
                    "private": "must-not-leak",
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = OpenAITranscriptionClient(
            config=OpenAITranscriptionConfig(api_key="secret", enabled=True),
            http=http,
        )
        with pytest.raises(TranscriptionProviderError) as caught:
            await client.transcribe(
                NormalizedVoice(b"mp3", "voice.mp3", "audio/mpeg"),
                language="ru",
            )

    assert str(caught.value) == "openai_transcription_rejected_invalid_audio"
    assert "private" not in str(caught.value)


@pytest.mark.anyio
async def test_provider_rejection_logs_only_allowlisted_diagnostics(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": "private transcript fragment must not leak",
                    "type": "invalid_request_error",
                    "code": "invalid_audio",
                    "param": "file",
                    "private": "must-not-leak",
                }
            },
            headers={"x-request-id": "req_voice_diagnostic_400"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = OpenAITranscriptionClient(
            config=OpenAITranscriptionConfig(api_key="secret", enabled=True),
            http=http,
        )
        with caplog.at_level(logging.WARNING), pytest.raises(TranscriptionProviderError):
            await client.transcribe(
                NormalizedVoice(b"mp3", "voice.mp3", "audio/mpeg"),
                language="ru",
            )

    assert "status=400" in caplog.text
    assert "model=gpt-4o-mini-transcribe" in caplog.text
    assert "request_id=req_voice_diagnostic_400" in caplog.text
    assert "type=invalid_request_error" in caplog.text
    assert "code=invalid_audio" in caplog.text
    assert "param=file" in caplog.text
    assert "private transcript fragment" not in caplog.text
    assert "must-not-leak" not in caplog.text


@pytest.mark.anyio
async def test_adapter_transcribes_ordered_parts_with_previous_context() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        index = len(requests)
        return httpx.Response(
            200,
            json={
                "text": f"часть {index}",
                "usage": {
                    "type": "tokens",
                    "input_tokens": 100,
                    "output_tokens": 10,
                    "total_tokens": 110,
                },
            },
            headers={"x-request-id": f"provider-request-{index}"},
        )

    second = NormalizedVoice(b"mp3-2", "part-002.mp3", "audio/mpeg")
    first = NormalizedVoice(
        b"mp3-1",
        "part-001.mp3",
        "audio/mpeg",
        additional_parts=(second,),
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = OpenAITranscriptionClient(
            config=OpenAITranscriptionConfig(api_key="secret", enabled=True),
            http=http,
        )
        result = await client.transcribe(first, language="ru")

    assert result.text == "часть 1\nчасть 2"
    assert result.billed_quantity == 220
    assert result.actual_microusd == 700
    assert result.provider_operation_ref == (
        "provider-request-1;provider-request-2"
    )
    assert b'name="prompt"' not in requests[0].content
    assert b'name="prompt"' in requests[1].content
    assert "часть 1".encode() in requests[1].content


@pytest.mark.anyio
@pytest.mark.parametrize("part_count", [7, 10, 13, 20])
async def test_long_call_assembles_every_part_once_in_source_order(
    part_count: int,
) -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        index = len(requests) + 1
        requests.append(request)
        assert f'filename="part-{index:03d}.mp3"'.encode() in request.content
        return httpx.Response(
            200,
            json={
                "text": f"segment-{index:03d}",
                "usage": {
                    "type": "tokens", "input_tokens": 9,
                    "output_tokens": 1, "total_tokens": 10,
                },
            },
        )

    parts = tuple(
        NormalizedVoice(f"audio-{index}".encode(), f"part-{index:03d}.mp3", "audio/mpeg")
        for index in range(1, part_count + 1)
    )
    source = NormalizedVoice(
        parts[0].data, parts[0].filename, parts[0].media_type, parts[1:],
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        result = await OpenAITranscriptionClient(
            config=OpenAITranscriptionConfig(api_key="synthetic", enabled=True),
            http=http,
        ).transcribe(source, language="ru")

    assert len(requests) == part_count
    assert result.text == "\n".join(
        f"segment-{index:03d}" for index in range(1, part_count + 1)
    )
    assert result.billed_quantity == part_count * 10
    assert result.actual_microusd == part_count * 32
    assert b'name="prompt"' not in requests[0].content
    for index, request in enumerate(requests[1:], start=1):
        assert f"segment-{index:03d}".encode() in request.content


@pytest.mark.anyio
async def test_later_part_failure_is_unknown_after_partial_provider_work() -> None:
    calls = 0

    async def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                200,
                json={
                    "text": "первая часть",
                    "usage": {
                        "type": "tokens",
                        "input_tokens": 100,
                        "output_tokens": 10,
                        "total_tokens": 110,
                    },
                },
            )
        return httpx.Response(400, json={"error": {"message": "bad request"}})

    voice = NormalizedVoice(
        b"one",
        "one.mp3",
        "audio/mpeg",
        additional_parts=(NormalizedVoice(b"two", "two.mp3", "audio/mpeg"),),
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = OpenAITranscriptionClient(
            config=OpenAITranscriptionConfig(api_key="secret", enabled=True),
            http=http,
        )
        with pytest.raises(TranscriptionProviderError) as caught:
            await client.transcribe(voice, language="ru")

    assert caught.value.outcome_unknown is True


@pytest.mark.anyio
async def test_combined_output_limit_is_unknown_and_stops_remaining_parts() -> None:
    calls = 0

    async def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={
            "text": "x" * 60_000,
            "usage": {"type": "tokens", "input_tokens": 10,
                      "output_tokens": 10, "total_tokens": 20},
        })

    part = NormalizedVoice(b"audio", "part.mp3", "audio/mpeg")
    source = NormalizedVoice(b"audio", "part.mp3", "audio/mpeg", (part, part))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = OpenAITranscriptionClient(
            config=OpenAITranscriptionConfig(api_key="synthetic-key", enabled=True), http=http,
        )
        with pytest.raises(TranscriptionProviderError) as caught:
            await client.transcribe(source, language="ru")
    assert caught.value.outcome_unknown is True
    assert calls == 2


@pytest.mark.anyio
@pytest.mark.parametrize("parts,expected,no_speech", [
    (["начало", "", "конец"], "начало\nконец", False),
    (["", " "], "", True),
])
async def test_valid_empty_parts_preserve_other_text_and_all_usage(parts, expected, no_speech):
    calls = 0

    async def handler(_request):
        nonlocal calls
        value = parts[calls]
        calls += 1
        return httpx.Response(200, json={
            "text": value,
            "usage": {"type": "tokens", "input_tokens": 10,
                      "output_tokens": 0, "total_tokens": 10},
        })

    part = NormalizedVoice(b"audio", "part.mp3", "audio/mpeg")
    voice = NormalizedVoice(b"audio", "part.mp3", "audio/mpeg", (part,) * (len(parts) - 1))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        result = await OpenAITranscriptionClient(
            config=OpenAITranscriptionConfig(api_key="synthetic", enabled=True), http=http,
        ).transcribe(voice, language="ru")
    assert result.text == expected
    assert result.no_speech is no_speech
    assert result.billed_quantity == len(parts) * 10
    assert result.actual_microusd == len(parts) * 30
    assert calls == len(parts)


@pytest.mark.anyio
@pytest.mark.parametrize("usage,valid", [
    (None, False),
    ({"type": "tokens", "input_tokens": 0, "output_tokens": 0, "total_tokens": 0}, True),
])
async def test_empty_response_requires_known_usage(usage, valid):
    async def handler(_request):
        return httpx.Response(200, json={"text": "", "usage": usage})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = OpenAITranscriptionClient(
            config=OpenAITranscriptionConfig(api_key="synthetic", enabled=True), http=http,
        )
        voice = NormalizedVoice(b"audio", "part.mp3", "audio/mpeg")
        if valid:
            result = await client.transcribe(voice, language="ru")
            assert result.no_speech and result.actual_microusd == 0
        else:
            with pytest.raises(TranscriptionProviderError) as caught:
                await client.transcribe(voice, language="ru")
            assert caught.value.code == "openai_transcription_usage_unknown"
            assert caught.value.outcome_unknown


@pytest.mark.anyio
async def test_x509_exchange_is_pinned_and_audio_uses_the_short_lived_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ssl

    from app.infrastructure import openai_transcription_wif as wif

    requests: list[httpx.Request] = []
    async_client = httpx.AsyncClient

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if str(request.url) == wif.TOKEN_EXCHANGE:
            assert "audio" not in request.content.decode()
            assert "idp_gate" in request.content.decode()
            assert "user_gate" in request.content.decode()
            return httpx.Response(200, json={
                "access_token": "temporary-gate-token",
                "expires_in": 3600,
                "token_type": "Bearer",
            })
        assert str(request.url) == wif.MTLS_TRANSCRIPTIONS
        assert request.headers["Authorization"] == "Bearer temporary-gate-token"
        return httpx.Response(200, json={
            "text": "gate test",
            "usage": {"type": "tokens", "input_tokens": 5, "output_tokens": 2, "total_tokens": 7},
        })

    context = ssl.create_default_context()

    def make_client(**kwargs: object) -> httpx.AsyncClient:
        assert kwargs == {"verify": context, "trust_env": False, "follow_redirects": False}
        return async_client(transport=httpx.MockTransport(handler), follow_redirects=False)

    identity = wif.TranscriptionWorkloadIdentity(context, "idp_gate", "user_gate")
    monkeypatch.setenv("OPENAI_TRANSCRIPTION_WIF_ENABLED", "true")
    monkeypatch.setattr(wif, "_identity", identity)
    monkeypatch.setattr(wif.httpx, "AsyncClient", make_client)

    async with async_client() as http:
        adapter = OpenAITranscriptionClient(
            config=OpenAITranscriptionConfig(api_key="legacy-key", enabled=True),
            http=http,
        )
        voice = NormalizedVoice(b"wav", "voice.wav", "audio/wav")
        for _ in range(2):
            transcript = await adapter.transcribe(voice, language="en")
            assert transcript.text == "gate test"

    assert [str(item.url) for item in requests] == [
        wif.TOKEN_EXCHANGE, wif.MTLS_TRANSCRIPTIONS, wif.MTLS_TRANSCRIPTIONS
    ]
    assert "Authorization" not in requests[0].headers


@pytest.mark.anyio
async def test_configured_x509_missing_credentials_never_uses_the_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.infrastructure import openai_transcription_wif as wif

    async def reject_fallback(_: httpx.Request) -> httpx.Response:
        pytest.fail("A request using the fallback API key was sent.")

    monkeypatch.setenv("OPENAI_TRANSCRIPTION_WIF_ENABLED", "true")
    monkeypatch.delenv("OPENAI_TRANSCRIPTION_WIF_KEY_PEM", raising=False)
    monkeypatch.setattr(wif, "_identity", None)
    async with httpx.AsyncClient(transport=httpx.MockTransport(reject_fallback)) as http:
        adapter = OpenAITranscriptionClient(
            config=OpenAITranscriptionConfig(api_key="legacy-key", enabled=True),
            http=http,
        )
        with pytest.raises(
            TranscriptionProviderError, match="openai_transcription_workload_identity_unavailable"
        ):
            await adapter.transcribe(
                NormalizedVoice(b"wav", "voice.wav", "audio/wav"), language=None
            )


@pytest.mark.parametrize("model,expected", [
    ("gpt-4o-mini-transcribe", 298), ("gpt-4o-transcribe", 595),
])
def test_modal_prices_and_rounding(model, expected):
    from app.infrastructure.transcription_pricing import token_cost_microusd

    assert token_cost_microusd(
        model, input_tokens=100, output_tokens=3,
        details={"audio_tokens": 90, "text_tokens": 10},
    ) == expected


@pytest.mark.parametrize("details", [
    {}, [], {"audio_tokens": 1, "text_tokens": 0},
    {"audio_tokens": True, "text_tokens": 9}, {"audio_tokens": -1, "text_tokens": 11},
])
def test_invalid_input_split_cannot_be_settled(details):
    from app.infrastructure.transcription_pricing import token_cost_microusd

    with pytest.raises(TranscriptionProviderError) as error:
        token_cost_microusd("gpt-4o-mini-transcribe", input_tokens=10,
                            output_tokens=2, details=details)
    assert error.value.outcome_unknown


@pytest.mark.parametrize("code", [
    "credit_balance_exhausted", "project_spend_limit_exceeded",
    "organization_spend_limit_exceeded", "api_key_spend_limit_exceeded",
])
def test_credit_error_without_type_is_quota(code):
    from app.infrastructure.openai_transcription import _provider_error_code

    response = httpx.Response(429, json={"error": {"code": code}})
    assert _provider_error_code(response) == "openai_transcription_quota_unavailable"
