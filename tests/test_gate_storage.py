import math
from dataclasses import replace

import pytest
from scripts.gate_storage import MB, Monitor, Point, Snapshot, observe, report


def payload(values, times=(1, 2), *, volume="volume"):
    return {
        "series": {
            "kind": "Gauge",
            "unit": "By",
            "timestamps": times,
            "series": [
                {
                    "labels": {"service": "service", "volume_instance": volume},
                    "values": values,
                }
            ],
        }
    }


def test_storage_not_reclaimed_bytes():
    point = observe(payload([5004 * MB, 7], (2, 1)), payload([1, 4849 * MB]), 3, 60)
    assert point.free == 155 * MB
    before = Snapshot("run", point, relation_bytes=500, database_bytes=600, wal_bytes=2)
    after = Snapshot(
        "run",
        replace(point, at=3, free=130 * MB),
        relation_bytes=500,
        database_bytes=720,
        wal_bytes=25 * MB,
    )
    delta = report(before, after, removed=20 * MB)
    assert delta["free_delta"]["MB"] == -25
    assert delta["free_delta"]["MiB"] != -25
    assert delta["confirmed_payload_removed"]["MB"] == 20
    assert delta["reusable_estimate"]["bytes"] is None
    assert delta["after"]["wal_bytes"] == 25 * MB
    assert "instance" not in str(delta)
    with pytest.raises(ValueError):
        report(before, after, reusable=10)
    with pytest.raises(ValueError):
        report(before, replace(after, run="other"))
    assert not report(after, before)["comparable"]
    assert not report(before, replace(after, volume=replace(point, at=3, instance="b")))[
        "comparable"
    ]


@pytest.mark.parametrize("bad", [None, math.nan, math.inf, -1, True, 101, "0"])
def test_no_fallback_to_previous_healthy_point(bad):
    point = observe(payload([100, 100]), payload([1, bad]), 65, 75)
    assert point.free is None and point.age == 63


def test_clock_volume_and_missing_pair():
    data = payload([100, 100])
    for usage, now, reason in [
        (payload([1], (1,)), 2, "invalid_or_missing_pair"),
        (payload([1, 2], volume="b"), 2, "identity_changed"),
        (payload([1, 2]), 1, "future"),
        (payload([1, 2]), 63, "stale"),
    ]:
        observation = observe(data, usage, now, 60)
        assert observation.reason == reason and observation.free is None
    assert observe(data, payload([1, 2]), 62, 60).free == 98
    for invalid in [payload([1, 2], (2, 2)), payload([1]), {**data, "warnings": ["partial"]}]:
        with pytest.raises(ValueError):
            observe(invalid, data, 2, 60)


def test_one_event_per_crossing_and_independent_error():
    state = Monitor()
    for i, (value, failed, expected) in enumerate(
        [
            (100 * MB, False, ()),
            (99_999_000, False, ("low",)),
            (50 * MB, False, ()),
            (49_999_000, False, ("critical",)),
            (45 * MB, True, ("write_error",)),
            (None, True, ()),
            (45 * MB, False, ()),
            (105 * MB, False, ()),
            (45 * MB, True, ("critical", "write_error")),
            (45 * MB, True, ()),
            (200 * MB, False, ()),
            (200 * MB, True, ("write_error",)),
        ]
    ):
        point = Point("service", "volume", i, 0, value, None if value else "missing")
        state, events = state.step(point, failed)
        assert events == expected
        assert state.step(point, failed)[1] == ()
    assert state.step(replace(point, instance="other"), False)[0].source == state.source


def test_railql_gauge_minus_usage_updowncounter():
    size = payload([5003804672, 5003804672])
    usage = payload([3589103616, 3589144576])
    usage["series"]["kind"] = "UpDownCounter"
    assert observe(size, usage, 2, 60).free == 1414660096
    with pytest.raises(ValueError):
        observe(usage, size, 2, 60)


def test_unknown_does_not_consume_measurement_or_suppress_errors():
    bad = Point("service", "volume", 10, 0, None, "missing")
    state, events = Monitor().step(bad, False)
    assert not events and state == Monitor()
    state, events = state.step(replace(bad, free=7, reason=None), False)
    assert events == ("critical",)
    state, events = state.step(replace(bad, at=1000, reason="future"), True)
    assert events == ("write_error",) and state.last_at == 10
    state, events = state.step(replace(bad, at=11, free=200 * MB, reason=None), False)
    assert not events and state.severity == 0
    assert state.step(bad, True)[1] == ("write_error",)


def test_private_evidence_and_age():
    from scripts.gate_storage import confirmed_bytes

    point = Point("service", "volume", 10, 10, 10, None)
    with pytest.raises(ValueError):
        Snapshot({"bad": "private"}, point)
    a = Snapshot("run", point)
    b = Snapshot("run", replace(point, at=11, age=0))
    assert not report(a, b)["comparable"]
    with pytest.raises(ValueError):
        report(a, b, reusable=1, method="unverified")
    row = {"id": "private", "size": 5, "confirmed": True}
    assert confirmed_bytes([row, row]) == 5
    for bad in ({"size": 4}, {"confirmed": 1}, {"id": ""}):
        with pytest.raises(ValueError):
            confirmed_bytes([row, {**row, **bad}])
