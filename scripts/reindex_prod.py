r"""Bulk-load the source corpus into production Qdrant from a local machine.

It also syncs jurisdiction records from the curated data file into the DB. The
request-time ``seed_jurisdictions_if_empty`` only runs when the table is empty,
so a prod DB seeded earlier never picks up newly added/promoted jurisdictions --
their sources get indexed but address resolution still treats them as unsupported
until this runs.

The admin "Reindex sources" button embeds the whole corpus *inside one HTTP
request*. With the full breadth packs (~1,719 chunks) that exceeds the request
timeout on the rate-limited Gemini free tier, so the call hangs. This script
runs the same pipeline with no HTTP timeout, embedding in checkpointed slices
and upserting each slice to Qdrant as it goes.

It is incremental and resumable: chunks already present in Qdrant are skipped
(a chunk_id encodes its content hash), so if a run dies on a Gemini rate limit
you can simply re-run it and it picks up where it left off. Once this has loaded
the bulk, the admin button stays fast because it only embeds new/changed chunks.

Run from ``apps/api`` with the PRODUCTION provider env vars set so ``app``
imports resolve and settings point at prod Postgres + Qdrant + Gemini::

    cd apps/api
    # PowerShell:
    $env:DATABASE_URL="postgresql+psycopg://..."   # prod Postgres
    $env:QDRANT_URL="https://...";  $env:QDRANT_API_KEY="..."
    $env:GEMINI_API_KEY="..."
    $env:EMBEDDING_PROVIDER="gemini"; $env:VECTOR_PROVIDER="qdrant"
    $env:RAG_PROVIDER="hybrid_local"
    .venv\Scripts\python.exe ..\scripts\reindex_prod.py

Flags:
    --slice N        chunks embedded+upserted per checkpoint (default 96)
    --full-rebuild   wipe the Qdrant collection first and re-embed everything
    --skip-import    do not import source packs; reindex existing DB sources only
    --batch          embed via the async Gemini Batch API at HALF price ($0.075 vs
                     $0.15 per 1M tokens). Submits one job for all pending chunks,
                     polls until done (target turnaround up to 24h, usually faster),
                     then upserts. Resumable: re-run to keep polling an open job.
                     Requires the optional 'google-genai' dep: pip install -e '.[batch]'
    --poll-interval  seconds between batch job status polls (default 30)
    --batch-workdir  dir for the batch request/result/job-state files (default
                     ./.batch_reindex). Keep it stable so --batch runs can resume.
"""
from __future__ import annotations

import argparse
import sys
import time

from app.ai.interfaces import EmbeddingProviderRequest
from app.ai.registry import get_embedding_provider
from app.ingestion import build_source_chunks, import_source_packs
from app.jurisdictions import jurisdiction_payloads
from app.models import JurisdictionRecord
from app.rag.vector_store import QdrantVectorStore
from app.services import ensure_seed_sources
from app.settings import get_settings
from app.storage import store


def _log(message: str) -> None:
    print(message, flush=True)


def changed_sources(entries: list, stored: dict[str, dict]) -> list:
    """Entries that are new, or whose whole record differs from the stored one.

    Compares the full serialized record, not ``content_hash``: the hash covers
    only the body text, so a title/district/use/date change would slip past it.
    Each upsert is one ~0.44 s round trip to prod, so re-writing all ~11k
    unchanged sources cost 83 of a run's ~87 minutes (#264).

    ``metadata.source_pack_manifest`` is an absolute path to the checkout, so it
    is ignored: otherwise a run from any other machine re-imports everything.
    """

    def comparable(record: dict | None) -> dict | None:
        if record is None:
            return None
        metadata = {k: v for k, v in record.get("metadata", {}).items() if k != "source_pack_manifest"}
        return {**record, "metadata": metadata}

    return [
        entry
        for entry in entries
        if comparable(stored.get(entry.source_id)) != comparable(entry.model_dump(mode="json"))
    ]


def removed_source_ids(entries: list, stored: dict[str, dict]) -> list[str]:
    """Stored sources that came from a pack imported now, and are no longer in it.

    Left in place, a repealed or renamed section stays searchable. A place whose
    whole pack is missing keeps its sources: that is more likely a bad checkout.
    """
    kept = {entry.source_id for entry in entries}
    packs = {entry.metadata["source_pack"] for entry in entries}
    return sorted(
        source_id
        for source_id, record in stored.items()
        if source_id not in kept
        and record.get("metadata", {}).get("source_pack_manifest")
        and record["metadata"].get("source_pack") in packs
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Bulk-load source chunks into production Qdrant.")
    parser.add_argument("--slice", type=int, default=96, help="Chunks per embed/upsert checkpoint.")
    parser.add_argument("--full-rebuild", action="store_true", help="Wipe the collection and re-embed everything.")
    parser.add_argument("--skip-import", action="store_true", help="Skip importing source packs.")
    parser.add_argument("--batch", action="store_true", help="Embed via the async Gemini Batch API at half price.")
    parser.add_argument("--poll-interval", type=float, default=30.0, help="Seconds between batch status polls.")
    parser.add_argument("--batch-workdir", default=".batch_reindex", help="Dir for batch request/result/job-state files.")
    args = parser.parse_args()

    settings = get_settings()
    _log(
        f"providers: embedding={settings.embedding_provider} vector={settings.vector_provider} "
        f"rag={settings.rag_provider} model={settings.gemini_embedding_model}"
    )
    if settings.vector_provider != "qdrant":
        _log("ERROR: VECTOR_PROVIDER must be 'qdrant' for this script.")
        return 2
    if settings.embedding_provider != "gemini":
        _log(f"WARNING: EMBEDDING_PROVIDER is '{settings.embedding_provider}', expected 'gemini'.")

    _log("seeding base sources (ensure_seed_sources)...")
    seed_started = time.monotonic()
    ensure_seed_sources()
    _log(f"  seed check done in {time.monotonic() - seed_started:0.0f}s")

    # Read here, written at the end of the run. The request-time
    # seed_jurisdictions_if_empty() only runs when the table is empty, so a prod
    # DB that was seeded earlier never picks up newly added/promoted jurisdictions
    # (e.g. the VA breadth cities). Without this, their sources get indexed but
    # address resolution still treats them as unsupported. upsert is idempotent
    # and only adds/updates by id -- it never deletes prod-only records.
    juris_payloads = jurisdiction_payloads()
    if not juris_payloads:
        # The data file always has entries; an empty load means `app` resolved to
        # an installed copy without its data files (e.g. a non-editable pip
        # install), and silently continuing would skip the jurisdiction sync.
        _log("ERROR: jurisdiction_payloads() returned 0 records — app/data/jurisdictions.json "
             "was not found. Install the API editable (pip install -e apps/api) so the "
             "repo data files are importable. Aborting.")
        raise SystemExit(3)

    if not args.skip_import:
        entries = import_source_packs()
        if not entries:
            _log("ERROR: import_source_packs() returned 0 sources — the source-pack data "
                 "files were not found (same non-editable-install failure mode). Aborting.")
            raise SystemExit(3)
        stored = {source.source_id: source.model_dump(mode="json") for source in store.list_sources()}
        changed = changed_sources(entries, stored)
        removed = removed_source_ids(entries, stored)
        del stored
        _log(f"{len(entries)} source-pack sources, {len(changed)} new or changed; upserting those...")
        import_started = time.monotonic()
        for index, entry in enumerate(changed, start=1):
            store.upsert_source(entry)
            if index % 100 == 0 or index == len(changed):
                elapsed = time.monotonic() - import_started
                _log(f"  upserted {index}/{len(changed)} sources  {elapsed:0.0f}s elapsed")
        _log(f"imported {len(changed)} new/changed source-pack sources into the DB.")
        # Their Qdrant points go in the prune at the end of the run.
        store.delete_sources(removed)
        _log(f"deleted {len(removed)} sources no longer in their pack: {', '.join(removed) or 'none'}")

    _log("loading sources + building chunks...")
    build_started = time.monotonic()
    sources = store.list_sources()
    chunks = build_source_chunks(sources)
    _log(f"built {len(chunks)} chunks from {len(sources)} sources in {time.monotonic() - build_started:0.0f}s.")

    vector_store = QdrantVectorStore(settings=settings)
    if args.full_rebuild:
        _log("full rebuild: resetting Qdrant collection.")
        vector_store.reset_collection()
        existing_ids: set[str] = set()
    else:
        existing_ids = vector_store.existing_chunk_ids()
        _log(f"{len(existing_ids)} chunks already in Qdrant; they will be skipped.")

    # An id covers the source's text, not how it was cut or titled, so a chunking or title
    # change keeps the id. Embed those again, or the vector describes other text.
    stored_text = {chunk.chunk_id: chunk.chunk_text for chunk in store.list_source_chunks()}
    pending = [
        chunk
        for chunk in chunks
        if chunk.chunk_id not in existing_ids or stored_text.get(chunk.chunk_id, chunk.chunk_text) != chunk.chunk_text
    ]
    del stored_text
    _log(f"{len(pending)} chunks need embedding.")

    if not pending:
        _log("nothing to embed; collection already up to date.")
    elif args.batch:
        from app.ai.gemini_batch_embedding import BatchChunk, run_batch_embedding

        _log(f"batch mode: submitting {len(pending)} chunks to the Gemini Batch API (half price).")
        vectors = run_batch_embedding(
            [BatchChunk(chunk_id=chunk.chunk_id, text=chunk.chunk_text) for chunk in pending],
            api_key=settings.gemini_api_key,
            model=settings.gemini_embedding_model,
            dimensions=settings.gemini_embedding_dimensions,
            work_dir=args.batch_workdir,
            poll_interval_seconds=args.poll_interval,
            log=_log,
        )
        missing = [chunk for chunk in pending if chunk.chunk_id not in vectors]
        # Keep the vectors that were paid for, or one bad row means paying for all of them again.
        pending = [chunk for chunk in pending if chunk.chunk_id in vectors]
        embedded = 0
        for start in range(0, len(pending), args.slice):
            batch = pending[start : start + args.slice]
            vector_store.upsert_chunks(batch, [vectors[chunk.chunk_id] for chunk in batch])
            embedded += len(batch)
            _log(f"  upserted {embedded}/{len(pending)} embedded chunks")
        if missing:
            _log(f"ERROR: batch returned no vector for {len(missing)} chunks. Re-run to embed those.")
            return 1
    else:
        provider = get_embedding_provider(settings)
        embedded = 0
        started = time.monotonic()
        for start in range(0, len(pending), args.slice):
            batch = pending[start : start + args.slice]
            embeddings = provider.embed(
                EmbeddingProviderRequest(texts=[chunk.chunk_text for chunk in batch])
            ).embeddings
            if len(embeddings) != len(batch) or any(not embedding for embedding in embeddings):
                _log("ERROR: embedding provider returned empty vectors. Stopping; re-run to resume.")
                return 1
            vector_store.upsert_chunks(batch, embeddings)
            embedded += len(batch)
            elapsed = time.monotonic() - started
            _log(f"  embedded {embedded}/{len(pending)} (+{len(batch)})  {elapsed:0.0f}s elapsed")

    # New vectors first, then the text, then the prune. Text first hid every changed section
    # from search until its vector arrived, which takes hours in batch mode.
    store.replace_source_chunks(chunks)
    pruned = vector_store.delete_missing_chunk_ids({chunk.chunk_id for chunk in chunks})
    count = vector_store.count()
    _log(f"pruned {pruned} stale points. Qdrant now holds {count} points.")
    if count < len(chunks):
        _log(f"ERROR: count {count} < chunks {len(chunks)}. Re-run to embed the rest.")
        return 1

    # Last, so that a new city is not public before its text can be searched.
    for payload in juris_payloads:
        store.upsert_jurisdiction(JurisdictionRecord.model_validate(payload))
    _log(f"synced {len(juris_payloads)} jurisdiction records from the data file into the DB.")
    _log("DONE")
    return 0


if __name__ == "__main__":
    sys.exit(main())
