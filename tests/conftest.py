"""Run the cluster-wide WAL measurement before disposable-schema churn."""

import pytest

_WAL_PROBE = "tests/test_audio_retention.py::test_metered_initial_real_pg_rollback_and_readback"


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    # The probe inspects *all* cluster writers, including catalog maintenance.
    # After hundreds of schema drops, autovacuum can start after a quiet sample.
    # Keep every selected test, its original node ID and the relative order of
    # every other item. Never add the probe to a filtered or unrelated run.
    for index, item in enumerate(items):
        if item.nodeid == _WAL_PROBE:
            if index:
                items.insert(0, items.pop(index))
            return
