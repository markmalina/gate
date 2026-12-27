"""Read-only E1 observation for one Railway volume and one measurement run."""

from __future__ import annotations

import json
import re
import sys
from dataclasses import asdict, dataclass
from typing import Any

MB = 1_000_000
MIB = 1_048_576


@dataclass(frozen=True)
class Point:
    service: str
    instance: str
    at: int
    age: int
    free: int | None
    reason: str | None


def number(value: object) -> bool:
    return type(value) is int and value >= 0


def series(
    payload: dict[str, Any], *, usage: bool = False
) -> tuple[str, str, dict[int, int | None]]:
    data = payload["series"]
    if (
        payload.get("warnings")
        or data["unit"] != "By"
        or data["kind"] not in ({"Gauge", "UpDownCounter"} if usage else {"Gauge"})
        or len(data["series"]) != 1
    ):
        raise ValueError("ambiguous_railway_series")
    item = data["series"][0]
    labels = item["labels"]
    service, instance = labels["service"], labels["volume_instance"]
    if not all(type(label) is str and label.strip() for label in (service, instance)):
        raise ValueError("invalid_volume_identity")
    stamps = data["timestamps"]
    if not stamps or not all(number(t) for t in stamps) or len(set(stamps)) != len(stamps):
        raise ValueError("invalid_timestamps")
    values = dict(zip(stamps, item["values"], strict=True))
    return service, instance, values


def observe(size: dict[str, Any], usage: dict[str, Any], now: int, max_age: int) -> Point:
    if not number(now) or now > 253402300799 or not number(max_age) or max_age > 86400:
        raise ValueError("invalid_clock")
    service, instance, sizes = series(size)
    peer, volume, used = series(usage, usage=True)
    # Never substitute an older complete pair for a fresh partial reading.
    at = max(max(sizes), max(used))
    age = now - at
    total, taken = sizes.get(at), used.get(at)
    reason = None
    if (service, instance) != (peer, volume):
        reason = "identity_changed"
    elif age < 0:
        reason = "future"
    elif age > max_age:
        reason = "stale"
    elif not number(total) or not number(taken) or not total or taken is None or total < taken:
        reason = "invalid_or_missing_pair"
    else:
        return Point(service, instance, at, age, total - taken, None)
    return Point(service, instance, at, age, None, reason)


@dataclass(frozen=True)
class Snapshot:
    run: str
    volume: Point
    # Totals for distinct root relations, pg_total_relation_size already includes TOAST.
    relation_bytes: int | None = None
    database_bytes: int | None = None
    wal_bytes: int | None = None
    temp_bytes: int | None = None
    df_free_bytes: int | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.run, str)
            or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,47}", self.run)
            or any(
                val is not None and not number(val)
                for key, val in asdict(self).items()
                if key.endswith("_bytes")
            )
        ):
            raise ValueError("invalid_observation")


def scale(value: int | None) -> dict[str, float | int | None]:
    return {
        "bytes": value,
        "MB": None if value is None else value / MB,
        "MiB": None if value is None else value / MIB,
    }


def report(
    before: Snapshot,
    after: Snapshot,
    *,
    removed: int | None = None,
    reusable: int | None = None,
    method: str | None = None,
) -> dict[str, Any]:
    if before.run != after.run:
        raise ValueError("different_runs")
    if any(n is not None and not number(n) for n in (removed, reusable)):
        raise ValueError("invalid_bytes")
    if method not in (None, "pg_freespacemap", "pgstattuple"):
        raise ValueError("unapproved_estimate_method")
    if (reusable is not None) != bool(method):
        raise ValueError("method_required_for_estimate")
    a, b = before.volume, after.volume
    comparable = (
        (a.service, a.instance) == (b.service, b.instance)
        and a.at < b.at
        and a.at + a.age < b.at + b.age
        and a.reason is None
        and b.reason is None
    )
    delta = b.free - a.free if comparable and a.free is not None and b.free is not None else None

    def public(sample: Snapshot) -> dict[str, Any]:
        row = asdict(sample)
        # Keep raw service, instance, region and database identifiers out of exports.
        point = row.pop("volume")
        row["physical_free"] = scale(point["free"])
        row.update({k: point[k] for k in ("at", "age", "reason")})
        return row

    return {
        "before": public(before),
        "after": public(after),
        "confirmed_payload_removed": scale(removed),
        "reusable_estimate": scale(reusable),
        "estimate_method": method,
        "comparable": delta is not None,
        "free_delta": scale(delta),
    }


@dataclass(frozen=True)
class Monitor:
    """Persist the returned state between observations. This emits no messages."""

    severity: int = 0
    write_error: bool = False
    last_at: int = -1
    source: tuple[str, str] | None = None

    def step(self, sample: Point, write_error: bool) -> tuple[Monitor, tuple[str, ...]]:
        source = (sample.service, sample.instance)
        if type(write_error) is not bool:
            raise ValueError("invalid_observation")
        severity, events = self.severity, []
        valid = (
            number(sample.free)
            and sample.reason is None
            and sample.at > self.last_at
            and self.source in (None, source)
        )
        if valid and sample.free is not None:
            severity = 2 if sample.free < 50 * MB else int(sample.free < 100 * MB)
            if severity > self.severity:
                events.append("critical" if severity == 2 else "low")
        if write_error and not self.write_error:
            events.append("write_error")
        return Monitor(
            severity,
            write_error,
            sample.at if valid else self.last_at,
            source if valid else self.source,
        ), tuple(events)


def confirmed_bytes(rows: list[dict[str, Any]]) -> int:
    """Distinct private readbacks only. Never include a key in the exported result."""
    seen: dict[str, int] = {}
    for row in rows:
        key, value = row["id"], row["size"]
        if not isinstance(key, str) or not key or not number(value) or not value:
            raise ValueError("invalid_payload_record")
        if row.get("confirmed") is not True:
            raise ValueError("unconfirmed_record")
        if seen.setdefault(key, value) != value:
            raise ValueError("conflicting_payload_record")
    return sum(seen.values())


def main() -> int:
    try:
        request = json.load(sys.stdin)
        samples = []
        for field in ("before", "after"):
            data = request[field]
            point = observe(data["size"], data["usage"], data["now"], request["max_age"])
            samples.append(Snapshot(request["run"], point, **data.get("diagnostics", {})))
        evidence = request.get("evidence", {})
        if not isinstance(evidence, dict) or set(evidence) - {"readbacks", "reusable", "method"}:
            raise ValueError("invalid_evidence")
        if "readbacks" in evidence:
            rows = evidence.pop("readbacks")
            if not isinstance(rows, list):
                raise ValueError("invalid_payload_records")
            evidence["removed"] = confirmed_bytes(rows)
        output = report(*samples, **evidence)
        print(json.dumps(output, allow_nan=False, sort_keys=True))
        return 0 if output["comparable"] else 1
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        print('{"error":"invalid_observation"}')
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
