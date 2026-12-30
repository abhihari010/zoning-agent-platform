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
