"""The prod reindex only re-upserts source-pack entries that changed (#264)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

from app.ingestion import build_source_chunks, import_source_packs
from app.storage import SQLiteStore

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "reindex_prod.py"
_spec = importlib.util.spec_from_file_location("reindex_prod", _SCRIPT)
reindex_prod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(reindex_prod)


def test_only_new_or_changed_sources_are_upserted(tmp_path: Path) -> None:
    # Real pack entries, so the DB round trip is exercised on the real field shapes.
    entries = import_source_packs()[:50]
    store = SQLiteStore(tmp_path / "sources.sqlite3")
    for entry in entries[:40]:
        store.upsert_source(entry)
    stored = {s.source_id: s.model_dump(mode="json") for s in store.list_sources()}

    retitled = entries[0].model_copy(update={"title": entries[0].title + " (amended)"})
    retagged = entries[1].model_copy(update={"uses": [*entries[1].uses, "principal_uses"]})
    # Same source checked out somewhere else: only the absolute manifest path moves.
    moved = entries[2].model_copy(
        update={"metadata": {**entries[2].metadata, "source_pack_manifest": "/elsewhere/manifest.json"}}
    )
    changed = reindex_prod.changed_sources([retitled, retagged, moved, *entries[3:]], stored)

    # A stored source must read back equal, or every run re-imports everything again.
    assert [e.source_id for e in changed] == [e.source_id for e in [retitled, retagged, *entries[40:]]]


def test_a_source_dropped_from_its_pack_is_no_longer_retrievable(tmp_path: Path) -> None:
    entries = import_source_packs()[:3]
    store = SQLiteStore(tmp_path / "sources.sqlite3")
    own = entries[0].model_copy(update={"source_id": "added-by-hand", "metadata": {}})
    gone_pack = entries[0].model_copy(
        update={"source_id": "other-place", "metadata": {**entries[0].metadata, "source_pack": "no-such-pack"}}
    )
    everything = [*entries, own, gone_pack]
    for entry in everything:
        store.upsert_source(entry)
    store.replace_source_chunks(build_source_chunks(everything))
    stored = {s.source_id: s.model_dump(mode="json") for s in store.list_sources()}

    removed = reindex_prod.removed_source_ids(entries[1:], stored)
    assert removed == [entries[0].source_id]
    store.delete_sources(removed)

    left = {entry.source_id for entry in everything[1:]}
    assert {s.source_id for s in store.list_sources()} == left
    assert {c.source_id for c in store.list_source_chunks()} == left


def test_new_vectors_are_stored_before_the_text_that_needs_them(monkeypatch) -> None:
    from types import SimpleNamespace

    calls: list[str] = []
    stored: list = []
    vectors = SimpleNamespace(
        existing_chunk_ids=set,
        upsert_chunks=lambda *_: calls.append("vectors"),
        delete_missing_chunk_ids=lambda _ids: calls.append("prune") or 0,
        count=lambda: 10_000,
    )
    source = import_source_packs()[0]
    db = SimpleNamespace(
        upsert_jurisdiction=lambda _record: calls.append("public"),
        list_sources=lambda: [source],
        list_source_chunks=lambda: stored,
        replace_source_chunks=lambda _chunks: calls.append("text"),
    )
    embedder = SimpleNamespace(embed=lambda request: SimpleNamespace(embeddings=[[0.1]] * len(request.texts)))
    monkeypatch.setattr(reindex_prod, "store", db)
    monkeypatch.setattr(reindex_prod, "ensure_seed_sources", lambda: None)
    monkeypatch.setattr(reindex_prod, "QdrantVectorStore", lambda **_: vectors)
    monkeypatch.setattr(reindex_prod, "get_embedding_provider", lambda _settings: embedder)
    monkeypatch.setattr(
        reindex_prod,
        "get_settings",
        lambda: SimpleNamespace(
            embedding_provider="gemini", vector_provider="qdrant", rag_provider="hybrid_local", gemini_embedding_model="m"
        ),
    )
    monkeypatch.setattr("sys.argv", ["reindex_prod", "--skip-import"])

    assert reindex_prod.main() == 0
    assert list(dict.fromkeys(calls)) == ["vectors", "text", "prune", "public"]

    # Every id is in the index already: only a chunk whose text moved is embedded again.
    chunks = build_source_chunks([source])
    stored[:] = [chunks[0].model_copy(update={"chunk_text": "cut elsewhere"}), *chunks[1:]]
    vectors.existing_chunk_ids = lambda: {chunk.chunk_id for chunk in chunks}
    embedded: list[str] = []
    vectors.upsert_chunks = lambda batch, _vectors: embedded.extend(chunk.chunk_id for chunk in batch)
    assert reindex_prod.main() == 0
    assert embedded == [chunks[0].chunk_id]

    embedder.embed = lambda request: SimpleNamespace(embeddings=[])
    calls.clear()
    assert reindex_prod.main() == 1
    assert calls == []

    # Batch mode: one failed row must not throw away the vectors that were paid for.
    from app.ai import gemini_batch_embedding

    monkeypatch.setattr(
        reindex_prod,
        "get_settings",
        lambda: SimpleNamespace(
            embedding_provider="gemini",
            vector_provider="qdrant",
            rag_provider="hybrid_local",
            gemini_embedding_model="m",
            gemini_api_key="k",
            gemini_embedding_dimensions=None,
        ),
    )
    monkeypatch.setattr("sys.argv", ["reindex_prod", "--skip-import", "--batch"])
    vectors.existing_chunk_ids = set
    embedded.clear()
    batch_source = import_source_packs()[1]
    db.list_sources = lambda: [source, batch_source]
    wanted = [chunk.chunk_id for chunk in build_source_chunks([source, batch_source])]
    assert len(wanted) > 1
    monkeypatch.setattr(
        gemini_batch_embedding, "run_batch_embedding", lambda rows, **_: {row.chunk_id: [0.1] for row in rows[1:]}
    )
    assert reindex_prod.main() == 1
    assert embedded == wanted[1:]
    assert calls == []
