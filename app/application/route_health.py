"""Process-local observations, without claiming readiness to perform a send."""


from app.application.worker_health import (
    REPLY_SEQUENCE_NOTICE,
    REPLY_SEQUENCE_WORKER,
    TELEGRAM_WORKER,
    RuntimeHealthSnapshot,
    WorkerRuntimeState,
)


def summarize_routes(
    snapshot: RuntimeHealthSnapshot | None,
    database: dict[str, int | bool | None] | None,
    *,
    recovery_seconds: int,
    volume_full: bool | None = None,
) -> dict[str, str]:
    result = dict.fromkeys((TELEGRAM_WORKER, REPLY_SEQUENCE_WORKER, REPLY_SEQUENCE_NOTICE),
                           "unknown")
    if snapshot is None:
        return result
    for worker in snapshot.workers:
        if worker.name not in result:
            continue
        if not worker.enabled:
            reason = "disabled"
        elif worker.last_error_code in ("worker_heartbeat_stale", "worker_heartbeat_unknown"):
            reason = "unknown"
        elif worker.state is WorkerRuntimeState.STARTING:
            reason = "starting"
        elif worker.state is WorkerRuntimeState.DEGRADED:
            reason = "worker_failed"
        elif database is None:
            reason = "database_unknown"
        elif volume_full:
            reason = "volume_full"
        elif database["read_only"]:
            reason = "read_only"
        elif worker.name == TELEGRAM_WORKER:
            reason = _inbox(database)
        elif worker.name == REPLY_SEQUENCE_WORKER:
            if database["unknown_sends"]:
                reason = "unresolved_delivery"
            elif (database["oldest_send_seconds"] or 0) >= recovery_seconds:
                reason = "stale_reservation"
            else:
                reason = "polling"
        else:
            reason = "unresolved_notice" if database["unknown_notices"] else "polling"
        result[worker.name] = reason
    return result


def _inbox(db: dict[str, int | bool | None]) -> str:
    if not db["queue_permissions"]:
        return "missing_queue_grants"
    if db["missing_lease_time"] or db["unclassified"]:
        return "unknown"
    if db["dead_letters"]:
        return "dead_letter_present"
    if db["due_over_600s"]:
        return "due_age_critical"
    if db["due_120_to_600s"]:
        return "due_age_warning"
    if db["leases"] or db["due"]:
        return "processing"
    return "idle"
