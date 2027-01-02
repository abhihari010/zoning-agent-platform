from __future__ import annotations

import hashlib
import logging
import secrets
from contextlib import contextmanager
from datetime import date, datetime, time, timezone
from threading import Lock
from uuid import UUID, uuid4

import httpx
import stripe
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool

from app.billing import (
    AlreadySubscribedError,
    BillingNotConfiguredError,
    billing_portal,
    daily_analysis_limit,
    gate_result_for_tier,
    resolve_tier,
    start_checkout,
    stop_billing,
    sync_subscription,
)
from app.cache import invalidate_all_caches, invalidate_source_dependent_caches
from app.ai.source_registry_retriever import ensure_source_index_ready
from app.ai.registry import get_embedding_provider
from app.ingestion import build_source_chunks, import_source_documents, import_source_packs, list_source_packs
from app.jurisdictions import jurisdiction_payloads
from app.models import (
    AnalysisRecord,
    AnalyzeRequest,
    CurrentUserResponse,
    FeedbackRequest,
    FeedbackRecord,
    IntakeRequest,
    IntakeResponse,
    JurisdictionCoverageResponse,
    JurisdictionRecord,
    JurisdictionRequestCreate,
    JurisdictionRequestResponse,
    JurisdictionRequestSummaryResponse,
    LocalDocumentImportRequest,
    LocalDocumentImportResponse,
    ProjectListResponse,
    ProjectRecord,
    ReindexResponse,
    SourceIndexStatusResponse,
    SourceMetadataHealth,
    SourceRegistryEntry,
    SourceRegistryListResponse,
    SourceRegistryUpsertRequest,
    SessionCreateResponse,
    UsageSummaryResponse,
)
from app.orchestrator import PipelineTraceRecorder
from app.rag.vector_store import (
    VectorIndexSyncResult,
    get_vector_index_status,
    sync_vector_index,
)
from app.settings import get_settings
from app.auth import AuthContext, get_request_auth, require_user
from app.services import analyze_project, ensure_seed_sources, normalize_address, suggest_addresses
from app.startup import readiness_health
from app.storage import store
from app.tools.address_tool import is_match_warning, street_warning

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1")

# Sources per reindex page. 500 keeps one page's sources + chunks well under
# ~15 MB of heap, so the reindex peak is set by the page rather than by the
# corpus size and stops growing as more cities are added.
REINDEX_SOURCE_PAGE_SIZE = 500


def require_admin_access(
    request: Request,
    x_admin_access_key: str | None = Header(default=None, alias="X-Admin-Access-Key"),
) -> None:
    auth = get_request_auth(request)
    if auth.is_admin:
        return

    settings = get_settings()
    if not settings.admin_access_key_hash:
        if settings.auth_required:
            raise HTTPException(status_code=403, detail="Admin access required.")
        return
    if not x_admin_access_key:
        raise HTTPException(status_code=401, detail="Admin access key required.")

    provided_key_hash = hashlib.sha256(x_admin_access_key.strip().encode("utf-8")).hexdigest()
    if not secrets.compare_digest(provided_key_hash, settings.admin_access_key_hash):
        raise HTTPException(status_code=403, detail="Invalid admin access key.")


def current_auth(request: Request) -> AuthContext:
    return get_request_auth(request)


def require_project_access(project_id: UUID, auth: AuthContext) -> ProjectRecord:
    project = store.get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    if auth.is_admin:
        return project
    settings = get_settings()
    if settings.auth_required:
        if not auth.user_id:
            raise HTTPException(status_code=401, detail="Authentication required.")
        if project.user_id != auth.user_id:
            raise HTTPException(status_code=404, detail="Project not found")
    elif project.user_id and project.user_id != auth.user_id:
        # In non-auth-required mode, unowned projects (user_id=None) are accessible,
        # but owned projects still require a matching user.
        raise HTTPException(status_code=404, detail="Project not found")
    return project


def reserve_daily_usage(event_type: str, limit: int, auth: AuthContext) -> None:
    if limit < 0 or not auth.user_id:
        return
    usage_date = datetime.now(timezone.utc).date()
    if not store.reserve_usage(event_type, auth.user_id, usage_date, limit):
        raise HTTPException(status_code=429, detail=f"Daily {event_type} limit reached.")


def release_daily_usage(event_type: str, auth: AuthContext, usage_date: date | None = None) -> None:
    """Give a unit back when the user got nothing for it. A run can end the day after it was charged."""
    if auth.user_id:
        store.release_usage(event_type, auth.user_id, usage_date or datetime.now(timezone.utc).date())


def _address_service_error(exc: Exception) -> HTTPException:
    # Google takes its key in the URL, and httpx puts the URL in its errors, so neither the
    # user nor the log gets the text. Raise this "from None" for the same reason.
    status = getattr(getattr(exc, "response", None), "status_code", None)
    logger.error("Address service failed: %s, status %s", type(exc).__name__, status)
    return HTTPException(status_code=502, detail="Address lookup is unavailable right now. Please try again.")


def seed_jurisdictions_if_empty() -> None:
    if store.list_jurisdictions():
        return
    for payload in jurisdiction_payloads():
        store.upsert_jurisdiction(JurisdictionRecord.model_validate(payload))


@router.get("/me", response_model=CurrentUserResponse)
def get_me(request: Request) -> CurrentUserResponse:
    settings = get_settings()
    auth = get_request_auth(request)
    user = store.get_user(auth.user_id) if auth.user_id else None
    return CurrentUserResponse(
        user_id=auth.user_id,
        email=auth.email,
        role=auth.role,
        auth_mode=auth.auth_mode if auth.auth_mode != "disabled" else settings.auth_provider,
        subscription_tier=resolve_tier(auth),
        has_billing=bool(user and user.stripe_customer_id),
    )


@router.post("/sessions", response_model=SessionCreateResponse)
def create_session() -> SessionCreateResponse:
    return SessionCreateResponse(
        session_id=uuid4(),
        created_at=datetime.now(timezone.utc),
    )


@router.post("/projects/intake", response_model=IntakeResponse)
def intake_project(payload: IntakeRequest, request: Request) -> IntakeResponse:
    auth = current_auth(request)
    settings = get_settings()
    store.audit("project.intake.received", str(payload.session_id), user_id=auth.user_id)
    reserve_daily_usage("project", settings.daily_project_limit_free, auth)
    try:
        address_result = normalize_address(payload.address)
    except Exception as exc:
        release_daily_usage("project", auth)
        if isinstance(exc, RuntimeError):
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        if isinstance(exc, (ValueError, httpx.HTTPError)):
            raise _address_service_error(exc) from None
        raise

    if not address_result.is_valid:
        invalid_project_id = uuid4()
        audit_stage = (
            "project.intake.unsupported_jurisdiction"
            if address_result.support_status == "unsupported"
            else "project.intake.invalid_address"
        )
        store.audit(audit_stage, str(invalid_project_id))
        return IntakeResponse(
            project_id=invalid_project_id,
            normalized_address=address_result.normalized_address,
            district="unknown",
            place_id=address_result.place_id,
            latitude=address_result.latitude,
            longitude=address_result.longitude,
            status="invalid_address",
            support_status=address_result.support_status,
            jurisdiction_id=address_result.jurisdiction_id,
            jurisdiction_name=address_result.jurisdiction_name,
            coverage_status=address_result.coverage_status,
            planning_contact=address_result.planning_contact or {},
            official_source_urls=address_result.official_source_urls or [],
            follow_up_questions=[
                "Please provide a complete street address with city.",
                *address_result.warnings,
            ],
        )

    from datetime import datetime, timezone as _tz

    _legal_ack_at = None
    if payload.legal_ack_at:
        try:
            _legal_ack_at = datetime.fromisoformat(payload.legal_ack_at).replace(tzinfo=_tz.utc)
        except ValueError:
            pass

    project = ProjectRecord(
        session_id=payload.session_id,
        user_id=auth.user_id,
        project_description=payload.project_description,
        input_address=payload.address,
        normalized_address=address_result.normalized_address,
        district=address_result.district,
        district_confidence=address_result.district_confidence,
        district_method=address_result.district_method,
        zoning_code=address_result.zoning_code,
        jurisdiction_id=address_result.jurisdiction_id,
        jurisdiction_name=address_result.jurisdiction_name,
        place_id=address_result.place_id,
        latitude=address_result.latitude,
        longitude=address_result.longitude,
        legal_ack_at=_legal_ack_at,
        address_warnings=[warning for warning in address_result.warnings if is_match_warning(warning)],
    )
    try:
        store.create_project(project)
    except Exception:
        release_daily_usage("project", auth)
        raise
    store.audit("project.intake.validated", str(project.project_id), user_id=auth.user_id)

    # The address was found; when its district was not, the warnings already say why.
    follow_up_questions = list(address_result.warnings)

    return IntakeResponse(
        project_id=project.project_id,
        normalized_address=project.normalized_address,
        district=project.district,
        district_confidence=project.district_confidence,
        district_method=project.district_method,
        place_id=project.place_id,
        latitude=project.latitude,
        longitude=project.longitude,
        status="created",
        support_status=address_result.support_status,
        jurisdiction_id=project.jurisdiction_id,
        jurisdiction_name=project.jurisdiction_name,
        coverage_status=address_result.coverage_status,
        planning_contact=address_result.planning_contact or {},
        official_source_urls=address_result.official_source_urls or [],
        follow_up_questions=follow_up_questions,
    )


@router.get("/address/suggest")
def address_suggest(
    query: str = Query(min_length=3, max_length=200),
    session_token: str | None = Query(default=None, max_length=200),
):
    try:
        suggestions = suggest_addresses(query=query, session_token=session_token)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except (ValueError, httpx.HTTPError) as exc:
        raise _address_service_error(exc) from None

    return {"suggestions": suggestions}


@router.post("/projects/{project_id}/analyze")
def analyze(project_id: UUID, payload: AnalyzeRequest, request: Request):
    auth = current_auth(request)
    if project_id != payload.project_id:
        raise HTTPException(status_code=400, detail="Path project_id must match payload project_id")

    project = require_project_access(project_id, auth)
    with _one_run(project_id):
        return _run_analysis(project, payload, auth)


# ponytail: one API process; a second one needs a row in the database instead.
_running: set[UUID] = set()
_running_lock = Lock()


@contextmanager
def _one_run(project_id: UUID):
    """The browser gives up before a slow run ends, and a second run would be charged."""
    with _running_lock:
        if project_id in _running:
            raise HTTPException(status_code=409, detail="This review is still running. Check again in a minute.")
        _running.add(project_id)
    try:
        yield
    finally:
        with _running_lock:
            _running.discard(project_id)


def _run_analysis(project: ProjectRecord, payload: AnalyzeRequest, auth: AuthContext):
    project_id = project.project_id
    tier = resolve_tier(auth)
    # One delivered verdict, one slot. A needs_clarification result is a
    # question, not a product, and the answer to it re-enters this same
    # endpoint -- charging both halves meant one real determination cost two of
    # a free user's three daily runs.
    #
    # The check reads the stored prior status rather than trusting
    # clarification_answers alone: that field is client-supplied, so believing
    # it would let anyone bypass the cap forever by always sending it.
    #
    # One free follow-up per charged run. Answers are free text, so without a limit each
    # one could describe a new project.
    prior = store.get_analysis(project_id)
    resuming_clarification = (
        bool(payload.clarification_answers)
        and prior is not None
        and prior.result.status == "needs_clarification"
        and not prior.result.free_follow_up
    )
    answers = dict(payload.clarification_answers)
    if prior is not None:
        answers = {**prior.result.clarification_answers, **answers}

    def claim_follow_up(claimed: bool) -> None:
        used = prior.result.model_copy(update={"free_follow_up": claimed})
        store.save_analysis(prior.model_copy(update={"result": used}))

    charged_on = datetime.now(timezone.utc).date()
    if resuming_clarification:
        # Before the run, or several sent at once would all be free.
        claim_follow_up(True)
    else:
        reserve_daily_usage("analysis", daily_analysis_limit(tier), auth)

    try:
        store.audit("analysis.started", str(project_id), user_id=auth.user_id)
        if payload.clarification_answers:
            store.audit("analysis.clarifications.received", str(project_id), user_id=auth.user_id)
        result = analyze_project(
            project_description=project.project_description,
            district=project.district,
            district_confidence=project.district_confidence,
            district_method=project.district_method,
            zoning_code=project.zoning_code,
            jurisdiction_id=project.jurisdiction_id,
            jurisdiction_name=project.jurisdiction_name,
            normalized_address=project.normalized_address,
            project_id=str(project_id),
            clarification_answers=answers,
            trace_recorder=PipelineTraceRecorder(
                project_id=str(project_id),
                audit=lambda stage, event_project_id, details=None: store.audit(
                    stage,
                    event_project_id,
                    details,
                    user_id=auth.user_id,
                ),
            ),
        )
        # Said again here so that it stays with the saved result.
        match_warnings = project.address_warnings
        if match_warnings is None:
            match_warnings = street_warning(project.input_address or "", project.normalized_address)
        warnings = [*match_warnings, *result.warnings]
        result = result.model_copy(
            update={"free_follow_up": resuming_clarification, "clarification_answers": answers, "warnings": warnings}
        )
        if prior is None or not result.analysis_unavailable:  # a failed run must not replace a good one
            store.save_analysis(AnalysisRecord(project_id=project_id, result=result, user_id=project.user_id))
    except Exception:
        if resuming_clarification:
            claim_follow_up(False)
        else:
            release_daily_usage("analysis", auth, charged_on)
        raise
    if result.analysis_unavailable:
        if resuming_clarification:
            # The first look stays, and so does its free follow-up. Its charge does too: it was
            # shown, and giving it back would make a follow-up that always fails a free review.
            claim_follow_up(False)
        else:
            release_daily_usage("analysis", auth, charged_on)
    store.audit(f"analysis.completed.{result.status}", str(project_id), user_id=auth.user_id)
    return gate_result_for_tier(result, tier)


@router.get("/projects", response_model=ProjectListResponse)
def list_projects(request: Request) -> ProjectListResponse:
    auth = current_auth(request)
    require_user(request)
    return ProjectListResponse(projects=store.list_projects(auth.user_id))


@router.get("/jurisdictions/coverage", response_model=JurisdictionCoverageResponse)
def jurisdiction_coverage() -> JurisdictionCoverageResponse:
    seed_jurisdictions_if_empty()
    return JurisdictionCoverageResponse(jurisdictions=store.list_jurisdictions())


@router.post("/jurisdiction-requests", response_model=JurisdictionRequestResponse)
def request_jurisdiction_support(
    payload: JurisdictionRequestCreate,
    request: Request,
) -> JurisdictionRequestResponse:
    auth = require_user(request)
    store.audit(
        "jurisdiction.requested",
        payload.jurisdiction_id or payload.jurisdiction_name or "unknown",
        {
            "jurisdiction_name": payload.jurisdiction_name,
            "state": payload.state,
            "county": payload.county,
            "locality": payload.locality,
            "requested_use_type": payload.requested_use_type,
        },
        user_id=auth.user_id,
    )
    return store.save_jurisdiction_request(payload, user_id=auth.user_id)


@router.get(
    "/admin/jurisdiction-requests",
    response_model=JurisdictionRequestSummaryResponse,
    dependencies=[Depends(require_admin_access)],
)
def jurisdiction_request_summaries() -> JurisdictionRequestSummaryResponse:
    return JurisdictionRequestSummaryResponse(requests=store.list_jurisdiction_request_summaries())


@router.get("/projects/{project_id}/result")
def get_result(project_id: UUID, request: Request):
    auth = current_auth(request)
    require_project_access(project_id, auth)
    analysis = store.get_analysis(project_id)
    if not analysis:
        raise HTTPException(status_code=404, detail="Analysis not found")
    return gate_result_for_tier(analysis.result, resolve_tier(auth))


@router.delete("/projects/{project_id}")
def delete_project(project_id: UUID, request: Request):
    auth = require_user(request)
    require_project_access(project_id, auth)
    if not store.delete_project(project_id):
        raise HTTPException(status_code=404, detail="Project not found")
    return {"status": "deleted", "project_id": str(project_id)}


@router.delete("/me/data")
def delete_my_data(request: Request):
    auth = require_user(request)
    user = store.get_user(auth.user_id)
    # First, because a deleted account can no longer sign in to stop the charges.
    try:
        if user:
            stop_billing(user.stripe_customer_id)
    except (stripe.StripeError, BillingNotConfiguredError) as exc:
        logger.exception("Could not cancel billing before deleting an account")
        raise HTTPException(
            status_code=502,
            detail="We could not confirm that billing is stopped, so nothing was deleted. Please try again.",
        ) from exc
    deleted_projects = store.delete_user_data(auth.user_id)
    # A payment may have landed in between. From here on the webhook cancels any that do.
    try:
        if user := store.get_user(auth.user_id):
            stop_billing(user.stripe_customer_id)
    except (stripe.StripeError, BillingNotConfiguredError):
        logger.exception("Could not check for a payment made while an account was being deleted")
    return {"status": "deleted", "deleted_projects": deleted_projects}


@router.get("/projects/{project_id}/trace", dependencies=[Depends(require_admin_access)])
def get_trace(project_id: UUID, request: Request):
    auth = current_auth(request)
    project = store.get_project(project_id)
    if project and auth.user_id and project.user_id not in {None, auth.user_id} and not auth.is_admin:
        raise HTTPException(status_code=404, detail="Project not found")
    if not project and not store.get_analysis(project_id):
        raise HTTPException(status_code=404, detail="Project not found")
    return {"events": store.get_audit_events(project_id)}


@router.get(
    "/ingestion/sources",
    response_model=SourceRegistryListResponse,
    dependencies=[Depends(require_admin_access)],
)
def list_sources(
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> SourceRegistryListResponse:
    ensure_seed_sources()
    # Lightweight, paginated list (no full_text) -- the catalog renders metadata
    # + excerpt and pages through the corpus. Returning all sources at breadth
    # scale (6.8k) built a multi-MB list per call and, under the admin page's
    # refetch, stacked concurrent copies past the 512MB limit (OOM). full_text
    # is fetched per-source via the by-id endpoint when editing.
    return SourceRegistryListResponse(
        sources=store.list_source_summaries(limit=limit, offset=offset),
        total=store.get_source_count(),
        limit=limit,
        offset=offset,
    )


@router.get(
    "/ingestion/sources/{source_id}",
    response_model=SourceRegistryEntry,
    dependencies=[Depends(require_admin_access)],
)
def get_source(source_id: str) -> SourceRegistryEntry:
    source = store.get_source(source_id)
    if source is None:
        raise HTTPException(status_code=404, detail=f"Source '{source_id}' not found.")
    return source


def _keep_unsent_fields(sent: SourceRegistryEntry) -> SourceRegistryEntry:
    """The stored source with the sent fields changed: the editor sends no full text or metadata."""
    stored = store.get_source(sent.source_id)
    if stored is None:
        return sent
    derived = {"content_hash", "source_version"}
    kept = stored.model_dump(exclude=derived)
    if stored.full_text == stored.excerpt:
        del kept["full_text"]  # it was only ever the excerpt, so it follows the new one
    changes = sent.model_dump(include=sent.model_fields_set - {"content_hash"})
    merged = SourceRegistryEntry.model_validate({**kept, **changes})
    if "source_version" not in sent.model_fields_set and merged.content_hash == stored.content_hash:
        merged.source_version = stored.source_version
    return merged


@router.post(
    "/ingestion/sources",
    response_model=SourceRegistryListResponse,
    dependencies=[Depends(require_admin_access)],
)
def upsert_source(payload: SourceRegistryUpsertRequest) -> SourceRegistryListResponse:
    store.upsert_source(_keep_unsent_fields(payload.source))
    invalidate_all_caches()
    limit = 100
    return SourceRegistryListResponse(
        sources=store.list_source_summaries(limit=limit, offset=0),
        total=store.get_source_count(),
        limit=limit,
        offset=0,
    )


@router.get(
    "/ingestion/status",
    response_model=SourceIndexStatusResponse,
    dependencies=[Depends(require_admin_access)],
)
def ingestion_status() -> SourceIndexStatusResponse:
    readiness = ensure_source_index_ready()
    settings = get_settings()
    # Metadata-health scan only needs each source's metadata fields, never its
    # full_text -- use the lightweight summaries (no full_text) and a COUNT for
    # the total so the status endpoint never loads the whole corpus body into
    # memory (it's hit alongside /ingestion/sources on the admin page).
    source_summaries = store.list_source_summaries()
    source_count = store.get_source_count()
    vector_status = get_vector_index_status(settings, expected_chunk_count=readiness.chunk_count)
    return SourceIndexStatusResponse(
        source_count=source_count,
        chunk_count=readiness.chunk_count,
        has_index=readiness.chunk_count > 0,
        last_import_at=store.get_latest_audit_timestamp("source.import.completed"),
        last_reindex_at=store.get_latest_audit_timestamp("source.reindex.completed"),
        sources_missing_metadata=[
            SourceMetadataHealth(
                source_id=source.source_id,
                missing_fields=_missing_source_metadata(source),
            )
            for source in source_summaries
            if _missing_source_metadata(source)
        ],
        index_ready=readiness.index_ready,
        auto_seed_sources=settings.auto_seed_sources,
        auto_reindex_on_empty=settings.auto_reindex_on_empty,
        source_registry_version=settings.source_registry_version or None,
        stale_source_ids=readiness.stale_source_ids,
        missing_chunk_source_ids=readiness.missing_chunk_source_ids,
        readiness_warnings=readiness.warnings,
        vector_provider=vector_status.provider,
        vector_index_ready=vector_status.ready,
        vector_count=vector_status.count,
        vector_collection=vector_status.collection,
        vector_readiness_warnings=vector_status.warnings,
        source_pack_count=len(list_source_packs()),
        source_pack_jurisdiction_ids=sorted(
            {pack.jurisdiction_id for pack in list_source_packs() if pack.jurisdiction_id}
        ),
    )


@router.post(
    "/ingestion/reindex",
    response_model=ReindexResponse,
    dependencies=[Depends(require_admin_access)],
)
def reindex_sources(
    full_rebuild: bool = Query(
        False,
        description=(
            "Wipe the vector collection and re-embed every chunk. Default is "
            "incremental: only chunks missing from Qdrant are embedded, so a "
            "retry after a timeout resumes instead of starting over."
        ),
    ),
) -> ReindexResponse:
    settings = get_settings()
    ensure_seed_sources()
    embedding_provider = get_embedding_provider(settings)

    # Walk the corpus a page at a time. Loading every source and materializing
    # every chunk at once costs ~194 MB of Python heap at current corpus size
    # (~93 MB of sources plus ~101 MB of chunks, both resident simultaneously),
    # which is most of a 512 MB instance before the embedding batches are even
    # allocated. Only the chunk *ids* have to survive across pages -- ~5 MB --
    # because they are all the two end-of-run prunes need.
    source_count = store.get_source_count()
    all_chunk_ids: set[str] = set()
    chunk_count = 0
    vector_result: VectorIndexSyncResult | None = None
    vector_warnings: list[str] = []

    for offset in range(0, source_count, REINDEX_SOURCE_PAGE_SIZE):
        page = store.list_sources(limit=REINDEX_SOURCE_PAGE_SIZE, offset=offset)
        if not page:
            break
        page_chunks = build_source_chunks(page)
        store.upsert_source_chunks(page_chunks)
        # full_rebuild wipes the collection, so it may only run on the first
        # page -- otherwise page N would erase pages 0..N-1.
        page_vectors = sync_vector_index(
            page_chunks,
            embedding_provider,
            settings,
            full_rebuild=full_rebuild and offset == 0,
            prune=False,
        )
        vector_warnings.extend(page_vectors.warnings)
        vector_result = page_vectors
        all_chunk_ids.update(chunk.chunk_id for chunk in page_chunks)
        chunk_count += len(page_chunks)
        del page, page_chunks

    # Both prunes run once, after every page is durably written, so a chunk
    # belonging to a later page is never mistaken for a stale one.
    # If embedding failed, the old text stays too: an old vector without its text finds nothing.
    if settings.vector_provider == "none" or not vector_warnings:
        store.prune_source_chunks(all_chunk_ids)
    if vector_result is not None:
        vector_result = sync_vector_index(
            [], embedding_provider, settings, prune=not vector_warnings, prune_keep_ids=all_chunk_ids
        )
        vector_warnings.extend(vector_result.warnings)

    invalidate_source_dependent_caches()
    store.audit(
        "source.reindex.completed",
        "source-registry",
        {
            "source_count": source_count,
            "chunk_count": chunk_count,
            "vector_provider": vector_result.provider if vector_result else "none",
            "vector_count": vector_result.count if vector_result else 0,
            "vector_index_ready": vector_result.ready if vector_result else False,
            "vector_warnings": vector_warnings,
        },
    )
    return ReindexResponse(
        status="completed",
        source_count=source_count,
        chunk_count=chunk_count,
        vector_provider=vector_result.provider if vector_result else "none",
        vector_count=vector_result.count if vector_result else 0,
        vector_index_ready=vector_result.ready if vector_result else False,
        vector_warnings=vector_warnings,
    )


@router.post(
    "/ingestion/import-local-docs",
    response_model=LocalDocumentImportResponse,
    dependencies=[Depends(require_admin_access)],
)
def import_local_docs(payload: LocalDocumentImportRequest) -> LocalDocumentImportResponse:
    try:
        entries = import_source_documents(payload.directory)
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    imported_ids: list[str] = []
    for entry in entries:
        store.upsert_source(entry)
        imported_ids.append(entry.source_id)

    invalidate_all_caches()
    store.audit("source.import.completed", payload.directory or "default-documents")
    return LocalDocumentImportResponse(
        status="completed",
        imported_count=len(imported_ids),
        source_count=store.get_source_count(),
        imported_source_ids=imported_ids,
    )


@router.post(
    "/ingestion/import-source-packs",
    response_model=LocalDocumentImportResponse,
    dependencies=[Depends(require_admin_access)],
)
def import_source_pack_manifests(payload: LocalDocumentImportRequest) -> LocalDocumentImportResponse:
    entries = import_source_packs(payload.directory)
    imported_ids: list[str] = []
    for entry in entries:
        store.upsert_source(entry)
        imported_ids.append(entry.source_id)

    invalidate_all_caches()
    store.audit("source_pack.import.completed", payload.directory or "default-source-packs")
    return LocalDocumentImportResponse(
        status="completed",
        imported_count=len(imported_ids),
        source_count=store.get_source_count(),
        imported_source_ids=imported_ids,
    )


@router.post("/projects/{project_id}/feedback")
def feedback(project_id: UUID, payload: FeedbackRequest, request: Request):
    auth = current_auth(request)
    if payload.project_id != project_id:
        raise HTTPException(status_code=400, detail="Path project_id must match payload project_id")

    require_project_access(project_id, auth)

    store.audit("feedback.received", str(project_id), user_id=auth.user_id)
    store.save_feedback(
        FeedbackRecord(
            project_id=project_id,
            helpful=payload.helpful,
            comment=payload.comment,
            user_id=auth.user_id,
        )
    )
    return {"status": "accepted"}


@router.get(
    "/admin/usage",
    response_model=UsageSummaryResponse,
    dependencies=[Depends(require_admin_access)],
)
def usage_summary(request: Request) -> UsageSummaryResponse:
    settings = get_settings()
    start_of_day = datetime.combine(
        datetime.now(timezone.utc).date(),
        time.min,
        tzinfo=timezone.utc,
    )
    return UsageSummaryResponse(
        date=start_of_day.date().isoformat(),
        intake_count=store.count_usage_since("project", start_of_day),
        analysis_count=store.count_usage_since("analysis", start_of_day),
        project_limit=settings.daily_project_limit_free,
        analysis_limit=settings.daily_analysis_limit_free,
    )


# ---------------------------------------------------------------------------
# Billing (Stripe) -- fully inert until STRIPE_* settings are configured.
# ---------------------------------------------------------------------------


@router.post("/billing/checkout")
def create_checkout_session(request: Request):
    auth = require_user(request)
    settings = get_settings()
    if not settings.stripe_secret_key or not settings.stripe_price_id_pro:
        raise HTTPException(status_code=503, detail="Billing is not configured.")

    try:
        return {"url": start_checkout(auth)}
    except AlreadySubscribedError as exc:
        raise HTTPException(
            status_code=409,
            detail="You already have a Pro subscription. Refresh the page, and email abhihari010@gmail.com if it still shows Free.",
        ) from exc
    except stripe.StripeError as exc:
        logger.exception("Stripe checkout failed")
        raise HTTPException(status_code=502, detail="Checkout is unavailable right now. Please try again.") from exc


@router.post("/billing/portal")
def create_portal_session(request: Request):
    auth = require_user(request)
    try:
        url = billing_portal(auth)
    except BillingNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail="Billing is not configured.") from exc
    except stripe.StripeError as exc:
        logger.exception("Stripe billing page failed")
        raise HTTPException(
            status_code=502, detail="The billing page is unavailable right now. Please try again."
        ) from exc
    if not url:
        raise HTTPException(status_code=404, detail="There is no subscription on this account.")
    return {"url": url}


@router.post("/billing/webhook")
async def stripe_webhook(request: Request):
    settings = get_settings()
    if not settings.stripe_webhook_secret:
        raise HTTPException(status_code=503, detail="Billing is not configured.")

    # Signature verification MUST use the raw bytes -- read the body before any
    # JSON parsing, or re-serialization drift breaks the HMAC check.
    raw_body = await request.body()
    signature = request.headers.get("stripe-signature", "")
    try:
        event = stripe.Webhook.construct_event(raw_body, signature, settings.stripe_webhook_secret)
    except (ValueError, stripe.SignatureVerificationError) as exc:
        raise HTTPException(status_code=400, detail="Invalid webhook payload.") from exc

    event_type = event["type"]
    # StripeObject stopped subclassing dict after stripe 11, so .get() on it
    # raises AttributeError instead of returning None. to_dict() hands back a
    # plain dict on every version the pin allows.
    data_object = event["data"]["object"].to_dict()

    is_checkout = event_type == "checkout.session.completed"
    if not is_checkout and not event_type.startswith("customer.subscription."):
        return {"status": "ignored"}

    def _apply() -> str:
        customer_id = data_object.get("customer")
        user_id = data_object.get("client_reference_id") or (data_object.get("metadata") or {}).get("user_id")
        user = store.get_user(user_id) if user_id else None
        if not user and customer_id:
            user = store.get_user_by_stripe_customer_id(customer_id)
        if not user:
            return "ignored"
        if user.disabled_at:
            # Paid on a page left open while the account was being deleted.
            stop_billing(customer_id)
            return "ok"
        sync_subscription(user, customer_id)
        return "ok"

    # An error answers 503, and Stripe then sends the event again.
    try:
        return {"status": await run_in_threadpool(_apply)}
    except (stripe.StripeError, BillingNotConfiguredError) as exc:
        logger.exception("Could not read the subscription from Stripe")
        raise HTTPException(status_code=503, detail="Could not read the subscription from Stripe.") from exc


@router.get("/health")
def health() -> dict[str, object]:
    return readiness_health()


def _missing_source_metadata(source) -> list[str]:
    missing: list[str] = []
    if not source.url:
        missing.append("url")
    if not source.effective_date:
        missing.append("effective_date")
    if not source.jurisdiction_id:
        missing.append("jurisdiction_id")
    if not source.districts:
        missing.append("districts")
    if not source.uses:
        missing.append("uses")
    return missing
