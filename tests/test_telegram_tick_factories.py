"""One Telegram tick, entirely synthetic factories, no database or HTTP transport."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import app.worker.telegram_processing as worker
import pytest
from app.core.config import Settings


def configuration(**changes):
    return Settings.model_construct().model_copy(
        update={
            "gate_telegram_worker_enabled": True,
            "database_url": "unreachable",
            "gate_alpha_canary_enabled": False,
            "gate_alpha_membership_replay_limit": 0,
            "gate_beta_canary_enabled": False,
            "gate_become_connector_enabled": False,
            "gate_become_canary_enabled": False,
            "gate_universal_mayak_runtime_enabled": False,
            "gate_telegram_voice_archive_enabled": False,
            "gate_telegram_voice_transcription_enabled": False,
            **changes,
        }
    )


def test_release_owned_engine_when_session_factory_construction_fails(monkeypatch):
    engine = SimpleNamespace(dispose=AsyncMock())
    monkeypatch.setattr(worker, "create_async_engine", Mock(return_value=engine))
    monkeypatch.setattr(worker, "async_sessionmaker", Mock(side_effect=RuntimeError("factory")))
    with pytest.raises(RuntimeError, match="factory"):
        asyncio.run(worker._run_from_settings(configuration()))
    engine.dispose.assert_awaited_once_with()


def test_disabled_and_invalid_config_never_open_resources(monkeypatch):
    forbidden = Mock(side_effect=AssertionError("unexpected resource"))
    monkeypatch.setattr(worker, "create_async_engine", forbidden)
    monkeypatch.setattr(worker, "build_telegram_http_client", forbidden)
    disabled = configuration(gate_telegram_worker_enabled=False, database_url="")
    assert asyncio.run(worker._run_from_settings(disabled)).disposition == "disabled"
    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        asyncio.run(worker._run_from_settings(configuration(database_url="")))
    with pytest.raises(RuntimeError, match="Alpha membership replay"):
        asyncio.run(
            worker._run_from_settings(
                configuration(gate_alpha_membership_replay_limit=1), sessions=forbidden
            )
        )
    forbidden.assert_not_called()


def test_optional_factories_off_with_shared_transport(monkeypatch):
    forbidden = Mock(side_effect=AssertionError("unexpected optional adapter"))
    for name in (
        "SessionFactoryBecomeRegistrationReplayer",
        "SessionFactoryBecomeRelationsHandoffDeliverer",
        "TelegramClient",
        "DeployedInstructionBundleLoader",
        "build_configured_universal_mayak_model",
    ):
        monkeypatch.setattr(worker, name, forbidden)
    settings = configuration()
    args = settings, forbidden, object()
    asyncio.run(worker._prepare_telegram_tick(settings, forbidden))
    asyncio.run(worker._deliver_become_consent(*args))
    assert worker._build_alpha_canary(*args) is None
    assert worker._build_beta_canary(*args) is None
    assert asyncio.run(worker._build_become_services(*args)) == worker._BecomeServices()
    assert worker._build_universal_mayak(*args) == (None, None)
    forbidden.assert_not_called()


@pytest.mark.parametrize("fail_at", [None, "beta", "tick", "cancel", "drain"])
def test_worker_assembly_order_and_cleanup(monkeypatch, fail_at):
    events = []
    client, session, receipt = object(), object(), object()
    settings = configuration(gate_telegram_voice_archive_enabled=True)
    names = ("canary", "intake", "consent", "media", "program_review", "learner", "review")
    bindings = {name: object() for name in names}

    def mark(name):
        events.append(name)
        if name == fail_at:
            raise RuntimeError(name)

    @asynccontextmanager
    async def transport():
        mark("http")
        try:
            yield client
        finally:
            mark("close_http")

    @asynccontextmanager
    async def sessions():
        mark("session")
        try:
            yield session
        finally:
            mark("close_session")

    entered = asyncio.Event()

    async def once(**kw):
        assert kw["session"] is session
        assert kw["settings"] is settings
        assert all(kw["become_" + name] is value for name, value in bindings.items())
        assert (kw["alpha_canary"], kw["beta_canary"]) == ("A", "B")
        assert (kw["universal_mayak"], kw["mayak_delivery_recovery"]) == ("M", "D")
        assert (kw["voice_archive"], kw["voice_updates"]) == ("V", None)
        mark("tick")
        if fail_at == "cancel":
            entered.set()
            await asyncio.Event().wait()
        return receipt

    def stage(name, value):
        def factory(*args):
            assert args == (settings, sessions, client)
            mark(name)
            return value

        return factory

    engine = SimpleNamespace(dispose=AsyncMock(side_effect=lambda: mark("dispose")))
    monkeypatch.setattr(worker, "create_async_engine", Mock(return_value=engine))
    monkeypatch.setattr(worker, "async_sessionmaker", Mock(return_value=sessions))
    monkeypatch.setattr(worker, "build_telegram_http_client", transport)
    monkeypatch.setattr(
        worker, "_deliver_become_consent", AsyncMock(side_effect=stage("consent", None))
    )
    monkeypatch.setattr(worker, "_build_alpha_canary", stage("alpha", "A"))
    monkeypatch.setattr(worker, "_build_beta_canary", stage("beta", "B"))
    services = worker._BecomeServices(**bindings)
    monkeypatch.setattr(
        worker, "_build_become_services", AsyncMock(side_effect=stage("become", services))
    )
    monkeypatch.setattr(worker, "_build_universal_mayak", stage("mayak", ("M", "D")))
    voices = Mock(side_effect=lambda **kw: (mark("voice") or "V", None))
    monkeypatch.setattr(worker, "build_telegram_voice_services", voices)
    monkeypatch.setattr(worker, "run_telegram_worker_once", once)
    monkeypatch.setattr(
        worker, "_drain_beta_context", AsyncMock(side_effect=lambda s: mark("drain"))
    )

    async def run():
        if fail_at != "cancel":
            return await worker._run_from_settings(settings)
        task = asyncio.create_task(worker._run_from_settings(settings))
        await asyncio.wait_for(entered.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert task.done()

    if fail_at in {"beta", "tick", "drain"}:
        with pytest.raises(RuntimeError, match=fail_at):
            asyncio.run(run())
    elif fail_at == "cancel":
        asyncio.run(run())
    else:
        assert asyncio.run(run()) is receipt
    expected = ["http", "consent", "alpha", "beta"]
    if fail_at != "beta":
        voices.assert_called_once_with(settings=settings, sessions=sessions, http_client=client)
        expected += ["become", "mayak", "voice", "session", "tick", "close_session"]
    if fail_at in {None, "drain"}:
        expected.append("drain")
    assert events == expected + ["close_http", "dispose"]


def stub_canary_constructors(monkeypatch):
    for constructor in (
        "TelegramClient",
        "ProcessAlphaCanaryUpdateService",
        "SessionFactoryAlphaCanaryStore",
        "ProcessAlphaShadowMessageService",
        "SessionFactoryAlphaShadowTurnRepository",
        "DeployedInstructionBundleLoader",
        "ConfiguredAlphaRuntimeFactory",
        "DeliverAlphaGrantService",
        "SessionFactoryAlphaDeliveryStore",
        "TelegramClientAlphaTextAdapter",
    ):
        monkeypatch.setattr(worker, constructor, Mock())


def test_optional_routes_keep_their_own_binding_and_model_limits(monkeypatch):
    stub_canary_constructors(monkeypatch)
    for name in (
        "build_configured_universal_mayak_model",
        "TelegramBusinessUniversalMayakDelivery",
        "ProcessUniversalMayakPrivateMessageService",
        "SessionFactoryApprovedPrivateBindingResolver",
        "ProcessUniversalMayakDemoService",
        "SessionFactoryUniversalMayakDemoStore",
    ):
        monkeypatch.setattr(worker, name, Mock())
    settings = configuration(
        gate_alpha_canary_enabled=True,
        gate_beta_canary_enabled=True,
        gate_alpha_group_capacity=2,
        gate_beta_group_capacity=3,
        gate_beta_installation_key="  test-pin  ",
        gate_universal_mayak_runtime_enabled=True,
        gate_universal_mayak_model_data_gate_approved=False,
        gate_universal_mayak_delivery_enabled=False,
        gate_universal_mayak_max_output_tokens=123,
    )
    args = settings, object(), object()
    worker._build_alpha_canary(*args)
    worker._build_beta_canary(*args)
    alpha, beta = worker.SessionFactoryAlphaCanaryStore.call_args_list
    assert alpha.kwargs == {"group_capacity": 2}
    assert beta.kwargs == {"group_capacity": 3, "pinned_installation_key": "test-pin"}
    assert worker.ProcessAlphaCanaryUpdateService.call_args.kwargs["connector_key"] == (
        worker.TelegramConnectorKey.BETA_GROUP.value
    )
    mayak, delivery = worker._build_universal_mayak(*args)
    assert mayak is worker.ProcessUniversalMayakPrivateMessageService.return_value
    assert delivery is worker.TelegramBusinessUniversalMayakDelivery.return_value
    assert worker.TelegramBusinessUniversalMayakDelivery.call_args.kwargs["enabled"] is False
    model = worker.build_configured_universal_mayak_model.call_args.kwargs
    assert model["data_gate_approved"] is False
    assert model["model_profile"] == settings.gate_universal_mayak_model_profile
    assert model["max_output_tokens"] == 123


@pytest.mark.parametrize("privacy,capacity", [(False, 1), (True, 2), (True, 1)])
def test_preparation_and_consent_share_the_exact_gate(monkeypatch, privacy, capacity):
    events = []

    def record(name, result=None):
        async def run(**kwargs):
            events.append(name)
            return result

        return run

    def adapter(name, **methods):
        monkeypatch.setattr(worker, name, Mock(return_value=SimpleNamespace(**methods)))

    adapter("SessionFactoryBecomeRegistrationReplayer", requeue_latest=record("registration"))
    adapter("SessionFactoryBecomeRelationsHandoffBackfiller", ensure_one=record("project"))
    totals = SimpleNamespace(raw_purged=0, transcripts_purged=0)
    adapter("SessionFactoryBecomeMediaRetention", purge_expired=record("retention", totals))
    adapter("SessionFactoryBecomeRelationsHandoffDeliverer", deliver_one=record("consent"))
    settings = configuration(
        gate_become_connector_enabled=True,
        gate_become_canary_enabled=True,
        gate_become_privacy_mode_confirmed=privacy,
        gate_become_group_capacity=capacity,
    )
    sessions = object()
    asyncio.run(worker._prepare_telegram_tick(settings, sessions))
    asyncio.run(worker._deliver_become_consent(settings, sessions, object()))
    expected = (
        ["registration", "project", "retention", "consent"] if privacy and capacity == 1 else []
    )
    assert events == expected


def test_seven_isolated_failures_are_redacted_and_preserve_order(monkeypatch, caplog):
    # Stop at the first adapter of each stage. All constructor dependencies are stubs.
    events = []

    def fail(name):
        def injected(*args, **kwargs):
            events.append(name)
            raise RuntimeError("never-log-details")

        return injected

    stub_canary_constructors(monkeypatch)
    for constructor in (
        "TelegramBecomeOwnerPresence",
        "ProcessBecomeRegistrationService",
        "SessionFactoryBecomeControlledIntakeStore",
        "ProcessBecomeConsentService",
        "SessionFactoryBecomeControlledConsentStore",
        "SessionFactoryPilotTranscriptReviewStore",
        "ProcessPilotTranscriptReviewUpdate",
        "SessionFactoryLearnerInvitationStore",
        "ProcessBecomeMediaService",
        "SessionFactoryBecomeMediaStore",
        "TelegramBecomeMediaDownloader",
    ):
        monkeypatch.setattr(worker, constructor, Mock())

    for constructor, name in (
        ("SessionFactoryBecomeVoiceChainStore", "correlate"),
        ("SessionFactoryBecomeVoiceTranscriptionStore", "transcribe"),
        ("SessionFactoryBecomeI4Executor", "chain"),
        ("SessionFactoryBecomeI4RecoveryExecutor", "recover"),
        ("DeliverPilotTranscriptReview", "review"),
        ("SessionFactoryBecomeMediaPromptStore", "prompt"),
    ):
        monkeypatch.setattr(worker, constructor, fail(name))
    program = SimpleNamespace(purge_expired=AsyncMock(side_effect=fail("program")))
    monkeypatch.setattr(worker, "SessionFactoryProgramDraftStore", Mock(return_value=program))
    settings = configuration(
        gate_become_canary_enabled=True,
        gate_become_pilot_slice2_enabled=False,
        gate_become_pilot_slice3_enabled=False,
    )
    result = asyncio.run(worker._build_become_services(settings, object(), object()))
    assert result.program_review is result.learner is None
    assert result.review is worker.ProcessPilotTranscriptReviewUpdate.return_value
    assert events == ["correlate", "transcribe", "chain", "recover", "program", "review", "prompt"]
    assert "never-log-details" not in caplog.text
    assert caplog.text.count("error_type=RuntimeError") == 7
    worker.ConfiguredAlphaRuntimeFactory.assert_called_once()
    policy = worker.ConfiguredAlphaRuntimeFactory.call_args.kwargs
    assert policy["model_runtime_enabled"] is policy["model_data_gate_approved"] is False
    assert policy["api_key"] == ""
