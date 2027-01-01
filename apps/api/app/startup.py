from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone

from app.ai.registry import get_embedding_provider
from app.ai.source_registry_retriever import ensure_source_index_ready
from app.rag.vector_store import get_vector_index_status, sync_vector_index
from app.settings import get_settings
from app.storage import store

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class StartupReadiness:
    status: str
    source_count: int
    chunk_count: int
    source_index_ready: bool
    vector_provider: str
    vector_index_ready: bool
    vector_count: int
    warnings: list[str] = field(default_factory=list)


_LAST_STARTUP_READINESS: StartupReadiness | None = None


def prepare_source_index_for_startup() -> StartupReadiness:
    global _LAST_STARTUP_READINESS
    settings = get_settings()
    if not settings.startup_reindex_enabled:
        source_count, chunk_count = _safe_source_counts()
        vector_status = get_vector_index_status(settings, expected_chunk_count=chunk_count)
        _LAST_STARTUP_READINESS = StartupReadiness(
            status="skipped",
            source_count=source_count,
            chunk_count=chunk_count,
            source_index_ready=chunk_count > 0,
            vector_provider=vector_status.provider,
            vector_index_ready=vector_status.ready,
            vector_count=vector_status.count,
            warnings=["Startup reindex is disabled with STARTUP_REINDEX_ENABLED=false."],
        )
        return _LAST_STARTUP_READINESS

    try:
        readiness = ensure_source_index_ready()
        chunks = store.list_source_chunks()
        # Never prune here: a small local database pointed at the shared index would empty it.
        vector_result = sync_vector_index(chunks, get_embedding_provider(settings), settings, prune=False)
        warnings = [*readiness.warnings, *vector_result.warnings]
        status = "ready" if readiness.index_ready else "warning"
        _safe_audit(
            "source.startup_reindex.completed",
            "source-registry",
            {
                "source_count": readiness.source_count,
                "chunk_count": readiness.chunk_count,
                "source_index_ready": readiness.index_ready,
                "vector_provider": vector_result.provider,
                "vector_count": vector_result.count,
                "vector_index_ready": vector_result.ready,
                "warnings": warnings,
            },
        )
        _LAST_STARTUP_READINESS = StartupReadiness(
            status=status,
            source_count=readiness.source_count,
            chunk_count=readiness.chunk_count,
            source_index_ready=readiness.index_ready,
            vector_provider=vector_result.provider,
            vector_index_ready=vector_result.ready,
            vector_count=vector_result.count,
            warnings=warnings,
        )
        return _LAST_STARTUP_READINESS
    except Exception as exc:
        logger.exception("Startup source readiness failed")
        _safe_audit("source.startup_reindex.failed", "source-registry", {"error": str(exc)})
        source_count, chunk_count = _safe_source_counts()
        vector_status = get_vector_index_status(settings, expected_chunk_count=chunk_count)
        _LAST_STARTUP_READINESS = StartupReadiness(
            status="warning",
            source_count=source_count,
            chunk_count=chunk_count,
            source_index_ready=False,
            vector_provider=vector_status.provider,
            vector_index_ready=vector_status.ready,
            vector_count=vector_status.count,
            warnings=[f"Startup source readiness failed ({type(exc).__name__})."],
        )
        return _LAST_STARTUP_READINESS


def liveness_health() -> dict[str, object]:
    readiness = _LAST_STARTUP_READINESS
    source_count, chunk_count = _safe_source_counts()
    live_vector = get_vector_index_status(expected_chunk_count=chunk_count)
    if readiness:
        return {
            "status": "ok" if readiness.source_index_ready else readiness.status,
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "source_index_ready": readiness.source_index_ready,
            "source_count": source_count or readiness.source_count,
            "chunk_count": chunk_count or readiness.chunk_count,
            "vector_provider": live_vector.provider,
            # Recomputed, not served from the boot snapshot: the index can be
            # gutted long after startup and a cached "ready" would never notice.
            "vector_index_ready": live_vector.ready,
            "vector_count": live_vector.count,
            "warnings": [*readiness.warnings, *live_vector.warnings],
        }
    vector_status = get_vector_index_status(expected_chunk_count=chunk_count)
    return {
        "status": "ok" if chunk_count > 0 else "warning",
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "source_index_ready": chunk_count > 0,
        "source_count": source_count,
        "chunk_count": chunk_count,
        "vector_provider": vector_status.provider,
        "vector_index_ready": vector_status.ready,
        "vector_count": vector_status.count,
        "warnings": vector_status.warnings,
    }


def readiness_health() -> dict[str, object]:
    try:
        readiness = ensure_source_index_ready()
        vector_status = get_vector_index_status(expected_chunk_count=readiness.chunk_count)
        warnings = [*readiness.warnings, *vector_status.warnings]
        return {
            "status": "ok" if readiness.index_ready else "warning",
            "source_index_ready": readiness.index_ready,
            "source_count": readiness.source_count,
            "chunk_count": readiness.chunk_count,
            "vector_provider": vector_status.provider,
            "vector_index_ready": vector_status.ready,
            "vector_count": vector_status.count,
            "warnings": warnings,
        }
    except Exception as exc:
        logger.exception("Source readiness check failed")
        source_count, chunk_count = _safe_source_counts()
        vector_status = get_vector_index_status(expected_chunk_count=chunk_count)
        return {
            "status": "warning",
            "source_index_ready": False,
            "source_count": source_count,
            "chunk_count": chunk_count,
            "vector_provider": vector_status.provider,
            "vector_index_ready": vector_status.ready,
            "vector_count": vector_status.count,
            "warnings": [f"Source readiness check failed ({type(exc).__name__})."],
        }


def _safe_audit(stage: str, project_id: str, details: dict) -> None:
    try:
        store.audit(stage, project_id, details)
    except Exception:
        return


def _safe_source_counts() -> tuple[int, int]:
    try:
        return store.get_source_count(), store.get_source_chunk_count()
    except Exception:
        return 0, 0
