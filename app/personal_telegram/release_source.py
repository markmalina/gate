"""Resolve the source of a GitHub release on the RU Railway service."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path

from app.personal_telegram.command_scope import CommandRuntimeError, utc_now
from app.personal_telegram.s2_session_vault import PROJECT_ID, SERVICE_ID

RU_RELEASE_BRANCH = "railway/gate-ru-product"
RU_ENVIRONMENT_ID = "2a0553a2-7d97-4297-a783-58e154b76730"
BUILT_SOURCE_PATH = Path("/app/.gate-ru-build-sha")


def product_release_revision(environment: Mapping[str, str]) -> str | None:
    if environment.get("RAILWAY_GIT_BRANCH") != RU_RELEASE_BRANCH:
        return None
    if (
        environment.get("RAILWAY_GIT_REPO_OWNER") != "markmalina"
        or environment.get("RAILWAY_GIT_REPO_NAME") != "gate"
        or environment.get("RAILWAY_PROJECT_ID") != PROJECT_ID
        or environment.get("RAILWAY_SERVICE_ID") != SERVICE_ID
        or environment.get("RAILWAY_ENVIRONMENT_ID") != RU_ENVIRONMENT_ID
        or environment.get("RAILWAY_ENVIRONMENT_NAME") != "staging"
        or environment.get("GATE_ENV") != "staging"
    ):
        raise CommandRuntimeError("s3_source_revision_mismatch")
    source = environment.get("RAILWAY_GIT_COMMIT_SHA", "")
    if not re.fullmatch(r"[a-f0-9]{40}", source):
        raise CommandRuntimeError("s3_source_revision_mismatch")
    try:
        built_source = BUILT_SOURCE_PATH.read_bytes()
    except OSError:
        raise CommandRuntimeError("s3_source_revision_mismatch") from None
    if built_source != source.encode("ascii"):
        raise CommandRuntimeError("s3_source_revision_mismatch")
    if environment.get("GATE_PERSONAL_PRODUCT_ENABLED") == "true":
        try:
            expires = datetime.fromisoformat(
                environment.get("GATE_PERSONAL_PRODUCT_GRANT_EXPIRES_AT", "")
            )
        except ValueError:
            raise CommandRuntimeError("s3_source_release_grant_expiry_invalid") from None
        if expires.utcoffset() is None:
            raise CommandRuntimeError("s3_source_release_grant_expiry_invalid")
        if expires > utc_now():
            # Operation permits bind the approval to a single source revision.
            raise CommandRuntimeError("s3_source_release_has_active_grant")
    return source
