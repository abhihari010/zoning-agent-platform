from __future__ import annotations

from dataclasses import dataclass

from app import startup
from app.rag.vector_store import VectorIndexStatus


@dataclass
class FailingStore:
    def audit(self, *_args, **_kwargs) -> None:
        raise RuntimeError("database unavailable")

    def get_source_count(self) -> int:
        raise RuntimeError("database unavailable")

    def get_source_chunk_count(self) -> int:
        raise RuntimeError("database unavailable")


def test_startup_readiness_fails_soft_when_database_is_unavailable(monkeypatch) -> None:
    monkeypatch.setattr(startup, "store", FailingStore())
    monkeypatch.setattr(
        startup,
        "ensure_source_index_ready",
        lambda: (_ for _ in ()).throw(RuntimeError("database unavailable")),
    )
    monkeypatch.setattr(
        startup,
        "get_vector_index_status",
        lambda _settings=None, **_kwargs: VectorIndexStatus(
            provider="none",
            collection=None,
            ready=False,
            count=0,
            warnings=["Vector index is disabled."],
        ),
    )

    readiness = startup.prepare_source_index_for_startup()

    assert readiness.status == "warning"
    assert readiness.source_index_ready is False
    assert readiness.source_count == 0
    assert readiness.chunk_count == 0
    assert "Startup source readiness failed" in readiness.warnings[0]


def test_health_readiness_fails_soft_when_database_is_unavailable(monkeypatch) -> None:
    monkeypatch.setattr(startup, "store", FailingStore())
    monkeypatch.setattr(
        startup,
        "ensure_source_index_ready",
        lambda: (_ for _ in ()).throw(RuntimeError("database unavailable")),
    )
    monkeypatch.setattr(
        startup,
        "get_vector_index_status",
        lambda _settings=None, **_kwargs: VectorIndexStatus(
            provider="none",
            collection=None,
            ready=False,
            count=0,
            warnings=[],
        ),
    )

    health = startup.readiness_health()

    assert health["status"] == "warning"
    assert health["source_index_ready"] is False
    assert health["source_count"] == 0
    assert health["chunk_count"] == 0
    assert "Source readiness check failed" in health["warnings"][0]


def test_liveness_health_uses_last_startup_snapshot(monkeypatch) -> None:
    startup._LAST_STARTUP_READINESS = startup.StartupReadiness(
        status="ready",
        source_count=3,
        chunk_count=3,
        source_index_ready=True,
        vector_provider="none",
        vector_index_ready=False,
        vector_count=0,
        warnings=[],
    )
    monkeypatch.setattr(
        startup,
        "ensure_source_index_ready",
        lambda: (_ for _ in ()).throw(RuntimeError("should not run deep readiness")),
    )
    monkeypatch.setattr(startup, "store", FailingStore())

    health = startup.liveness_health()

    assert health["status"] == "ok"
    assert health["source_index_ready"] is True
    assert health["source_count"] == 3


def test_health_answers_in_time_while_the_database_is_busy(monkeypatch) -> None:
    import threading
    import time
    from types import SimpleNamespace

    busy = threading.Event()
    busy.set()

    def count() -> int:
        busy.wait(20)
        return 7

    monkeypatch.setattr(startup, "store", SimpleNamespace(get_source_count=count, get_source_chunk_count=count))
    monkeypatch.setattr(startup, "_COUNT_WAIT_SECONDS", 0.5)
    monkeypatch.setattr(startup, "_last_counts", None)
    monkeypatch.setattr(startup, "_LAST_STARTUP_READINESS", None)
    monkeypatch.setenv("STARTUP_REINDEX_ENABLED", "false")
    busy.clear()
    try:
        started = time.monotonic()
        assert startup.prepare_source_index_for_startup().chunk_count == 0
        assert startup.liveness_health()["source_index_ready"] is False
        assert time.monotonic() - started < 5
    finally:
        busy.set()
    startup._counting.result(timeout=10)

    # The boot could not count, but the next check can.
    health = startup.liveness_health()
    assert health["source_index_ready"] is True and health["chunk_count"] == 7

    busy.clear()
    try:
        health = startup.liveness_health()
        assert health["chunk_count"] == 7 and "last known" in health["warnings"][-1]
    finally:
        busy.set()
    startup._counting.result(timeout=10)

    def stuck() -> int:
        raise RuntimeError("canceling statement due to statement timeout")

    # A failed count is not a count: judged against 0 chunks, a gutted index would look ready.
    monkeypatch.setattr(startup, "store", SimpleNamespace(get_source_count=stuck, get_source_chunk_count=stuck))
    assert startup.liveness_health()["chunk_count"] == 7
    monkeypatch.setattr(startup, "_COUNTS_KEPT_SECONDS", 0)
    assert startup.liveness_health()["vector_index_ready"] is False
