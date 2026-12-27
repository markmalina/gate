"""Read JSONL from benchmark_receipt_replay.py. Refuse partial or malformed runs."""

import hashlib
import json
import math
import sys
from pathlib import Path
from statistics import median


def require(condition):
    if not condition:
        raise ValueError("Incomplete or inconsistent H3 evidence")


def percentile(samples, q):
    return sorted(samples)[math.ceil(len(samples) * q) - 1]


def environment(config):
    return {k: v for k, v in config.items() if k not in ("resume_at", "load", "script")}


def load_segments(sources):
    """Allow explicit, recorded restarts at a failed pair only."""
    first = None
    joined, hashes, restarts = [], [], []
    for path in sources:
        raw = Path(path).read_bytes()
        header, *rows = map(json.loads, raw.splitlines())
        hashes.append(hashlib.sha256(raw).hexdigest())
        if first is None:
            first = header
            require(header.get("resume_at", 1) == 1)
        else:
            require(environment(header) == environment(first) and "failure" in joined[-1])
            failure = joined.pop()
            require(
                failure.get("duplicate") is True
                and failure["completed"] + failure["unfinished"] == 1000
            )
            require(0 < failure["unfinished"] <= 1000)
            start = header["resume_at"]
            block, offset = divmod(start - 1, 30)
            block += 1
            index = offset + 1
            require(1 <= start <= 90)
            names = ["before", "after"] if (block + index) % 2 == 0 else ["after", "before"]
            last = joined[-1]
            partial = None
            if last["block"] == block and last["index"] == index:
                partial = joined.pop()
                require(partial["variant"] == names[0] and partial["mode"] == "measure")
                require(partial["pairs"] == 10 and partial["duplicates"] == 1000)
            require(joined[-1]["block"] == block and joined[-1]["index"] == index - 1)
            require(len(rows) >= 8)
            replayed = []
            for j in range(-3, 1):
                order = ["before", "after"] if (block + j) % 2 == 0 else ["after", "before"]
                for variant in order:
                    r = rows.pop(0)
                    require((r["block"], r["index"], r["variant"]) == (block, j, variant))
                    require(r["mode"] == ("cold" if j == -3 else "warmup"))
                    require(
                        r["pairs"] == 10 and r["duplicates"] == 1000 and r["repeat"]["written"] == 0
                    )
                    require(
                        all(
                            r[k] == 0
                            for k in (
                                "failures",
                                "timeouts",
                                "skipped",
                                "unfinished",
                                "rpc",
                                "cost",
                            )
                        )
                    )
                    replayed.append(r["repeat"]["wall_ms"])
            restarts.append(
                dict(
                    resume_at=start,
                    script=header["script"],
                    failure=failure,
                    failed_variant=names[int(partial is not None)],
                    extra_cold_warm_ms=replayed,
                    unpaired=partial,
                )
            )
        joined.extend(rows)
    return first, joined, hashes, restarts


def analyze(*sources):
    config, records, hashes, restarts = load_segments(sources)
    require(config["seed"] == 1008 and config["pool"] == 5 and config["workers"] == 4)
    require(len(config["cpu"]) == 1 and config["postgres"].startswith("18."))
    require(config["address_limit"] == [2147483648, 2147483648])
    require(
        config["reference"] == "0f933c83a02feced459c6e4f710302e1710a1e4881a4fda3d52a2367603e6fac"
    )
    samples = {}
    iterator = iter(records)
    names = ("before", "after")
    for block in (1, 2, 3):
        for index in range(-3, 32 if block == 3 else 31):
            mode = (
                "cold"
                if index == -3
                else "warmup"
                if index <= 0
                else ("memory" if index == 31 else "measure")
            )
            for name in names if (block + index) % 2 == 0 else reversed(names):
                row = next(iterator, None)
                require(row is not None and row["variant"] == name)
                require((row["block"], row["index"], row["mode"]) == (block, index, mode))
                require(row["pairs"] == 10 and row["duplicates"] == 1000)
                for key in ("failures", "timeouts", "skipped", "unfinished", "rpc", "cost"):
                    require(row[key] == 0)
                for part, volume, writes in (("initial", 10, 20), ("repeat", 1000, 0)):
                    metrics = row[part]
                    require(metrics["completed"] == volume and metrics["written"] == writes)
                    require(metrics["wall_ms"] > 0 and metrics["sql_calls"] > 0)
                    for key in ("call_ms", "sql_ms", "pool_ms", "queue_ms"):
                        stats = metrics[key]
                        require(0 <= stats["p50"] <= stats["p95"] <= stats["p99"] <= stats["max"])
                require((row["python_peak"] is not None) == (mode == "memory"))
                samples[name, block, index] = row
        require(next(iterator, None) == {"block_verified": block})
    require(next(iterator, None) is None)
    data = dict(sha256=hashes, config=config, restarts=restarts)
    for name in names:
        rows = [r for (n, _, _), r in samples.items() if n == name and r["mode"] == "measure"]
        summary = {
            "measured": len(rows),
            "rss_kib_process_max": max(row["rss_kib"] for row in rows),
            "python_peak": samples[name, 3, 31]["python_peak"],
            "load_range": [min(r["load"] for r in rows), max(r["load"] for r in rows)],
        }
        for part in ("initial", "repeat"):
            measured = [r[part] for r in rows]
            wall = [r["wall_ms"] for r in measured]
            block95 = [
                percentile([samples[name, b, i][part]["wall_ms"] for i in range(1, 31)], 0.95)
                for b in (1, 2, 3)
            ]
            summary[part] = {
                "cold_ms": [samples[name, b, -3][part]["wall_ms"] for b in (1, 2, 3)],
                "block_p95_ms": block95,
                "median_block_p95_ms": median(block95),
                "all_p50_p95_p99_max_ms": [percentile(wall, q) for q in (0.50, 0.95, 0.99, 1)],
                "median_within_burst_p95_ms": {
                    k: median(r[k]["p95"] for r in measured)
                    for k in ("queue_ms", "call_ms", "sql_ms", "pool_ms")
                },
                "median_sum_ms": {
                    k: median(r[k] for r in measured) for k in ("sql_total_ms", "pool_total_ms")
                },
                "counts_per_burst": {
                    k: sorted({r[k] for r in measured})
                    for k in ("completed", "sql_calls", "read", "written")
                },
            }
        data[name] = summary
    for part in ("initial", "repeat"):
        old, new = (data[name][part]["median_block_p95_ms"] for name in names)
        data[part] = dict(
            delta_ms=round(new - old, 4),
            percent=round(100 * (new / old - 1), 4),
            investigate=new > old * 1.1 and new - old > 20,
        )
    return data


if __name__ == "__main__":
    print(json.dumps(analyze(*sys.argv[1:]), indent=2))
