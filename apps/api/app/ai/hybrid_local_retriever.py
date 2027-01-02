from __future__ import annotations

from collections import Counter
import hashlib
import json
import logging
import math
import re
import time
from dataclasses import replace
from itertools import dropwhile

from app.ai.embedding_provider import cosine_similarity
from app.ai.interfaces import (
    EmbeddingProvider,
    EmbeddingProviderRequest,
    RetrievalProviderRequest,
    RetrievalProviderResult,
)
from app.ai.source_registry_retriever import SourceRegistryRetrievalProvider, ensure_source_index_ready
from app.ai.use_table import column_names, fold as _fold
from app.models import RetrievalDiagnostics, SourceChunk, SourceCitation
from app.settings import get_settings
from app.storage import SQLiteStore, store

logger = logging.getLogger(__name__)


TOKEN_PATTERN = re.compile(r"[a-z0-9]+")

# Dimensional-question intent: the request asks for a bulk/area/setback number
# rather than a use permission. Generic across jurisdictions — keyed only on the
# question vocabulary, never a city/section name.
#
# Two layers:
#   * ``_DIMENSIONAL_INTENT_PATTERN`` — the broad GATE. Fires on both ordinance
#     vocabulary AND plain-English phrasings ("how tall", "how big", "size of the
#     lot", "minimum size", "how many stories") so a natural-language dimensional
#     question still triggers the reserve instead of silently abstaining. Used
#     only via ``.search()`` to decide whether the reserve runs at all.
#   * ``_DIMENSIONAL_METRIC_PATTERN`` — the narrow TARGETING vocabulary. Only the
#     metric phrases that actually appear in ordinance chunk text (lot area,
#     setback, height, ...). Used via ``.finditer()`` to build ``target_phrases``
#     for pass-1 chunk matching. Plain-English phrasings are deliberately absent
#     here: they never appear in code text, so they would make pass-1 match
#     nothing — instead they fall through to the pass-2 number-bearing fallback.
#
# FAR is matched only as the real term ("floor area ratio") or the acronym
# ("F.A.R." / "FAR", case-sensitive) so the English word "far" cannot trigger it.
_FAR_TERM = r"floor\s+area\s+ratio"
# Case-sensitive even though the surrounding pattern is IGNORECASE: the inline
# ``(?-i:...)`` scope keeps the acronym upper-case-only so the English word "far"
# can never match the Floor-Area-Ratio acronym.
_FAR_ACRONYM = r"(?-i:F\.?A\.?R\.?)"

_DIMENSIONAL_METRIC_PATTERN = re.compile(
    r"\b(?:lot\s+area|lot\s+size|lot\s+width|lot\s+coverage|lot\s+frontage|"
    r"setback|set\s*back|yard|height|frontage|square\s+feet|square\s+foot|"
    r"sq\.?\s*ft|acreage|acre|density|floor\s+area|" + _FAR_TERM + r"|bulk|"
    r"dimensional)\b|\b" + _FAR_ACRONYM + r"\b",
    re.IGNORECASE,
)

# Plain-English dimensional phrasings that do NOT appear in ordinance text. These
# extend the GATE only (never targeting). Carefully scoped so use-permissibility
# queries ("retail store", "backyard shed", "graveyard business") never match:
# the "how <adj>" forms require a measurement adjective, and the bare "stories"/
# "size" forms are anchored to size/story vocabulary, not "store"/"yard".
_DIMENSIONAL_PLAIN_PATTERN = re.compile(
    r"how\s+(?:tall|big|large|small|wide|high|deep|far\s+back|much\s+land)\b|"
    r"how\s+many\s+stor(?:ies|eys)\b|"
    r"\b(?:size\s+of\s+(?:the\s+|my\s+|a\s+)?lot|lot\s+size)\b|"
    r"\b(?:smallest|largest|biggest)\s+(?:permitted\s+|allowable\s+|allowed\s+)?lot\b|"
    r"\b(?:minimum|maximum|max|min)\s+(?:lot\s+)?(?:size|area|dimensions?)\b|"
    r"\bstor(?:ies|eys)\b",
    re.IGNORECASE,
)

_DIMENSIONAL_INTENT_PATTERN = re.compile(
    "(?:" + _DIMENSIONAL_METRIC_PATTERN.pattern + ")|(?:"
    + _DIMENSIONAL_PLAIN_PATTERN.pattern + ")",
    re.IGNORECASE,
)

# A chunk actually carries a dimensional measurement: a number followed by a
# length/area unit. Tolerates the ``Spelled-out (12,345) square feet`` ordinance
# style — codes routinely parenthesize the numeral, so the digits are followed by
# ``)`` (and sometimes a period/comma) before the unit. Kept tight otherwise so it
# does not match arbitrary numeric prose (cross-references, dates, fee amounts).
_DIMENSIONAL_VALUE_PATTERN = re.compile(
    r"\d[\d,]*\s*\)?[.,]?\s*(?:square\s+feet|square\s+foot|sq\.?\s*ft|"
    r"acres?\b|feet\b|foot\b|ft\.?\b)",
    re.IGNORECASE,
)

# A reindex is under way: the answer may lack a section, so it is not cached.
_HITS_WITHOUT_TEXT = "vector hits without stored text"
_CACHE_NAMESPACE = "retrieval"


class HybridLocalRetrievalProvider:
    name = "hybrid_local"

    def __init__(
        self,
        source_store: SQLiteStore = store,
        embedding_provider: EmbeddingProvider | None = None,
    ) -> None:
        self.source_store = source_store
        self.embedding_provider = embedding_provider

    def retrieve(self, request: RetrievalProviderRequest) -> RetrievalProviderResult:
        start = time.monotonic()
        ensure_source_index_ready(self.source_store)
        settings = get_settings()
        source_index_version = _source_index_version(self.source_store, settings.source_index_version)

        # ------------------------------------------------------------------ #
        # Cache check
        # ------------------------------------------------------------------ #
        cache_key: str | None = None
        if settings.cache_enabled:
            try:
                from app.cache import get_cache

                cache = get_cache()
                cache_key = _build_retrieval_cache_key(request, source_index_version)
                cached = cache.get(_CACHE_NAMESPACE, cache_key)
                if cached is not None:
                    # Deserialize citations from cached JSON
                    from app.models import SourceChunk as _SCH
                    from app.models import SourceCitation as _SC

                    cached_citations = cached.get("citations", cached) if isinstance(cached, dict) else cached
                    cached_chunks = cached.get("chunks", []) if isinstance(cached, dict) else []
                    citations = [_SC.model_validate(c) for c in cached_citations]
                    chunks = [_SCH.model_validate(c) for c in cached_chunks]
                    return RetrievalProviderResult(
                        citations=citations,
                        chunks=chunks,
                        diagnostics=RetrievalDiagnostics(
                            query_text=request.query,
                            filters={
                                "jurisdiction_id": request.jurisdiction_id,
                                "district": request.district,
                                "use": request.inferred_use,
                            },
                            sql_chunk_count=0,
                            vector_hit_count=None,
                            vector_provider=settings.vector_provider,
                            fallback_used=False,
                            fallback_reason="cache_hit",
                            elapsed_ms=(time.monotonic() - start) * 1000,
                        ),
                    )
            except Exception:
                cache_key = None  # Cache unavailable; continue without it.

        # ------------------------------------------------------------------ #
        # Live retrieval
        # ------------------------------------------------------------------ #
        result: RetrievalProviderResult | None = None

        if settings.vector_provider == "qdrant" and self.embedding_provider:
            try:
                result = self._retrieve_with_qdrant(request, start)
            except Exception as exc:
                # Qdrant failed; fall through to SQL-backed keyword retrieval.
                logger.exception("Vector retrieval failed; using keyword search")
                result = self._fallback_to_sql(
                    request,
                    start,
                    vector_hit_count=None,
                    reason=f"Vector retrieval failed ({type(exc).__name__})",
                )

        if result is None:
            # No Qdrant or no embedding provider; use SQL-backed keyword retrieval.
            chunks = self.source_store.list_source_chunks_filtered(
                jurisdiction_id=request.jurisdiction_id,
                district=request.district,
                use=request.inferred_use,
            )
            if not chunks:
                fallback = SourceRegistryRetrievalProvider(self.source_store).retrieve(request)
                result = RetrievalProviderResult(
                    citations=fallback.citations,
                    diagnostics=RetrievalDiagnostics(
                        query_text=request.query,
                        filters={
                            "jurisdiction_id": request.jurisdiction_id,
                            "district": request.district,
                            "use": request.inferred_use,
                        },
                        sql_chunk_count=0,
                        vector_hit_count=None,
                        vector_provider=settings.vector_provider,
                        fallback_used=True,
                        fallback_reason="no SQL chunks matched filters",
                        elapsed_ms=(time.monotonic() - start) * 1000,
                    ),
                )
            else:
                sql_result = self._sql_keyword_retrieve(request, chunks, start)
                result = RetrievalProviderResult(
                    citations=sql_result.citations,
                    diagnostics=RetrievalDiagnostics(
                        query_text=request.query,
                        filters={
                            "jurisdiction_id": request.jurisdiction_id,
                            "district": request.district,
                            "use": request.inferred_use,
                        },
                        sql_chunk_count=len(chunks),
                        vector_hit_count=None,
                        vector_provider=settings.vector_provider,
                        fallback_used=False,
                        fallback_reason=None,
                        elapsed_ms=(time.monotonic() - start) * 1000,
                    ),
                )

        # ------------------------------------------------------------------ #
        # Cache store
        # ------------------------------------------------------------------ #
        # A fallback is weaker, and would outlive the outage in the cache.
        degraded = result.diagnostics is not None and (
            result.diagnostics.fallback_used or result.diagnostics.fallback_reason == _HITS_WITHOUT_TEXT
        )
        if cache_key and settings.cache_enabled and result.citations and not degraded:
            try:
                from app.cache import get_cache

                cache = get_cache()
                cache.put(
                    _CACHE_NAMESPACE,
                    cache_key,
                    {
                        "citations": [c.model_dump() for c in result.citations],
                        "chunks": [c.model_dump() for c in result.chunks],
                    },
                    version=source_index_version or None,
                    ttl_seconds=settings.cache_default_ttl,
                )
            except Exception:
                pass  # Cache write failure is non-fatal.

        return result

    def _sql_keyword_retrieve(
        self,
        request: RetrievalProviderRequest,
        chunks: list[SourceChunk],
        start: float,
        *,
        embed: bool = True,
    ) -> RetrievalProviderResult:
        # "C5-3 in the Special Midtown District" reads C5-3's use lists, then Midtown's own rules.
        code = request.district_code
        request = replace(request, district_code=code.split(" in the ")[0] if code else code)
        query = request.query
        query_tokens = _tokens(query)
        chunk_vectors = [[] for _ in chunks]
        query_vector: list[float] = []

        if self.embedding_provider and embed:
            embeddings = self.embedding_provider.embed(
                EmbeddingProviderRequest(texts=[query, *[chunk.chunk_text for chunk in chunks]])
            ).embeddings
            if embeddings:
                query_vector = embeddings[0]
                chunk_vectors = embeddings[1:]

        scored = [
            (
                _score_chunk(chunk, request, query_tokens)
                + cosine_similarity(query_vector, chunk_vectors[index]),
                chunk,
            )
            for index, chunk in enumerate(chunks)
        ]
        ranked = [(score, chunk) for score, chunk in sorted(scored, key=lambda item: item[0], reverse=True) if score > 0]

        top = _diversify_ranked(ranked)
        # Same permitted-use-table and dimensional reservations the Qdrant path
        # applies. This branch is not test-only: it also serves any deployment
        # without a vector store and every _fallback_to_sql degradation in prod,
        # which previously lost the use table -- the primary evidence for a use
        # decision -- exactly when retrieval was already degraded. Both helpers
        # are pure functions of ``ranked``, so they need no vector hits. (The
        # third reserve, _ensure_district_definitions, is keyed on the district
        # query's vector hits and has no SQL analogue, so it stays Qdrant-only.)
        top = _ensure_use_table_rows(top, ranked, request=request)
        top = _ensure_defined_use_row(top, ranked, [c for _, c in ranked if "use_definitions" in c.uses], request)
        top = _ensure_use_table_rows(top, ranked, marker="use_standards", reserve=1)
        top = _ensure_special_district_rules(top, self.source_store, request, code)
        top = _ensure_dimensional_rows(top, ranked, request)
        top = _mark_lists_taken_in(top, [c for c in chunks if "principal_uses" in c.uses], request)
        top = _mark_accessory_rows(top, chunks)
        return RetrievalProviderResult(
            citations=[
                SourceCitation(
                    source_id=chunk.source_id,
                    title=chunk.title,
                    excerpt=chunk.chunk_text,
                    section_ref=chunk.section_ref,
                    chunk_id=chunk.chunk_id,
                    jurisdiction_id=chunk.jurisdiction_id,
                    source_type=chunk.source_type,
                    url=chunk.url,
                    effective_date=chunk.effective_date,
                    retrieved_at=chunk.retrieved_at,
                    score=round(score, 4),
                    metadata=chunk.metadata,
                )
                for score, chunk in top
            ],
            chunks=[chunk for _, chunk in top],
        )

    # Secondary query injected alongside the primary to ensure procedural and
    # use-classification chapters surface even when the project description is
    # too use-specific to rank them densely on its own.
    _PERMIT_PATH_QUERY = (
        "permitted uses additional use regulations site plan "
        "planning commission FMPC approval permit requirements"
    )

    # Tertiary query that surfaces the zoning-district definitions ("legend").
    # Permitted-use tables list districts by code (e.g. DD, NC, RC4) while a
    # request names the district in prose (e.g. "Downtown District", "regional
    # commercial corridor"). A jurisdiction-neutral analysis prompt can only map
    # name->code when this legend is in the excerpts, so we retrieve and reserve
    # a slot for it (see _ensure_district_definitions).
    _DISTRICT_DEFINITIONS_QUERY = (
        "zoning district definitions and designations: names, codes, and "
        "purpose of each residential, commercial, mixed-use, and industrial "
        "zoning district in the jurisdiction"
    )

    def _retrieve_with_qdrant(
        self,
        request: RetrievalProviderRequest,
        start: float,
    ) -> RetrievalProviderResult | None:
        # "C5-3 in the Special Midtown District" reads C5-3's use lists, then Midtown's own rules.
        code = request.district_code
        request = replace(request, district_code=code.split(" in the ")[0] if code else code)
        if not self.embedding_provider:
            return None

        # Batch all supplementary embeddings in one API call to avoid extra round-trips.
        emb_resp = self.embedding_provider.embed(
            EmbeddingProviderRequest(
                texts=[request.query, self._PERMIT_PATH_QUERY, self._DISTRICT_DEFINITIONS_QUERY],
                quick=True,
            )
        ).embeddings
        query_embedding = emb_resp[0] if emb_resp else []
        if not query_embedding:
            # Caught by retrieve(): keyword search, without embedding every chunk of the city.
            raise RuntimeError("the embedding provider returned no vector")
        permit_embedding = emb_resp[1] if len(emb_resp) > 1 else None
        district_embedding = emb_resp[2] if len(emb_resp) > 2 else None

        from app.rag.vector_store import QdrantVectorStore  # lazy import to avoid circular dependency

        settings = get_settings()
        vector_filters = {
            "jurisdiction_id": request.jurisdiction_id,
            "district": request.district,
            "use": request.inferred_use,
        }
        vs = QdrantVectorStore()
        primary_hits = vs.query(query_embedding, filters=vector_filters, limit=20)

        # Supplement with a permit-path query so procedural chapters (e.g.
        # site-plan requirements) are not crowded out by use-type chunks.
        permit_hits = (
            vs.query(permit_embedding, filters=vector_filters, limit=10)
            if permit_embedding
            else []
        )

        # Supplement with a district-definitions query so the district "legend"
        # (name->code mapping) is available for district inference.
        district_hits = (
            vs.query(district_embedding, filters=vector_filters, limit=6)
            if district_embedding
            else []
        )

        # Merge: keep the highest score seen for each chunk across all queries.
        hit_by_id: dict[str, object] = {}
        for hit in primary_hits + permit_hits + district_hits:
            existing = hit_by_id.get(hit.chunk_id)
            if existing is None or hit.score > existing.score:
                hit_by_id[hit.chunk_id] = hit
        vector_hits = list(hit_by_id.values())

        if not vector_hits:
            return self._fallback_to_sql(
                request,
                start,
                vector_hit_count=0,
                reason="Qdrant returned no matching points",
            )

        chunks = self.source_store.get_source_chunks_by_ids([hit.chunk_id for hit in vector_hits])
        chunk_by_id = {chunk.chunk_id: chunk for chunk in chunks}
        query_tokens = _tokens(request.query)
        scored: list[tuple[float, SourceChunk]] = []
        vector_score_by_id = {hit.chunk_id: hit.score for hit in vector_hits}

        for hit in vector_hits:
            chunk = chunk_by_id.get(hit.chunk_id)
            if not chunk:
                continue
            keyword_score = _score_chunk(chunk, request, query_tokens)
            if keyword_score <= 0:
                continue
            scored.append((vector_score_by_id.get(chunk.chunk_id, 0.0) + keyword_score, chunk))

        ranked = sorted(scored, key=lambda item: item[0], reverse=True)
        diag = RetrievalDiagnostics(
            query_text=request.query,
            filters=vector_filters,
            sql_chunk_count=len(chunks),
            vector_hit_count=len(vector_hits),
            vector_provider=settings.vector_provider,
            fallback_used=False,
            fallback_reason=_HITS_WITHOUT_TEXT if any(h.chunk_id not in chunk_by_id for h in vector_hits) else None,
            elapsed_ms=(time.monotonic() - start) * 1000,
        )
        top = _diversify_ranked(ranked)
        # Guarantee the district legend is present even when the keyword gate or
        # the top_n cutoff would otherwise drop it (it rarely shares tokens with a
        # use-specific request), so a generic prompt can map district name->code.
        top = _ensure_district_definitions(top, district_hits, chunk_by_id, vector_score_by_id)
        # Guarantee the permitted-use table row for the inferred use survives: it
        # is the primary evidence for the decision but shares a section_ref with
        # the chapter narrative, so the per-section diversify cap can drop it.
        # A table's row chunks are mostly P/S symbols and rarely make the vector
        # top-k, so the row for the use may not be a hit at all -- offer the
        # reserve every tagged table chunk in the jurisdiction (a few dozen).
        lists: list[SourceChunk] = []
        seen = {chunk.chunk_id for _, chunk in ranked}
        tables = [
            (_score_chunk(chunk, request, query_tokens), chunk)
            for chunk in self.source_store.list_source_chunks_filtered(
                jurisdiction_id=request.jurisdiction_id, district=request.district, use_tag="principal_uses"
            )
            if chunk.chunk_id not in seen
        ]
        top = _ensure_use_table_rows(top, ranked + tables, request=request)
        # ``tables`` holds only the parcel's own district family, so a commercial parcel
        # never sees that the residential lists name apartments.
        if request.district_code and not any(_column_fit(chunk, request.district_code) for _, chunk in tables):
            lists = self.source_store.list_source_chunks_filtered(
                jurisdiction_id=request.jurisdiction_id, use_tag="principal_uses"
            )
            top = _ensure_use_named_elsewhere(top, lists, request)
        # The definition naming the right row is no likelier to be a hit than the row.
        definitions = self.source_store.list_source_chunks_filtered(
            jurisdiction_id=request.jurisdiction_id, use_tag="use_definitions"
        )
        top = _ensure_defined_use_row(top, ranked + tables, definitions, request)
        # Guarantee the accessory / additional-standards section that qualifies the
        # use survives too: it is what separates "allowed" from "allowed, but".
        top = _ensure_use_table_rows(top, ranked, marker="use_standards", reserve=1)
        top = _ensure_special_district_rules(top, self.source_store, request, code)
        # Guarantee a number-bearing chunk survives for a dimensional question
        # (minimum lot area, setback, height, ...). The target district section is
        # retrieved, but the chunk holding the literal measurement sentence often
        # loses the per-section diversify cap to its siblings, so the model never
        # sees the number and abstains. Only fires on dimensional intent, so
        # use-permissibility queries are unaffected.
        top = _ensure_dimensional_rows(top, ranked, request)
        top = _mark_lists_taken_in(top, lists, request)
        top = _note_lines_naming_the_use(top, lists, request)
        top = _mark_accessory_rows(top, [chunk for _, chunk in ranked + tables])
        return RetrievalProviderResult(
            citations=[
                SourceCitation(
                    source_id=chunk.source_id,
                    title=chunk.title,
                    excerpt=chunk.chunk_text,
                    section_ref=chunk.section_ref,
                    chunk_id=chunk.chunk_id,
                    jurisdiction_id=chunk.jurisdiction_id,
                    source_type=chunk.source_type,
                    url=chunk.url,
                    effective_date=chunk.effective_date,
                    retrieved_at=chunk.retrieved_at,
                    score=round(score, 4),
                    metadata=chunk.metadata,
                )
                for score, chunk in top
            ],
            chunks=[chunk for _, chunk in top],
            diagnostics=diag,
        )

    def _fallback_to_sql(
        self,
        request: RetrievalProviderRequest,
        start: float,
        *,
        vector_hit_count: int | None,
        reason: str,
    ) -> RetrievalProviderResult:
        settings = get_settings()
        chunks = self.source_store.list_source_chunks_filtered(
            jurisdiction_id=request.jurisdiction_id,
            district=request.district,
            use=request.inferred_use,
        )
        # Keywords alone: embedding needs a call for every few dozen sections of the city, and may be what failed.
        sql_result = self._sql_keyword_retrieve(request, chunks, start, embed=False)
        return RetrievalProviderResult(
            citations=sql_result.citations,
            chunks=sql_result.chunks,
            diagnostics=RetrievalDiagnostics(
                query_text=request.query,
                filters={
                    "jurisdiction_id": request.jurisdiction_id,
                    "district": request.district,
                    "use": request.inferred_use,
                },
                sql_chunk_count=len(chunks),
                vector_hit_count=vector_hit_count,
                vector_provider=settings.vector_provider,
                fallback_used=True,
                fallback_reason=reason,
                elapsed_ms=(time.monotonic() - start) * 1000,
            ),
        )


def _ensure_district_definitions(
    top: list[tuple[float, "SourceChunk"]],
    district_hits: list,
    chunk_by_id: dict[str, "SourceChunk"],
    vector_score_by_id: dict[str, float],
    *,
    reserve: int = 2,
) -> list[tuple[float, "SourceChunk"]]:
    """Append the best district-definition chunk(s) when not already included.

    Permitted-use tables list districts by code (DD, NC, RC4, ...) while a request
    names the district in prose ("Downtown District", "regional commercial
    corridor"). A jurisdiction-neutral analysis prompt can only bridge name->code
    when the district-definitions section is in the excerpts. That section seldom
    shares tokens with a use-specific request, so the keyword gate and the top_n
    cutoff tend to drop it; reserve up to ``reserve`` slots for it here, ranked by
    the district-definitions query. Generic (no hard-coded chapter/section names).
    """
    if not district_hits:
        return top
    existing = {chunk.chunk_id for _, chunk in top}
    augmented = list(top)
    added = 0
    for hit in district_hits:
        if added >= reserve:
            break
        chunk = chunk_by_id.get(hit.chunk_id)
        if chunk is None or chunk.chunk_id in existing:
            continue
        score = vector_score_by_id.get(chunk.chunk_id, getattr(hit, "score", 0.0))
        augmented.append((score, chunk))
        existing.add(chunk.chunk_id)
        added += 1
    return augmented


def _ensure_use_table_rows(
    top: list[tuple[float, "SourceChunk"]],
    ranked: list[tuple[float, "SourceChunk"]],
    *,
    marker: str = "principal_uses",
    reserve: int = 2,
    request: "RetrievalProviderRequest | None" = None,
) -> list[tuple[float, "SourceChunk"]]:
    """Guarantee the permitted-use table row(s) for the inferred use are present.

    The permitted-use matrix is the primary evidence for a use decision, yet it is
    typically split across many chunks that share one section_ref with the
    chapter's narrative and additional-use-regulation text. The per-section
    diversify cap can therefore drop the matching table row, leaving only narrative
    conditions — which makes a use look merely "conditional" when the table in fact
    does not permit it in the identified district at all. Reserve up to ``reserve``
    slots for the highest-ranked permitted-use-table chunks (tagged via the
    ingestion-level ``principal_uses`` use marker). Generic across jurisdictions.

    ``marker`` also serves the second evidence class, ``use_standards``: the
    accessory / supplemental / additional-standards sections that decide whether a
    use is merely conditional or outright restricted. Those lose ranking to the
    base-district sections (an exact district match scores +2.0 against their
    "unknown" +1.2), so an answer came back "likely_allowed" with the section that
    qualifies it never in the excerpts. Its reserve is deliberately smaller: one
    scenario needs one standards section, and every sibling in the family ties on
    district and use, so token overlap alone picks the topical one.
    """
    if request is not None and marker == "principal_uses":
        # A use-table section also carries its legend prose ("A 'P' indicates..."),
        # tagged like the table, and prose outranks a pipe-diluted row -- so two
        # legend chunks filled the reserve and the row answering the question
        # never reached the model. Prefer the chunk whose table has the parcel's
        # district column and a row naming the use.
        fit = _table_row_fit(
            request,
            [chunk for _, chunk in ranked if marker in chunk.uses],
            glossary=[chunk.chunk_text for _, chunk in ranked if marker not in chunk.uses],
        )
        rows = sorted(
            ((score, chunk) for score, chunk in ranked if marker in chunk.uses and fit(chunk) > (0, 0.0)),
            key=lambda item: fit(item[1]),
            reverse=True,  # stable: ties keep rank order
        )
        own = sorted(
            (item for item in ranked if marker in item[1].uses and _code_matches(request.district_code, item[1].districts)),
            # The lists it takes in carry its code too, and Hanover's M-1 takes in enough of
            # them to crowd out its own (#376): the list titled for the district comes first.
            key=lambda item: (_fold(request.district_code or "") in _title_districts(item[1]), item[0]),
            reverse=True,
        )
        # York's use table has no column for Yorktown village (YVA), whose uses are a prose
        # list of their own: a row there says nothing about the parcel (#327). Nor does the
        # buffer table in the B-1 list that Hanover's M-1 takes in (#376).
        titled = [item for item in own if _fold(request.district_code or "") in _title_districts(item[1])] or own
        if titled and not any(fit(chunk)[0] for _, chunk in rows) and not {c.chunk_id for _, c in titled} & {c.chunk_id for _, c in rows}:
            rows = []
        if rows:
            # The row's P/PC/SE mean nothing without the table's key ("P = permitted"),
            # which sits in its own chunk -- bring each reserved row's key along.
            sections = {chunk.section_ref for _, chunk in rows[:reserve]}
            keys = [
                (score, chunk)
                for score, chunk in ranked
                if marker in chunk.uses and chunk.section_ref in sections and _TABLE_KEY_PATTERN.search(chunk.chunk_text)
            ]
            existing = {chunk.chunk_id for _, chunk in top}
            augmented = list(top)
            kinds = _manufacturing_rows(request, own)
            for item in [*rows[:reserve], *keys, *kinds]:
                if item[1].chunk_id not in existing:
                    augmented.append(item)
                    existing.add(item[1].chunk_id)
            by_kind = {chunk.chunk_id for _, chunk in kinds}
            return [
                (score, chunk.model_copy(update={"metadata": {**chunk.metadata, "manufacturing_by_kind": True}}))
                if chunk.chunk_id in by_kind else (score, chunk)
                for score, chunk in augmented
            ]
        # No table: each district lists its uses as prose, and the lists differ by a few
        # words. Vector search returned Stafford's B-1 and SC lists for a B-2 parcel, and
        # any list counted as present, so the model never saw B-2's. A use missing from a
        # list is evidence too, so bring the whole of the parcel's own (5 chunks covers
        # every Stafford district; a longer one keeps its best-ranked 5).
        existing = {chunk.chunk_id for _, chunk in top}
        picked = [*own[:5], *_lines_naming_the_use(request, own[5:]), *_incorporating_lists(request, own[5:])]
        for item in picked:
            if item[1].chunk_id not in existing:
                top = [*top, item]
                existing.add(item[1].chunk_id)
    present = sum(1 for _, chunk in top if marker in chunk.uses)
    need = reserve - present
    if need <= 0:
        return top
    existing = {chunk.chunk_id for _, chunk in top}
    augmented = list(top)
    for score, chunk in ranked:
        if need <= 0:
            break
        if marker not in chunk.uses or chunk.chunk_id in existing:
            continue
        augmented.append((score, chunk))
        existing.add(chunk.chunk_id)
        need -= 1
    return augmented


_MANUFACTURING = re.compile(r"\bmanufactur(?!ed\b)", re.IGNORECASE)
_GENERAL_MANUFACTURING = re.compile(
    r"(?:(?:light|medium|heavy|general|limited|custom|industrial)\W+(?:and |or )?)*manufacturing\b(?:\W+(?:light|medium|heavy|general|limited|custom)\b.*)?",
    re.IGNORECASE,
)


def _manufacturing_rows(
    request: "RetrievalProviderRequest", own: list[tuple[float, "SourceChunk"]], limit: int = 4
) -> list[tuple[float, "SourceChunk"]]:
    """The parts of the district's own use table that allow manufacturing kind by kind.

    Lynchburg's I-2 has no "manufacturing" row, only ten kinds of it over four parts of its
    table. Shown one or two of them, the model called a factory an unlisted use (#539).
    ponytail: manufacturing only; the other broad words (retail, office) have rows of their own.
    """
    if not _MANUFACTURING.search(request.project_description):
        return []
    found: dict[str, int] = {}
    named = 0
    for _, chunk in own:
        rows = [line for line in chunk.chunk_text.splitlines() if "|" in line and _MANUFACTURING.search(line)]
        if not rows or _fold(request.district_code or "") not in _title_districts(chunk):
            continue
        names = [cells[0].strip() for row in rows if (cells := _row_cells(row))]
        if any(_GENERAL_MANUFACTURING.fullmatch(name) for name in names):
            return []  # the table has a row for it
        named += sum(bool(_MANUFACTURING.search(name)) for name in names)
        found[chunk.chunk_id] = sum(len(_MANUFACTURING.findall(row)) for row in rows)
    kinds = sorted((i for i in own if i[1].chunk_id in found), key=lambda i: found[i[1].chunk_id], reverse=True)
    # B-5 rents out "equipment for uses such as manufacturing" and makes nothing.
    return kinds[:limit] if named > 1 else []


def _ensure_special_district_rules(
    top: list[tuple[float, "SourceChunk"]], store: Any, request: "RetrievalProviderRequest", code: str | None
) -> list[tuple[float, "SourceChunk"]]:
    """Add the rules of the special district the parcel is in ("C5-3 in the Special Midtown District").

    Its sections carry only such codes, never the district family, so a search returns
    them for no parcel: not for one outside the district, nor, without this, for one inside.
    """
    if not code or " in the " not in code:
        return top
    rules = store.list_source_chunks_filtered(jurisdiction_id=request.jurisdiction_id, use_tag="use_standards")
    own = [(3.0, chunk) for chunk in rules if _code_matches(code, chunk.districts)]
    # A handful always fits, and "community facility use" shares no word with "child care center".
    return [*top, *(own if len(own) <= 5 else _lines_naming_the_use(request, own))]


def _lines_naming_the_use(
    request: "RetrievalProviderRequest", own: list[tuple[float, "SourceChunk"]], limit: int = 2
) -> list[tuple[float, "SourceChunk"]]:
    """The prose lists whose lines best name the project's use, past the best-ranked five.

    Ranking compares whole words, so "Hotels, motels" in a long B-4 list scored nothing
    for a "hotel" and the line that allows it was cut. Rarer words weigh more.
    """
    wanted = _project_words(request)
    lines = {c.chunk_id: [wanted & {_stem(t) for t in _tokens(x)} for x in c.chunk_text.splitlines()] for _, c in own}
    df = Counter(word for shared in lines.values() for word in set().union(*shared))
    fit = {cid: max((sum(1 / df[w] for w in shared) for shared in found), default=0.0) for cid, found in lines.items()}
    picked = sorted((item for item in own if fit[item[1].chunk_id] > 0), key=lambda i: fit[i[1].chunk_id], reverse=True)[:limit]
    # New York's bare "Warehouses" lost to its long lines of conditions (#466), so add the lines
    # that come closest to naming the use, with or without what follows the name. Two, because a
    # shop with apartments above is two uses.
    for word in wanted & _ORDINANCE_NAMES.keys():
        wanted = wanted | _ORDINANCE_NAMES[word]
    names = {
        c.chunk_id: max(
            _label_score(wanted, {_stem(t) for t in _tokens(x)}, df)
            for line in _TITLE_PREFIX_PATTERN.sub("", c.chunk_text).splitlines() or [""]
            for x in (line, re.split(r" - | \(", line)[0])
        )
        for _, c in own
    }
    closest = sorted((item for item in own if names[item[1].chunk_id] > 0), key=lambda i: names[i[1].chunk_id], reverse=True)
    picked += [item for item in closest[:2] if item not in picked]
    return picked


# "All uses permitted in the R-3 Medium Density Residential District", or "Principal uses
# permitted in the M-1R district are the same as for the M-1 district" (#336), or "Any
# principal use permitted in the R-1A district" (#348)
_INCORPORATES_PATTERN = re.compile(
    r"\ball (?:uses|special exceptions?(?: uses)?) permitted in\b"
    r"|\bany (?:(?:principal|conditional) )?use permitted (?:and as regulated )?in\b"
    r"|\buses\b[^.\n]*\bthe same as (?:for|in) [^.\n]*\bdistrict",
    re.IGNORECASE,
)


def _incorporating_lists(
    request: "RetrievalProviderRequest", own: list[tuple[float, "SourceChunk"]], limit: int = 2
) -> list[tuple[float, "SourceChunk"]]:
    """The parcel's own lists that take in another district's.

    Without that sentence, R-3's list looks like another district's rules to an R-4
    parcel. "Own" means the heading or the list names the district: the lists it takes in
    carry its code too, but do not name it.
    """
    code = _fold(request.district_code or "")
    return [
        item
        for item in own
        if code in {_fold(word) for word in f"{item[1].title} {item[1].chunk_text}".split()}
        and _INCORPORATES_PATTERN.search(item[1].chunk_text)
    ][:limit]


# What ordinances call these: "Two-family and multi-family dwellings".
_ORDINANCE_NAMES = {"apartment": {"multi", "multiple", "family", "multifamily", "dwelling"}, "duplex": {"two", "family", "dwelling"}}


def _title_districts(chunk: "SourceChunk") -> set[str]:
    return {_fold(word) for word in chunk.title.split()} & {_fold(code) for code in chunk.districts}


def _title_names_district(chunk: "SourceChunk") -> bool:
    return bool(_title_districts(chunk))


def _ensure_use_named_elsewhere(
    top: list[tuple[float, "SourceChunk"]],
    lists: list["SourceChunk"],
    request: "RetrievalProviderRequest",
    limit: int = 2,
) -> list[tuple[float, "SourceChunk"]]:
    """Add the other districts' lists that name the use when the parcel's own lists don't.

    A use no excerpt names is ``unknown``, never ``restricted``. Where each district
    lists its uses as prose, a Spotsylvania C-3 parcel saw only commercial lists, so
    apartments looked unlisted though the ordinance permits them elsewhere (#315). A
    use no district names adds nothing that names it, so it stays ``unknown``. Danville
    titles every list "B. - Permitted Uses.", and one of those could pass for the
    parcel's own, so a list is only added when its title names its district.

    Each is marked ``other_district_list``, so the analysis can say whose list it is:
    shown TW-C's auto repair line, the model still called the use unlisted (#324).
    """
    own = {c.chunk_id for c in lists if _code_matches(request.district_code, c.districts)}
    if not own:
        return top
    # Germantown runs a whole list into one sentence: "...; multifamily dwellings; ..." (#383).
    lines = {
        c.chunk_id: [{_stem(t) for t in _tokens(x)} for x in re.split(r"[\n;]", _TITLE_PREFIX_PATTERN.sub("", c.chunk_text))]
        for c in lists
    }
    wanted = _project_words(request)
    for word in wanted & _ORDINANCE_NAMES.keys():
        # "30 rental units" is not SC-1's "rental and leasing services" (#383).
        wanted = (wanted - {"rental"}) | _ORDINANCE_NAMES[word]
    if "motor" in wanted:
        wanted = wanted | {"auto", "automobile"}  # Richmond: "Auto, truck, ... service, storage and general repair" (#548)
    df = Counter(word for found in lines.values() for line in found for word in wanted & line)
    # The line must add a word the parcel's lists never use, and fit better than their best:
    # B-5's "Hotels, motels, and extended stay facilities" already answers a hotel, however
    # neatly B-2 says "Hotels".
    missing = wanted.difference(*(line for cid in own for line in lines[cid]))
    covered = max((_label_score(wanted, line, df) for cid in own for line in lines[cid]), default=0.0)

    def fit(chunk: "SourceChunk") -> float:
        return max((_label_score(wanted, line, df) for line in lines[chunk.chunk_id] if missing & line), default=0.0)

    def names_the_use(chunk: "SourceChunk") -> bool:
        """One shared word proves little ("diesel engines" for a data center with diesel generators),
        unless it is the whole name: "Hotels", "Dwelling, single-family" (#548)."""
        asked = wanted | {"multi", "multiple"} if wanted & {"multi", "multiple"} else wanted
        for line in re.split(r"[\n;]", _TITLE_PREFIX_PATTERN.sub("", chunk.chunk_text)):
            line = re.sub(r"^\W*(?:\d[\w.-]*|[a-z]{1,2})[.)]?\s+(?=\S)", "", line)  # "3. Funeral homes", "6.1B-2-1.34 Restaurant"
            found = asked & {_stem(t) for t in _tokens(line)}
            if not missing & found:
                continue
            if len(found - _NOT_A_USE - {"two"}) > 1 or ("family" in found and found & {"single", "two", "multi", "multiple"}):
                return True
            for name in re.split(r"[,/:|]|\band\b|\bor\b", re.sub(r"\([^)]*\)", "", line)):
                words = {_stem(t) for t in _tokens(name)}
                if words <= asked and words - _NOT_A_USE - {"two"}:
                    return True
        return False

    best: dict[str, "SourceChunk"] = {}  # one chunk per section, so two districts' lists
    for chunk in sorted((c for c in lists if _title_names_district(c) and fit(c) > covered), key=fit, reverse=True):
        best.setdefault(chunk.section_ref or chunk.chunk_id, chunk)
    picked = {
        c.chunk_id: c.model_copy(update={"metadata": {**c.metadata, "other_district_list": True, "names_use": names_the_use(c)}})
        for c in list(best.values())[:limit]
    }
    existing = {chunk.chunk_id for _, chunk in top}
    return [
        *((score, picked.get(chunk.chunk_id, chunk)) for score, chunk in top),
        *((0.0, chunk) for cid, chunk in picked.items() if cid not in existing),
    ]


# Alone, these name no use: "Services, general", "Business/trade schools".
_NOT_A_USE = frozenset(
    "accessory building business commercial community custom detached facility family general home indoor industrial large "
    "limited live major minor multi outdoor personal private professional public residential retail sale service single small use".split()
)


# "All B-1 general business district uses in sections 90-392 and 90-393", "Any B-2 or B-3 use"
_REFERS_TO_A_LIST = re.compile(
    r"^(?=.*\b(?:[Aa]ll|[Aa]ny|same)\b)(?=.*\buses?\b)(?=.*(?:\b[Dd]istricts?\b|\b[A-Z]{1,3}-\d))", re.MULTILINE
)


# "Distribution Facilities - Uses engaged in the commercial storage and distribution of goods."
_DESCRIBED_USE = re.compile(r"^([^\n|:;.]{3,80}?) - [A-Z][^\n]{40,}$", re.MULTILINE)


_EXCLUDES = re.compile(r"\b(?:other than|except(?:ing)?|excluding|but not)\b([^.]*)")
# "Auto, truck, ... sales" and "Dwellings, both detached and attached" don't say which use.
_VEHICLE_WORDS = {"automobile", "car", "motor", "truck", "vehicle"}
_TOO_GENERAL_ALONE = _NOT_A_USE | _VEHICLE_WORDS | {"dwelling", "unit"}


def _note_lines_naming_the_use(
    top: list[tuple[float, "SourceChunk"]],
    lists: list["SourceChunk"],
    request: "RetrievalProviderRequest",
) -> list[tuple[float, "SourceChunk"]]:
    """Record which retrieved lines name the use outright, so the analysis can point at them (#457).

    The model misreads long lists: it overlooked "Restaurant, general" in Isle of Wight's VC
    list 12 times in 12, and read another district's hotel line as Herndon CO's 15 in 20.
    ``lines_naming_use`` marks the parcel's own list, if only one uses the word. ``named_only_here`` marks another
    district's, only when no line of the parcel's lists names the use, shares those words, or
    takes in other lists by reference.
    """
    own = [c for c in lists if _code_matches(request.district_code, c.districts)]
    if not own:
        return top
    wanted = _project_words(request)
    for word in wanted & _ORDINANCE_NAMES.keys():
        wanted = (wanted - {"rental"}) | _ORDINANCE_NAMES[word]

    def stems(text: str) -> set[str]:
        return {"facility" if t == "facilities" else _stem(t) for t in _tokens(text)}

    def naming(chunk: "SourceChunk") -> dict[str, set[str]]:
        """Lines with a name made only of project words ("Hotel" in "Hotel, Motel, Inn") -> those words."""
        found: dict[str, set[str]] = {}
        for line in re.split(r"[\n;]", _TITLE_PREFIX_PATTERN.sub("", chunk.chunk_text)):
            line = _DESCRIBED_USE.sub(r"\1", line.strip())
            long = len(line) > 120
            # A heading ends in a colon, and a long sentence is a standard, not a name.
            if not line or (line.endswith(":") and not long):
                continue
            names = re.split(r"[,/]|\band\b|\bor\b", re.sub(r"\([^)]*\)", "", line))
            if long:
                # Unless it starts with the name: "Restaurants, tearooms, ... Such establishments may ..." (#552).
                left_out = _EXCLUDES.search(line)
                if left_out and stems(left_out[1]) & wanted:
                    continue  # "Dwelling units, other than ... a two-family dwelling"
                name, cells = re.split(r"[,(|]", line)[0], [cell for cell in line.split("|") if cell.strip()]
                names = [] if stems(name) <= _TOO_GENERAL_ALONE else [name]
                # A table row ends in the status: "Restaurants, cafeterias | 2510 | ... | C |".
                line = f"{line[:100].rsplit(' ', 1)[0]} ..." + (f" | {cells[-1].strip()[:40]}" if len(cells) > 1 else "")
            for name in names:
                words = stems(name)
                # "Automobile, truck, trailer ... assembly" is no repair shop, but "Car or Truck Wash" is a car wash (#556).
                if words <= _VEHICLE_WORDS and not stems(line) & wanted - _VEHICLE_WORDS:
                    continue
                if words and words <= wanted and words - _NOT_A_USE:
                    found[line] = found.get(line, set()) | words
                # One phrase, not two words: "Multiple Dwelling Units" is no single-family house (#463).
                elif words == {"single", "dwelling", "unit"} and {"single", "family"} <= wanted:
                    found[line] = found.get(line, set()) | {"single dwelling"}
                # Each word alone is too general, but together they name apartments (#471).
                elif words == {"multi", "family"} and words <= wanted:
                    found[line] = found.get(line, set()) | {"multi-family"}
        return found

    own_ids = {c.chunk_id for c in own}
    own_words = set().union(*(stems(_TITLE_PREFIX_PATTERN.sub("", c.chunk_text)) for c in own))
    own_covers_more = any(naming(c) or _REFERS_TO_A_LIST.search(_TITLE_PREFIX_PATTERN.sub("", c.chunk_text)) for c in own)
    # Where a by-right and a conditional list both use the word, the line that decides may be the
    # longer one: James City's "Grocery stores" beside a permit for large buildings. Say nothing.
    named = set().union(*(words for c in own for words in naming(c).values())) - _NOT_A_USE
    one_list = len({
        c.title for c in own
        if named & stems(_TITLE_PREFIX_PATTERN.sub("", c.chunk_text)).union(*naming(c).values())
    }) == 1

    def described(chunk: "SourceChunk") -> list[str]:
        """Whole names of uses the code describes. Such a name sits on one list, whatever words others share (#463)."""
        names = _DESCRIBED_USE.findall(_TITLE_PREFIX_PATTERN.sub("", chunk.chunk_text))
        return [n for n in names if (words := stems(n)) <= wanted and words - _NOT_A_USE]

    one_described = len({c.title for c in own if described(c)}) == 1
    marked = []
    for score, chunk in top:
        mark: dict[str, object] = {}
        if chunk.chunk_id in own_ids and one_described:
            if names := described(chunk):
                mark = {"lines_naming_use": names[:3]}
        elif chunk.chunk_id in own_ids and one_list:
            if found := naming(chunk):
                mark = {"lines_naming_use": list(found)[:3]}
        elif chunk.metadata.get("other_district_list") and not own_covers_more:
            for line, words in naming(chunk).items():
                if not (words - _NOT_A_USE) & own_words:
                    mark = {"named_only_here": {"words": sorted(words - _NOT_A_USE), "line": line}}
                    break
        marked.append((score, chunk.model_copy(update={"metadata": {**chunk.metadata, **mark}}) if mark else chunk))
    if any(chunk.metadata.get("lines_naming_use") for _, chunk in marked):
        # The parcel's own list decides, so other districts' lists only mislead: seven "permitted
        # as-of-right" lists beside C3A's ban made clothing stores allowed there 4 times in 6 (#466).
        # A list the parcel's own takes in carries the parcel's code, so it stays.
        others = {c.chunk_id for c in lists if c.chunk_id not in own_ids and _title_names_district(c)}
        marked = [item for item in marked if item[1].chunk_id not in others]
    return marked


# "Principal and conditional uses in the VC District", "All uses permitted in the R-1 District"
# but not "Accessory uses ... the same as for the M-1 district" or "Uses prohibited in ...".
_TAKES_IN_PATTERN = re.compile(r"^(?!.*\b(?:accessory uses|prohibited)\b).*\buses?\b[^.;]*\b(?:in|for)\b[^;]*\bdistricts?\b", re.IGNORECASE)


_PERMIT_WORDS = re.compile(r"\b(?:conditional|special exceptions?)\b", re.IGNORECASE)
_ACCESSORY_HEADING = re.compile(r"(?:[\dIVX.]+\s+)?accessory (?:uses|activities)\b", re.IGNORECASE)


def _mark_accessory_rows(
    top: list[tuple[float, "SourceChunk"]],
    chunks: list["SourceChunk"],
) -> list[tuple[float, "SourceChunk"]]:
    """Mark a table chunk whose first rows fall under an accessory heading left in an earlier chunk.

    Mt. Juliet's "Residential occupancy | C" is one unit for an employee; cut off from
    "Accessory uses and activities", it made a 40-unit building conditional (#385).
    """
    opening: dict[str, str] = {}
    source, index, heading = None, 0, ""
    for chunk in sorted({c.chunk_id: c for c in chunks if "principal_uses" in c.uses}.values(), key=lambda c: (c.source_id, c.chunk_index)):
        if (chunk.source_id, chunk.chunk_index) != (source, index + 1):
            heading = ""
        source, index = chunk.source_id, chunk.chunk_index
        if heading:
            opening[chunk.chunk_id] = heading
        for line in _TITLE_PREFIX_PATTERN.sub("", chunk.chunk_text).splitlines():
            cells = [cell.strip() for cell in _row_cells(line) if cell.strip()]
            if "|" not in line:
                heading = ""  # the table is over
            elif len(cells) == 1:
                heading = cells[0] if _ACCESSORY_HEADING.match(cells[0]) else ""
    return [
        (score, chunk.model_copy(update={"metadata": {**chunk.metadata, "accessory_rows": opening[chunk.chunk_id]}}))
        if chunk.chunk_id in opening else (score, chunk)
        for score, chunk in top
    ]


_DISTRICT_GROUP_PATTERN = re.compile(r"\bany [A-Z]\w* \(([A-Z])\) district\b")
_BY_RIGHT_WORDS = re.compile(r"\b(?:principal|permitted (?:or|and) conditional)\b", re.IGNORECASE)


def _mark_lists_taken_in(
    top: list[tuple[float, "SourceChunk"]],
    lists: list["SourceChunk"],
    request: "RetrievalProviderRequest",
) -> list[tuple[float, "SourceChunk"]]:
    """Mark another district's list that the parcel's own list takes in, with the sentence.

    Culpeper County's CS list opens "Principal and conditional uses in the VC District" and
    VC's names restaurants. The model saw both and still called a CS restaurant restricted
    (#374). The pack tags such a list with the code of each district that takes it in; the
    sentence must be found too, in the parcel's list or in one it takes in (LI -> CS -> VC).
    """
    code = _fold(request.district_code or "")
    # A use table answers with its own column, so its cross-references need no label.
    if not code or any(_column_fit(chunk, request.district_code) for chunk in lists):
        return top
    applies = [c for c in lists if _code_matches(request.district_code, c.districts)]
    named = {c.chunk_id: _title_districts(c) for c in applies}
    codes = set().union(*named.values())

    def by_permit_list(chunk: "SourceChunk") -> bool:
        return bool(_PERMIT_WORDS.search(chunk.title))

    def trails(kind: str) -> dict[str, list[str]]:
        """District -> the sentences leading from the parcel's list to that district's.

        ``by right`` follows by-right lists only, ``by permit`` every sentence. ``demoted`` is
        for a by-right list reached through a conditional one: Hanover County's OS allows "Any
        B-2 or B-3 use" as a conditional use, so B-2's by-right list applies there by permit.
        """
        reached: dict[str, list[str]] = {code: []}
        while True:
            found: dict[str, list[str]] = {}
            for chunk in applies:
                via = min(named[chunk.chunk_id] & reached.keys(), default=None)
                if via is None:
                    continue
                if kind == "by right" and by_permit_list(chunk):
                    continue
                for line in _TITLE_PREFIX_PATTERN.sub("", chunk.chunk_text).splitlines():
                    # "Any conditional use permitted in R-1A" says nothing about R-1A's by-right list.
                    only_conditional = _PERMIT_WORDS.search(line) and not _BY_RIGHT_WORDS.search(line)
                    if not _TAKES_IN_PATTERN.search(line) or (only_conditional and kind != "by permit"):
                        continue
                    sentence = line.strip()
                    if kind == "demoted" and by_permit_list(chunk):
                        sentence = f"As conditional uses only: {sentence}"
                    # Campbell County's I-G takes in "any Business (B) district": every B- code.
                    groups = tuple(_fold(letter) for letter in _DISTRICT_GROUP_PATTERN.findall(line))
                    named_here = {_fold(word) for word in line.split()} | {c for c in codes if c.startswith(groups)}
                    for other in (codes & named_here) - reached.keys():
                        trail = found.setdefault(other, list(reached[via]))
                        if sentence not in trail:
                            trail.append(sentence)
            if not found:
                return reached
            reached.update(found)

    by_right, by_permit = trails("by right"), trails("by permit")
    by_right = {**trails("demoted"), **by_right}

    def mark(chunk: "SourceChunk") -> "SourceChunk":
        names = named.get(chunk.chunk_id, set())
        reached = by_permit if by_permit_list(chunk) else by_right
        sentences = next((reached[n] for n in sorted(names) if n in reached), [])
        if code in names or not sentences:
            return chunk
        return chunk.model_copy(update={"metadata": {**chunk.metadata, "taken_in_by": " / ".join(sentences)}})

    return [(score, mark(chunk)) for score, chunk in top]


def _ensure_dimensional_rows(
    top: list[tuple[float, "SourceChunk"]],
    ranked: list[tuple[float, "SourceChunk"]],
    request: "RetrievalProviderRequest",
    *,
    reserve: int = 2,
) -> list[tuple[float, "SourceChunk"]]:
    """Guarantee number-bearing chunk(s) survive for a dimensional question.

    For a bulk/area/setback question (minimum lot area, front yard setback, max
    height, ...) the target district section emits several sibling chunks that
    share one section_ref. The chunk holding the literal measurement sentence
    ("Minimum lot area. 20,000 square feet.") often scores just below its
    siblings and is evicted by the per-section diversify cap, so the
    number-bearing text never reaches the model and it honestly abstains. The
    right *section* is retrieved; only the right *sentence* is dropped.

    Only acts when the request expresses dimensional intent (so use-permissibility
    queries are unaffected). A district section carries many number-bearing
    siblings (lot width, setbacks, height, coverage, ...), so simply reserving the
    top-ranked number-bearing chunks tends to pull a *different* measurement than
    the one asked about; the chunk holding the requested metric (e.g. the "lot
    area" sentence) often ranks several places lower. So reservation runs in two
    passes:

      1. Targeted: reserve number-bearing chunks that also mention the specific
         metric phrase from the question (lot area, setback, height, ...), so the
         requested measurement wins its slot over unrelated dimensions.
      2. Fallback: if budget remains, reserve any remaining number-bearing chunk.

    There is no ingestion-level dimensional use marker (unlike ``principal_uses``
    for the permitted-use table), so a chunk's measurement is detected with a tight
    number+unit content regex. Generic across jurisdictions — no
    city/section/Montgomery hard-coding.
    """
    if not _DIMENSIONAL_INTENT_PATTERN.search(request.query):
        return top
    # The specific metric phrase(s) the question is about, e.g. {"lot area"}.
    # Built from the narrow METRIC vocabulary only — these are the phrases that
    # actually appear in ordinance chunk text, so pass-1 targeting can match them.
    # Plain-English gate phrasings ("how tall") are intentionally excluded here:
    # they never appear in code text, so they fall through to the pass-2 fallback.
    target_phrases = {m.group(0).lower() for m in _DIMENSIONAL_METRIC_PATTERN.finditer(request.query)}

    existing = {chunk.chunk_id for _, chunk in top}
    augmented = list(top)
    need = reserve

    def _reserve(require_target_phrase: bool) -> None:
        nonlocal need
        for score, chunk in ranked:
            if need <= 0:
                break
            if chunk.chunk_id in existing:
                continue
            text = chunk.chunk_text or ""
            if not _DIMENSIONAL_VALUE_PATTERN.search(text):
                continue
            if require_target_phrase and target_phrases:
                lowered = text.lower()
                if not any(phrase in lowered for phrase in target_phrases):
                    continue
            augmented.append((score, chunk))
            existing.add(chunk.chunk_id)
            need -= 1

    _reserve(require_target_phrase=True)
    _reserve(require_target_phrase=False)
    return augmented


def _diversify_ranked(
    ranked: list[tuple[float, "SourceChunk"]],
    *,
    top_n: int = 8,
    max_per_section: int = 2,
) -> list[tuple[float, "SourceChunk"]]:
    """Return up to top_n chunks, capping at max_per_section per section_ref.

    Prevents a single high-scoring chapter from crowding out procedural or
    classification chapters that are needed for conditional/restricted decisions.
    Chunks without a section_ref are each counted as their own group so they
    are never unfairly penalised.
    """
    section_counts: dict[str, int] = {}
    result: list[tuple[float, "SourceChunk"]] = []
    for score, chunk in ranked:
        key = chunk.section_ref or chunk.chunk_id
        if section_counts.get(key, 0) < max_per_section:
            result.append((score, chunk))
            section_counts[key] = section_counts.get(key, 0) + 1
        if len(result) >= top_n:
            break
    return result


def _tokens(text: str) -> set[str]:
    return set(TOKEN_PATTERN.findall(text.lower()))


def _column_fit(chunk: SourceChunk, code: str | None) -> int:
    """2 when a cell of the chunk is the parcel's district, 1 when it is its parent."""
    if not code:
        return 0
    cells = {_fold(cell) for cell in re.split(r"[|\n]", chunk.chunk_text)}
    return next((2 - i for i, name in enumerate(column_names(code)) if name in cells), 0)


# A use table's key: "P = permitted", "P—Permitted", '"P" indicates that a use is permitted'.
_TABLE_KEY_PATTERN = re.compile(
    r"(?<![A-Za-z])[\"“”]?P[\"“”]?\s*(?:=|—|–|:|\||indicates)\s*(?:that\s+)?(?:a\s+use\s+is\s+)?permitted"
    # On a line of its own (Mt. Juliet, #385); Charlottesville repeats its key inside every page's rows.
    r"|^(?:\[[^\]]*\]\s*)?P\s*=\s*Use\s+permitted"
    r"|■\s*Permitted",  # Germantown's SmartCode table (#383)
    re.IGNORECASE | re.MULTILINE,
)


# Ordinances list the activity, projects name the building. Only these: folding every
# "-ing" would make parking a park and housing a house. "Theatre" is only a spelling.
_ACTIVITY_WORDS = {"warehousing": "warehouse", "wholesaling": "wholesale", "theatre": "theater", "theatres": "theater"}
# Henrico County has an "Automotive repair" row and an "Auto detailing" one (#556).
_ACTIVITY_WORDS |= dict.fromkeys(("auto", "autos", "automotive"), "automobile")

# What tables call an everyday business none of their rows names: Fauquier County's bank is
# a "Financial institution" and its hair salon a "Barber/beauty shop". Collierville lists the
# people: "Dentists", "Veterinarians" (#428).
_EVERYDAY_NAMES = {
    "bank": {"financial", "institution"},
    "salon": {"barber", "beauty"},
    "dental": {"dentist"},
    "veterinary": {"veterinarian"},
}


def _stem(token: str) -> str:
    if token in _ACTIVITY_WORDS:
        return _ACTIVITY_WORDS[token]
    if token.endswith(("ches", "shes", "sses", "xes")):
        return token[:-2]
    return token[:-1] if token.endswith("s") and not token.endswith("ss") else token


# "[Sec. 23-6.19.2 - Permitted uses. - C-3 DISTRICT] " ahead of each chunk's own text.
_TITLE_PREFIX_PATTERN = re.compile(r"^\[[^\]]*\]\s*")


def _project_words(request: RetrievalProviderRequest) -> set[str]:
    # "10 employees" in "a new building" is not a "Residence for Manager or Employee" or
    # "New Vehicle Storage". "two" and "room" stay: labels say "Two-Family", "guest rooms".
    # "two employees" is no "Two-family dwelling" either (#548).
    text = re.sub(r"(?i)\btwo (?=employees)", "", request.project_description)
    words = {_stem(t) for t in _tokens(text) if len(t) >= 3 and not t[0].isdigit()}
    return words - (_LOGISTICS_WORDS - {"two", "room"})


def _label_score(wanted: set[str], label: set[str], df: Counter[str]) -> float:
    """Project words the label shares, rarer ones weighing more, times sqrt(the share of it they cover)."""
    shared = wanted & label
    words = shared | {w for w in label if len(w) >= 3 and not w[0].isdigit()}
    return sum(1 / math.sqrt(max(df[w], 1)) for w in shared) * math.sqrt(len(shared) / max(len(words), 1))


# A numbered use definition: "1. General Medical" on its own line, then its prose.
_DEFINITION_PATTERN = re.compile(r"^\s*\d+\.\s+([A-Z][^\n.]{2,60})\n((?:(?!\s*\d+\.\s+[A-Z]).*(?:\n|$))+)", re.MULTILINE)


# "Activity type—Child care facilities.", then its intent and use listing (Mt. Juliet, #385).
_ACTIVITY_PATTERN = re.compile(r"Activity type\s*[—–-]\s*([^\n.]{3,80})")

_OUTLINE_CELL = re.compile(r"[>\s]*(?:\w{1,4}\.)?\s*")


def _row_cells(line: str) -> list[str]:
    """A row's cells from its name on: Mt. Juliet's "| | 2. | Churches |" starts with an outline number."""
    return list(dropwhile(_OUTLINE_CELL.fullmatch, line.strip().strip("|").split("|")))


def _table_row_fit(request: RetrievalProviderRequest, chunks: list[SourceChunk], glossary: list[str] = ()):
    """(how well a column fits the parcel's district, how well its best row label names the use).

    A row's label is its first two cells; it scores the project words it shares,
    each weighted 1/sqrt(rows among ``chunks`` carrying it), so "Retail Sales, General"
    beats "Garden Center" for a general retail store in a shopping center -- times
    sqrt(the share of the label they cover), so "Office" beats it for a general
    professional office. Labels
    only: the header seeded onto every chunk would otherwise match everywhere.

    A table names categories, not businesses: Charlottesville has no "restaurant"
    or "clinic" row, only "General food and beverage" and "General medical". The
    ordinance's own definitions bridge that ("General Medical ... examples include
    medical office or clinic"), so a project word no row label uses pulls in the
    name of the ``glossary`` definition that mentions it -- if at most three do,
    which keeps common words like "employees" from dragging in unrelated uses.
    """
    wanted = _project_words(request)
    # Rarity counts within the tables covering this district: Chattanooga's eight
    # tables each have a "Hotel" row, which made "hotel" rank below "lot".
    chunks = [chunk for chunk in chunks if _column_fit(chunk, request.district_code)] or chunks

    def labels(chunk: SourceChunk) -> list[set[str]]:
        lines = (_row_cells(line) for line in chunk.chunk_text.splitlines() if line.count("|") >= 2)
        return [{_stem(t) for t in _tokens(" ".join(cells[:2]))} for cells in lines]

    # Hampton's "vehicle repair, light" beside its "auto detailing"; not Norfolk's "Automobile repair" (#556).
    if "automobile" in wanted and not any({"automobile"} < wanted & label for chunk in chunks for label in labels(chunk)):
        wanted |= {"vehicle"}
    unlabelled = wanted - {word for chunk in chunks for label in labels(chunk) for word in label}
    definitions = [
        ({_stem(t) for t in _tokens(term) if len(t) >= 3}, {_stem(t) for t in _tokens(body)})
        for text in glossary
        for term, body in _DEFINITION_PATTERN.findall(text)
        # Rules for districts, not a defined use: Fauquier County's "5. All Commercial and
        # Industrial 1 Districts:" made a junkyard an industrial use.
        if not term.rstrip().lower().endswith("districts:")
    ]
    for word in unlabelled:
        wanted |= _EVERYDAY_NAMES.get(word, set())
        terms = [term for term, body in definitions if word in body]
        if 0 < len(terms) <= 3:
            wanted |= set().union(*terms)

    df = Counter(word for chunk in chunks for label in labels(chunk) for word in wanted & label)

    def fit(chunk: SourceChunk) -> tuple[int, float]:
        rows = labels(chunk)
        if not rows:
            return (0, 0.0)
        return (_column_fit(chunk, request.district_code), max(_label_score(wanted, label, df) for label in rows))

    return fit


# "Hotel. A commercial facility ..." or "Dwelling, multifamily [means] a building ..." (Mt. Juliet,
# #385) -- a definition run in on its own line.
_RUN_IN_DEFINITION_PATTERN = re.compile(r"^([A-Z][^\n.:\[]{2,70})(?:[.:]|\s\[means\])\s+(\S[^\n]{20,})", re.MULTILINE)


# How a project runs, not what it is. Left in, "2,000 square feet" made a clothing
# store a micro-distillery (defined by its square footage) and "open 11am" a park.
_LOGISTICS_WORDS = frozenset(
    "and are build building built construction convert converted daily day employee existing feet foot for from "
    "hour house interior into lot new only open part per renovation room seat site space square staff the two "
    "use vacant week weekday weekend with within".split()
)


def _ensure_defined_use_row(
    top: list[tuple[float, "SourceChunk"]],
    ranked: list[tuple[float, "SourceChunk"]],
    definitions: list["SourceChunk"],
    request: "RetrievalProviderRequest",
) -> list[tuple[float, "SourceChunk"]]:
    """Add the use-table rows named by the definitions that best describe the project.

    Knoxville's table has no "restaurant" row and ten of its definitions mention
    restaurants (airports and museums have them), so neither the row labels nor
    ``_table_row_fit``'s at-most-three bridge finds "Eating and Drinking
    Establishment". Definitions whose term names a row are scored on the project
    words they share, weighted by rarity and by how much of the definition they
    are. ``definitions`` are the chunks tagged ``use_definitions``; a pack without
    the tag is unaffected, and rows already reserved are never displaced.
    """
    tables = [(score, chunk) for score, chunk in ranked if "principal_uses" in chunk.uses]
    # Chattanooga has eight use tables; a row of one without this district's column misleads.
    tables = [item for item in tables if _column_fit(item[1], request.district_code)] or tables

    def words(text: str) -> Counter[str]:
        return Counter(_stem(t) for t in TOKEN_PATTERN.findall(text.lower()) if len(t) >= 3)

    labels = {
        chunk.chunk_id: [
            set(words("".join(_row_cells(line)[:1])))
            for line in chunk.chunk_text.splitlines()
            if line.count("|") >= 2
        ]
        for _, chunk in tables
    }
    entries: dict[frozenset[str], Counter[str]] = {}
    for chunk in definitions:
        # The title ahead of each chunk hid its first definition (#556).
        text = _TITLE_PREFIX_PATTERN.sub("", chunk.chunk_text)
        for pattern in (_DEFINITION_PATTERN, _RUN_IN_DEFINITION_PATTERN):
            for term, body in pattern.findall(text):
                name = frozenset(words(term))
                if name and any(name <= label for rows in labels.values() for label in rows):
                    entries.setdefault(name, words(f"{term} {body}"))
    # A table can shorten an activity's name ("General retail trade" for "General retail sales
    # and services"), so each pairs with its closest unclaimed row, surest pairs first. Its
    # listing can run past the chunk that names it, so the section is read in order.
    activities: dict[frozenset[str], Counter[str]] = {}
    listings: dict[frozenset[str], list[tuple[str, SourceChunk, str]]] = {}
    leads: set[tuple[frozenset[str], str]] = set()  # each activity with the word its title opens on
    current, title, in_listing = None, "", False
    for chunk in sorted(definitions, key=lambda c: (c.source_id, c.chunk_index)):
        for line in _TITLE_PREFIX_PATTERN.sub("", chunk.chunk_text).splitlines():
            if found := _ACTIVITY_PATTERN.search(line):
                title = found.group(1).strip()
                current, in_listing = frozenset(words(title)) - _LOGISTICS_WORDS, False
                leads.add((current, next(iter(words(title)), "")))
            if current:
                activities.setdefault(current, Counter()).update(words(line))
                # Only the listing is quotable: the intent above it also names what is excluded.
                if in_listing:
                    listings.setdefault(current, []).append((title, chunk, line))
                in_listing = in_listing or line.strip().lower().startswith("use listing")
    named = {frozenset(label) - _LOGISTICS_WORDS: frozenset(label) for rows in labels.values() for label in rows} if activities else {}
    openings = {
        (frozenset(found) - _LOGISTICS_WORDS, next(iter(found), ""))
        for _, chunk in tables for line in chunk.chunk_text.splitlines() if line.count("|") >= 2
        for found in [words("".join(_row_cells(line)[:1]))]
    } if activities else set()
    # "Production for retail sale" shares as much with "General retail sales and services" as
    # "General retail trade" does; the word they open on settles it.
    same_lead = {(a, b) for a, first in leads for b, other in openings if first == other}
    pairs = sorted(
        ((len(a & b) / len(a | b), (a, b) in same_lead, sorted(a), sorted(b)) for a in activities for b in named if a & b),
        reverse=True,
    )
    paired: set[frozenset[str]] = set()
    claimed: set[frozenset[str]] = set()
    for closeness, a, b in ((c, frozenset(a), frozenset(b)) for c, _, a, b in pairs):
        if closeness >= 0.4 and b not in claimed and a not in paired:
            # Over any one-line definition of the same activity, which lists none of its uses.
            entries[named[b]] = activities[a]
            listings[named[b]] = listings.get(a, [])
            paired.add(a)
            claimed.add(b)
    df = Counter(word for body in entries.values() for word in body)
    project = {w for w in words(request.project_description) if w not in _LOGISTICS_WORDS and not w[0].isdigit()}

    def score(name: frozenset[str]) -> float:
        body = entries[name]
        return sum(math.log(len(entries) / df[w]) * body[w] for w in project & set(body)) / math.sqrt(sum(body.values()))

    augmented = list(top)
    existing = {chunk.chunk_id for _, chunk in top}
    # "Sales floor" matched a liquor store, under a retail row that allows it, for a clothing
    # store listed under one that does not: a quoted listing must share more than a shop's words.
    kind = project - set(words("business floor retail sales service shop store"))
    picked: set[str] = set()
    for rank, name in enumerate(sorted(entries, key=score, reverse=True)):
        if score(name) <= 0 or len(picked) == 3:  # Knoxville's animal care is third for a vet clinic (#556)
            break
        rows = [item for item in tables if any(name <= label for label in labels[item[1].chunk_id])]
        row = max(rows, key=lambda item: _column_fit(item[1], request.district_code))
        # Bedford County's two car repair rows share a chunk; shoe repair came third (#556).
        if rank > 1 and row[1].chunk_id in picked:
            continue
        picked.add(row[1].chunk_id)
        if row[1].chunk_id not in existing:
            augmented.append(row)
            existing.add(row[1].chunk_id)
        # The row says "General retail trade"; only the listing says a clothing store is one.
        listed = [(sum(1 / df[w] for w in kind & set(words(line))), item) for item in listings.get(name, []) for line in item[2:]]
        weight, item = max(listed, key=lambda pair: pair[0], default=(0, None))
        if weight > 0 and item:
            title, chunk, line = item
            label = min(
                (
                    _row_cells(line)[0].strip()
                    for line in row[1].chunk_text.splitlines()
                    if line.count("|") >= 2 and name <= set(words("".join(_row_cells(line)[:1])))
                ),
                key=len,
            )
            held = next((c for _, c in augmented if c.chunk_id == chunk.chunk_id), chunk)
            notes = [*held.metadata.get("listed_under", []), [line.strip()[:200], title, label]]
            noted = held.model_copy(update={"metadata": {**held.metadata, "listed_under": notes}})
            augmented = [(s, c) for s, c in augmented if c.chunk_id != chunk.chunk_id] + [(row[0], noted)]
            existing.add(chunk.chunk_id)
    return augmented


def _code_matches(district_code: str | None, districts: list[str]) -> bool:
    if not district_code:
        return False
    wanted = _fold(district_code)
    return any(_fold(d) == wanted for d in districts)


def _score_chunk(
    chunk: SourceChunk,
    request: RetrievalProviderRequest,
    query_tokens: set[str],
) -> float:
    if (
        request.jurisdiction_id
        and chunk.jurisdiction_id
        and chunk.jurisdiction_id not in {request.jurisdiction_id, "*"}
    ):
        return 0.0

    score = 0.0
    # Exact district matches rank ahead of the "unknown" wildcard, but unknown
    # still receives enough credit to preserve recall for unclassified sections.
    if request.district == "unknown":
        score += 1.0
    elif _code_matches(request.district_code, chunk.districts):
        # The coarse family lumps every R district together, so an R-1 question boosts
        # R-2 through R-73 just as hard. The section for the parcel's actual district
        # outranks its family siblings by the full width of the token-overlap term.
        score += 3.0
    elif request.district in chunk.districts or "*" in chunk.districts:
        score += 2.0
    elif "unknown" in chunk.districts:
        score += 1.2
    if request.inferred_use in chunk.uses or "general" in chunk.uses:
        score += 2.0

    chunk_tokens = _tokens(chunk.chunk_text)
    if query_tokens and chunk_tokens:
        score += len(query_tokens.intersection(chunk_tokens)) / max(1, len(query_tokens))

    return score


def _build_retrieval_cache_key(request: RetrievalProviderRequest, source_index_version: str) -> str:
    """Produce a stable cache key for a retrieval request.

    The key incorporates all parameters that affect the result so that
    changing any of them produces a different cache entry.
    """
    raw = json.dumps(
        {
            "jurisdiction_id": request.jurisdiction_id,
            "district": request.district,
            "district_code": request.district_code,
            "inferred_use": request.inferred_use,
            "query": request.query,
            "source_index_version": source_index_version,
        },
        sort_keys=True,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def reset_source_index_version_memo() -> None:
    """Deprecated no-op retained for backward compatibility.

    The source-index version is no longer memoized -- it is computed from a
    cheap database-side fingerprint on every retrieval (see
    ``_source_index_version``), so there is nothing to reset. Kept so existing
    callers (post-reindex hooks, tests) do not break.
    """
    return None


def _source_index_version(source_store: SQLiteStore, configured_version: str) -> str:
    """Return a content-derived source index version for cache keys.

    ``source_chunk_fingerprint`` moves on any chunk write, including a tag-only
    retag that leaves the row counts unchanged, so the retrieval cache never
    serves stale results. It reads one aggregate row and never the corpus, so it
    is computed on every retrieval rather than memoized.
    Returns the configured fallback version when the corpus is empty.
    """
    return source_store.source_chunk_fingerprint() or configured_version
