from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from collections.abc import Iterator
from typing import Any

from app.ai.interfaces import EmbeddingProvider, EmbeddingProviderRequest
from app.jurisdictions import get_jurisdiction_scope, source_applies_to_jurisdiction
from app.models import SourceChunk
from app.settings import Settings, get_settings

_CHUNK_ID_NAMESPACE = uuid.NAMESPACE_URL
_log = logging.getLogger(__name__)
_KEYWORD_PAYLOAD_INDEX_FIELDS = (
    "jurisdiction_id",
    "state",
    "source_id",
    "source_type",
    "source_version",
    "districts",
    "uses",
)


@dataclass(frozen=True)
class VectorQueryResult:
    chunk_id: str
    distance: float | None
    score: float
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class VectorIndexStatus:
    provider: str
    collection: str | None
    ready: bool
    count: int
    warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class VectorIndexSyncResult:
    provider: str
    collection: str | None
    ready: bool
    count: int
    warnings: list[str] = field(default_factory=list)


class QdrantVectorStore:
    def __init__(
        self,
        *,
        url: str | None = None,
        api_key: str | None = None,
        collection_name: str | None = None,
        client: Any | None = None,
        settings: Settings | None = None,
    ) -> None:
        resolved = settings or get_settings()
        self._url = url or resolved.qdrant_url
        self._api_key = api_key if api_key is not None else (resolved.qdrant_api_key or None)
        self.collection_name = collection_name or resolved.qdrant_collection
        self._client = client

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        try:
            from qdrant_client import QdrantClient
        except ImportError as exc:
            raise RuntimeError(
                "qdrant-client is not installed. Install qdrant-client to use VECTOR_PROVIDER=qdrant."
            ) from exc
        self._client = QdrantClient(url=self._url, api_key=self._api_key, timeout=30)
        return self._client

    def _ensure_collection(self, vector_size: int) -> None:
        from qdrant_client.models import Distance, VectorParams

        client = self._get_client()
        try:
            client.get_collection(self.collection_name)
        except Exception:
            client.create_collection(
                collection_name=self.collection_name,
                vectors_config=VectorParams(size=vector_size, distance=Distance.COSINE),
            )
        self._ensure_payload_indexes()

    def _ensure_payload_indexes(self) -> None:
        """Create keyword indexes for payload fields used in Qdrant filters.

        Called when chunks are written, not on queries: seven requests per query
        added seconds to every question.
        """
        from qdrant_client.models import PayloadSchemaType

        client = self._get_client()
        for field_name in _KEYWORD_PAYLOAD_INDEX_FIELDS:
            try:
                client.create_payload_index(
                    collection_name=self.collection_name,
                    field_name=field_name,
                    field_schema=PayloadSchemaType.KEYWORD,
                    wait=True,
                )
            except Exception:
                # Existing indexes and providers that do not require explicit
                # payload indexes should not block indexing or retrieval. If an
                # index is truly missing, query_points will surface the error.
                continue

    def is_available(self) -> bool:
        try:
            self._get_client().get_collections()
            return True
        except Exception:
            return False

    def upsert_chunks(self, chunks: list[SourceChunk], embeddings: list[list[float]]) -> None:
        if len(chunks) != len(embeddings):
            raise ValueError("Chunk and embedding counts must match.")
        if not chunks:
            return

        from qdrant_client.models import PointStruct

        vector_size = len(embeddings[0])
        self._ensure_collection(vector_size)
        client = self._get_client()
        points = [
            PointStruct(
                id=_chunk_id_to_point_id(chunk.chunk_id),
                vector=embedding,
                payload=_chunk_metadata(chunk),
            )
            for chunk, embedding in zip(chunks, embeddings)
        ]
        client.upsert(collection_name=self.collection_name, points=points, wait=True)

    def delete_missing_chunk_ids(self, valid_chunk_ids: set[str]) -> int:
        from qdrant_client.models import PointIdsList

        existing_chunk_ids = self._scroll_all_chunk_ids()
        stale_chunk_ids = [cid for cid in existing_chunk_ids if cid not in valid_chunk_ids]
        if stale_chunk_ids:
            stale_point_ids = [_chunk_id_to_point_id(cid) for cid in stale_chunk_ids]
            self._get_client().delete(
                collection_name=self.collection_name,
                points_selector=PointIdsList(points=stale_point_ids),
                wait=True,
            )
        return len(stale_chunk_ids)

    def update_chunk_payloads(
        self, payloads_by_chunk_id: dict[str, dict[str, Any]]
    ) -> tuple[int, int]:
        """Set payloads on existing points; skip (never fail on) missing ids.

        Returns ``(updated, skipped)``. A chunk_id can be absent from Qdrant when
        its source text is newer than the last reindex -- new/changed chunks are
        embedded by reindex_prod.py, not by this payload-only retag. We pre-filter
        to the ids actually present so one missing point can't raise 404 and abort
        the whole retag mid-way (which previously left Qdrant half-retagged). If
        the collection is missing/unreadable, ``existing`` is empty and every id is
        skipped rather than 404-stormed.
        """
        if not payloads_by_chunk_id:
            return 0, 0

        client = self._get_client()
        existing = self.existing_chunk_ids()
        updated = 0
        skipped = 0
        for chunk_id, payload in payloads_by_chunk_id.items():
            if not payload:
                continue
            if chunk_id not in existing:
                skipped += 1
                continue
            client.set_payload(
                collection_name=self.collection_name,
                payload=payload,
                points=[_chunk_id_to_point_id(chunk_id)],
                wait=True,
            )
            updated += 1
        return updated, skipped

    def existing_chunk_ids(self) -> set[str]:
        """Chunk ids already stored in Qdrant.

        Used to make reindexing incremental: a chunk_id encodes its source's
        content hash, so an unchanged source keeps the same id and can be
        skipped instead of re-embedded.

        A collection that does not exist yet legitimately means "nothing indexed",
        and returns an empty set so callers embed everything. Every other failure
        -- an unreachable host, a rejected api key, a missing qdrant-client --
        must raise. Reporting "nothing is indexed" when we simply could not look
        turns an incremental reindex into a full re-embed of the entire corpus at
        full cost, and it does so silently. Callers that want to degrade already
        catch this (see ``sync_vector_index``).
        """
        client = self._get_client()
        if not client.collection_exists(self.collection_name):
            return set()
        return set(self._scroll_all_chunk_ids())

    def get_source_chunk_tags(self) -> dict[str, set[tuple[tuple[str, ...], tuple[str, ...]]]]:
        """Map source_id -> the distinct (districts, uses) tags its points carry.

        The SQL twin of this (``SQLAlchemyStore.get_source_chunk_tags``) makes a
        retag that died between its writes visible, but it cannot see the last of
        those writes: payloads live only here. A corpus whose sources and chunk
        rows are both current can still be filtering on the old tags in the vector
        path -- which is exactly what shipped to production once, silently, behind
        a green run. This closes that blind spot.

        Payload-only, no vectors: a full scroll of a 34k-point collection is ~1.6s,
        cheap enough to run unconditionally, which is the point -- the delta has to
        be right when nobody thought to pass --force.

        A collection that does not exist yet means "nothing indexed" and returns
        empty, so callers treat those sources as pending a reindex rather than as
        stale. Every other failure raises, as in ``existing_chunk_ids``.
        """
        if not self._get_client().collection_exists(self.collection_name):
            return {}
        tags: dict[str, set[tuple[tuple[str, ...], tuple[str, ...]]]] = {}
        for payload in self._scroll_payloads(["source_id", "districts", "uses"]):
            tags.setdefault(payload.get("source_id") or "", set()).add(
                (tuple(payload.get("districts") or ()), tuple(payload.get("uses") or ()))
            )
        return tags

    def _scroll_all_chunk_ids(self) -> list[str]:
        return [
            payload["chunk_id"]
            for payload in self._scroll_payloads(["chunk_id"])
            if payload.get("chunk_id")
        ]

    def _scroll_payloads(self, fields: list[str]) -> Iterator[dict[str, Any]]:
        client = self._get_client()
        offset = None
        while True:
            records, next_offset = client.scroll(
                collection_name=self.collection_name,
                with_payload=fields,
                with_vectors=False,
                limit=1000,
                offset=offset,
            )
            for record in records:
                yield record.payload or {}
            if next_offset is None:
                break
            offset = next_offset

    def query(
        self,
        query_embedding: list[float],
        filters: dict[str, Any] | None = None,
        limit: int = 10,
    ) -> list[VectorQueryResult]:
        if not query_embedding:
            return []

        filters = filters or {}
        qdrant_filter = _build_qdrant_filter(filters)
        client = self._get_client()

        try:
            # qdrant-client removed .search() in favour of .query_points() (the
            # response carries the ScoredPoints under .points).
            hits = client.query_points(
                collection_name=self.collection_name,
                query=query_embedding,
                query_filter=qdrant_filter,
                limit=limit * 2,
                with_payload=True,
                with_vectors=False,
            ).points
        except Exception as exc:
            raise RuntimeError(f"Qdrant query failed: {exc}") from exc

        results: list[VectorQueryResult] = []
        for hit in hits:
            metadata = hit.payload or {}
            if not _metadata_matches(metadata, filters):
                continue
            score = float(hit.score)
            results.append(
                VectorQueryResult(
                    chunk_id=str(metadata.get("chunk_id", str(hit.id))),
                    distance=1.0 - score,
                    score=score,
                    metadata=metadata,
                )
            )
            if len(results) >= limit:
                break
        return results

    def reset_collection(self) -> None:
        try:
            self._get_client().delete_collection(self.collection_name)
        except Exception:
            pass

    def count(self) -> int:
        try:
            result = self._get_client().count(collection_name=self.collection_name, exact=True)
            return int(result.count)
        except Exception:
            return 0


# Below this share of the SQL chunk count the vector index is not answering queries
# any more, it is answering a fraction of them. 0.9 leaves room for the handful of
# chunks an incremental embed legitimately lags on without calling a gutted index ready.
VECTOR_COVERAGE_FLOOR = 0.9


def get_vector_index_status(
    settings: Settings | None = None,
    expected_chunk_count: int | None = None,
) -> VectorIndexStatus:
    """Status of the vector index, judged against the corpus it is meant to cover.

    ``expected_chunk_count`` is the SQL chunk count. Without it ``ready`` can only mean
    "not empty", which is how prod served a 31-point index against 34,573 chunks while
    reporting healthy: retrieval returned one irrelevant citation per query and no check
    disagreed. Pass it wherever the caller already knows it.
    """

    resolved = settings or get_settings()
    if resolved.vector_provider == "none":
        return VectorIndexStatus(
            provider="none",
            collection=None,
            ready=False,
            count=0,
            warnings=["Vector index is disabled with VECTOR_PROVIDER=none."],
        )

    store = QdrantVectorStore(settings=resolved)
    try:
        count = store.count()
    except Exception as exc:
        _log.warning("Vector index check failed: %s", exc)  # /health is public, so only the kind goes there
        return VectorIndexStatus(
            provider=resolved.vector_provider,
            collection=resolved.qdrant_collection,
            ready=False,
            count=0,
            warnings=[f"Vector index check failed ({type(exc).__name__})."],
        )

    if count <= 0:
        return VectorIndexStatus(
            provider=resolved.vector_provider,
            collection=resolved.qdrant_collection,
            ready=False,
            count=0,
            warnings=["Qdrant vector collection is empty."],
        )

    warnings: list[str] = []
    ready = True
    if expected_chunk_count and expected_chunk_count > 0:
        floor = expected_chunk_count * VECTOR_COVERAGE_FLOOR
        if count < floor:
            ready = False
            warnings.append(
                f"Qdrant vector collection holds {count} of {expected_chunk_count} chunks "
                f"({count / expected_chunk_count:.1%}); retrieval is running on a partial index."
            )
    return VectorIndexStatus(
        provider=resolved.vector_provider,
        collection=resolved.qdrant_collection,
        ready=ready,
        count=count,
        warnings=warnings,
    )


def sync_vector_index(
    chunks: list[SourceChunk],
    embedding_provider: EmbeddingProvider,
    settings: Settings | None = None,
    *,
    full_rebuild: bool = False,
    prune: bool = True,
    prune_keep_ids: set[str] | None = None,
) -> VectorIndexSyncResult:
    """Reconcile Qdrant with ``chunks``, embedding only what is missing.

    Incremental by default: chunks whose id is already in Qdrant are skipped
    (their content is unchanged because the id encodes the content hash), so
    re-running after a partial/timed-out reindex resumes instead of starting
    over. Stale points are pruned at the end via ``delete_missing_chunk_ids``.
    Pass ``full_rebuild=True`` to wipe the collection and re-embed everything.

    Embedding + upsert are performed in batches (``VECTOR_REINDEX_BATCH_SIZE``,
    default 100) and each batch is committed to Qdrant before the next one
    starts.  This means a timed-out or killed run makes durable progress: the
    next call will skip already-present chunk_ids and pick up from where it left
    off.  If a batch fails after earlier batches have already been committed,
    the function returns the real committed count together with a warning rather
    than discarding the completed work.
    """
    resolved = settings or get_settings()
    if resolved.vector_provider == "none":
        return VectorIndexSyncResult(
            provider="none",
            collection=None,
            ready=False,
            count=0,
            warnings=["Vector index skipped because VECTOR_PROVIDER=none."],
        )

    store = QdrantVectorStore(settings=resolved)
    batch_size = resolved.vector_reindex_batch_size
    warnings: list[str] = []

    try:
        if resolved.vector_provider == "qdrant" and full_rebuild:
            store.reset_collection()
        existing_ids = set() if full_rebuild else store.existing_chunk_ids()
        pending = [chunk for chunk in chunks if chunk.chunk_id not in existing_ids]
    except Exception as exc:
        _log.error("Vector index sync failed during setup: %s", exc)
        return VectorIndexSyncResult(
            provider=resolved.vector_provider,
            collection=resolved.qdrant_collection,
            ready=False,
            count=0,
            warnings=[str(exc)],
        )

    batches_committed = 0
    if pending:
        for batch_start in range(0, len(pending), batch_size):
            batch = pending[batch_start : batch_start + batch_size]
            try:
                batch_embeddings = embedding_provider.embed(
                    EmbeddingProviderRequest(texts=[chunk.chunk_text for chunk in batch])
                ).embeddings
            except Exception as exc:
                msg = (
                    f"Embedding failed on batch starting at index {batch_start} "
                    f"({batches_committed} batch(es) already committed): {exc}"
                )
                _log.error(msg)
                warnings.append(msg)
                break

            if not batch_embeddings or any(not emb for emb in batch_embeddings):
                msg = (
                    f"Embedding provider returned empty vectors for batch starting at index "
                    f"{batch_start}; stopping (prior {batches_committed} batch(es) committed)."
                )
                _log.error(msg)
                warnings.append(msg)
                break

            try:
                store.upsert_chunks(batch, batch_embeddings)
            except Exception as exc:
                msg = (
                    f"Upsert failed on batch starting at index {batch_start} "
                    f"({batches_committed} batch(es) already committed): {exc}"
                )
                _log.error(msg)
                warnings.append(msg)
                break

            batches_committed += 1

    # If no batches at all were committed and there is a failure warning,
    # treat the result as "nothing done" with count=0 for clarity.
    # Otherwise return the real count reflecting durable progress.
    try:
        # A paged reindex passes prune=False for each page (the other pages'
        # ids are not in `chunks`, so pruning per page would delete work the
        # run is still doing) and makes one final call with prune_keep_ids set
        # to every id in the corpus. After a failure the old vectors stay: their
        # replacements were never stored.
        if prune and not warnings:
            store.delete_missing_chunk_ids(
                prune_keep_ids
                if prune_keep_ids is not None
                else {chunk.chunk_id for chunk in chunks}
            )
        count = store.count()
    except Exception as exc:
        warnings.append(f"Post-sync cleanup failed: {exc}")
        try:
            count = store.count()
        except Exception:
            count = 0

    if warnings and batches_committed == 0 and not pending:
        # pending was empty, warnings came from cleanup — return real count
        pass
    elif warnings and batches_committed == 0 and pending:
        # Nothing committed at all — preserve the "count=0" contract so the
        # caller knows the index wasn't updated.
        return VectorIndexSyncResult(
            provider=resolved.vector_provider,
            collection=resolved.qdrant_collection,
            ready=False,
            count=0,
            warnings=warnings,
        )

    return VectorIndexSyncResult(
        provider=resolved.vector_provider,
        collection=resolved.qdrant_collection,
        ready=count > 0 and count >= len(chunks),
        count=count,
        warnings=warnings if warnings else ([] if count else ["Qdrant vector collection is empty."]),
    )


def _chunk_id_to_point_id(chunk_id: str) -> str:
    return str(uuid.uuid5(_CHUNK_ID_NAMESPACE, chunk_id))


def _chunk_metadata(chunk: SourceChunk) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "chunk_id": chunk.chunk_id,
        "source_id": chunk.source_id,
        "jurisdiction_id": chunk.jurisdiction_id or "",
        "jurisdiction_scope": chunk.metadata.get(
            "jurisdiction_scope",
            "global" if chunk.jurisdiction_id == "*" else "local",
        ),
        "state": chunk.metadata.get("state", ""),
        "county": chunk.metadata.get("county", ""),
        "municipality": chunk.metadata.get("municipality", ""),
        "source_type": chunk.source_type,
        "section_ref": chunk.section_ref,
        "url": chunk.url or "",
        "effective_date": chunk.effective_date or "",
        "retrieved_at": chunk.retrieved_at or "",
        "districts": [d for d in chunk.districts if d],
        "uses": [u for u in chunk.uses if u],
        "source_version": chunk.source_version or "",
        "content_hash": chunk.metadata.get("content_hash", chunk.source_text_hash),
        "coverage_status": chunk.metadata.get("coverage_status", ""),
        "token_count": chunk.token_count,
    }
    for key, value in chunk.metadata.items():
        if isinstance(value, (str, int, float, bool)) and key not in metadata:
            metadata[key] = value
    return metadata


def _build_qdrant_filter(filters: dict[str, Any]) -> Any | None:
    from qdrant_client.models import FieldCondition, Filter, MatchValue

    must: list[Any] = []

    jurisdiction_id = filters.get("jurisdiction_id")
    if jurisdiction_id:
        jurisdiction_scope = get_jurisdiction_scope(str(jurisdiction_id))
        should: list[Any] = [
            FieldCondition(key="jurisdiction_id", match=MatchValue(value=jurisdiction_id))
        ]
        if jurisdiction_scope and jurisdiction_scope.parent_jurisdiction_id:
            should.append(
                FieldCondition(
                    key="jurisdiction_id",
                    match=MatchValue(value=jurisdiction_scope.parent_jurisdiction_id),
                )
            )
        if jurisdiction_scope and jurisdiction_scope.state:
            should.append(
                Filter(
                    must=[
                        FieldCondition(key="jurisdiction_id", match=MatchValue(value="*")),
                        FieldCondition(key="state", match=MatchValue(value=jurisdiction_scope.state)),
                    ]
                )
            )
        must.append(Filter(should=should))

    for key in ["source_id", "source_type", "source_version"]:
        value = filters.get(key)
        if value:
            must.append(FieldCondition(key=key, match=MatchValue(value=value)))

    district = filters.get("district")
    if district and district not in {"unknown", "*", ""}:
        # A chunk tagged districts=["unknown"] is unclassified-by-district and
        # applies to any queried district, mirroring the uses/"general" wildcard
        # below. Without the "unknown" branch, the unclassified scraped-ordinance
        # corpus is filtered out of every district-specific query.
        must.append(
            Filter(
                should=[
                    FieldCondition(key="districts", match=MatchValue(value=district)),
                    FieldCondition(key="districts", match=MatchValue(value="unknown")),
                ]
            )
        )

    use = filters.get("use")
    if use and use not in {"general", "*", ""}:
        must.append(
            Filter(
                should=[
                    FieldCondition(key="uses", match=MatchValue(value=use)),
                    FieldCondition(key="uses", match=MatchValue(value="general")),
                    # The permitted-use matrix covers every use; it must never be
                    # filtered out by a use-specific query (it is the primary
                    # evidence for the decision). Treat it as a use wildcard.
                    FieldCondition(key="uses", match=MatchValue(value="principal_uses")),
                ]
            )
        )

    # effective_date range filtering is handled in post-filter _metadata_matches
    if not must:
        return None
    return Filter(must=must)


def _metadata_matches(metadata: dict[str, Any], filters: dict[str, Any]) -> bool:
    jurisdiction_id = filters.get("jurisdiction_id")
    if jurisdiction_id and not source_applies_to_jurisdiction(
        source_jurisdiction_id=str(metadata.get("jurisdiction_id") or "") or None,
        source_metadata=metadata,
        target_jurisdiction_id=str(jurisdiction_id),
    ):
        return False
    district = filters.get("district")
    if (
        district
        and district != "unknown"
        and not _list_value_contains(metadata.get("districts"), district, wildcard="*")
        and not _list_value_contains(metadata.get("districts"), "unknown")
    ):
        return False
    use = filters.get("use")
    if use and not (
        _list_value_contains(metadata.get("uses"), use, wildcard="general")
        or _list_value_contains(metadata.get("uses"), "general")
        # The permitted-use matrix covers every use; never filter it out.
        or _list_value_contains(metadata.get("uses"), "principal_uses")
    ):
        return False
    effective_on_or_before = filters.get("effective_on_or_before")
    effective_date = str(metadata.get("effective_date") or "")
    if effective_on_or_before and effective_date and effective_date > str(effective_on_or_before):
        return False
    return True


def _list_value_contains(value: Any, needle: str, wildcard: str | None = None) -> bool:
    if isinstance(value, list):
        return needle in value or (wildcard is not None and wildcard in value)
    haystack = str(value or "")
    return f"|{needle}|" in haystack or (wildcard is not None and f"|{wildcard}|" in haystack)
