"""Public counts only. No dependency on Watch workers or provider clients."""


def result(kind: str, **counts: int) -> dict[str, str | int | bool]:
    return {
        "schema": "watch-voice-drain.v1",
        "result": kind,
        "considered": counts.get("considered", 0),
        "published_parts": counts.get("published_parts", 0),
        "delivered": counts.get("delivered", 0),
        "reconciled": counts.get("reconciled", 0),
        "private_content_exposed": False,
    }
