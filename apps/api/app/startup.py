from __future__ import annotations

import logging
import time
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone

from app.ai.registry import get_embedding_provider
from app.ai.source_registry_retriever import ensure_source_index_ready
from app.rag.vector_store import VectorIndexStatus, get_vector_index_status, sync_vector_index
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
        source_count, chunk_count, vector_status = _index_counts()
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
    source_count, chunk_count, live_vector = _index_counts()
    if readiness:
        # A start during a slow spell could not count yet, so its snapshot alone is not the answer.
        source_ready = readiness.source_index_ready or chunk_count > 0
        return {
            "status": "ok" if source_ready else readiness.status,
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "source_index_ready": source_ready,
            "source_count": source_count or readiness.source_count,
            "chunk_count": chunk_count or readiness.chunk_count,
            "vector_provider": live_vector.provider,
            # Recomputed, not served from the boot snapshot: the index can be
            # gutted long after startup and a cached "ready" would never notice.
            "vector_index_ready": live_vector.ready,
            "vector_count": live_vector.count,
            "warnings": [*readiness.warnings, *live_vector.warnings],
        }
    vector_status = live_vector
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


# Render restarts the API when /health takes over 5 seconds, and a reindex keeps the database
# busy enough for that. So the counts get a short time, then the last known ones are used.
_COUNT_WAIT_SECONDS = 2.0
_COUNTS_KEPT_SECONDS = 900.0  # then /health says not ready, and the uptime check alerts
_counter = ThreadPoolExecutor(max_workers=1, thread_name_prefix="index-counts")
_counting: Future | None = None
_last_counts: tuple[float, tuple[int, int, VectorIndexStatus]] | None = None


def _count_index() -> tuple[int, int, VectorIndexStatus] | None:
    global _last_counts
    try:
        source_count, chunk_count = store.get_source_count(), store.get_source_chunk_count()
    except Exception as exc:
        # Not kept: with nothing to compare against, a gutted index would pass as ready.
        logger.warning("Could not count the sources: %s", type(exc).__name__)
        return None
    counts = (source_count, chunk_count, get_vector_index_status(expected_chunk_count=chunk_count))
    _last_counts = (time.monotonic(), counts)
    return counts


def _index_counts() -> tuple[int, int, VectorIndexStatus]:
    global _counting
    running = _counting
    if running is None or running.done():
        running = _counting = _counter.submit(_count_index)
    try:
        counts = running.result(timeout=_COUNT_WAIT_SECONDS)
    except FutureTimeout:
        counts = None
    if counts is None:
        slow = "The index counts could not be loaded in time."
        if _last_counts and time.monotonic() - _last_counts[0] < _COUNTS_KEPT_SECONDS:
            sources, chunks, vector = _last_counts[1]
            return sources, chunks, replace(vector, warnings=[*vector.warnings, f"{slow} These are the last known ones."])
        provider = get_settings().vector_provider
        return 0, 0, VectorIndexStatus(provider=provider, collection=None, ready=False, count=0, warnings=[slow])
    return counts


def _safe_source_counts() -> tuple[int, int]:
    try:
        return store.get_source_count(), store.get_source_chunk_count()
    except Exception:
        return 0, 0
