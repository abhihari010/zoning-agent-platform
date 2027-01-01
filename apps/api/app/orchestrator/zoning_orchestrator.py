from __future__ import annotations

import logging

from app.ai.interfaces import RetrievalProviderRequest
from app.ai.registry import get_embedding_provider
from app.ai.source_registry_retriever import ensure_source_index_ready
from app.models import (
    AnalyzeResult,
    CitationValidationResult,
    Feasibility,
    PipelineMetadata,
    PipelineStageReport,
    TrustIndicators,
)
from app.orchestrator.pipeline_context import PIPELINE_VERSION, PipelineContext
from app.orchestrator.pipeline_events import PipelineTraceRecorder
from app.settings import get_settings
from app.tools import CitationTool, ComplianceTool, IntakeTool, ReportTool, parcel_gis

logger = logging.getLogger(__name__)


PROMPT_VERSION = "2026_12_model_confidence"

# District-resolution methods that are system guesses (address keywords or
# address-component heuristics). A guessed district must never be asserted to
# the analysis provider as fact — analysis receives "unknown" instead, and may
# only re-derive a district from the project description itself. Districts
# supplied by the caller (persisted_unverified) or an authoritative lookup
# (fixture, gis_verified) are passed through regardless of confidence.
GUESSED_DISTRICT_METHODS = frozenset({"keyword_fallback", "component_rule"})


class ZoningOrchestrator:
    """Single coordinator for the zoning analysis pipeline.

    The API response still exposes the legacy ``agents`` field for frontend
    compatibility, but each entry now represents a pipeline stage instead of an
    autonomous model-calling agent.
    """

    def __init__(
        self,
        *,
        intake_tool: IntakeTool | None = None,
        compliance_tool: ComplianceTool | None = None,
        report_tool: ReportTool | None = None,
    ) -> None:
        self.intake_tool = intake_tool or IntakeTool()
        self.compliance_tool = compliance_tool or ComplianceTool()
        self.report_tool = report_tool or ReportTool()

    def analyze_project(
        self,
        *,
        project_description: str,
        district: str,
        district_confidence: float = 0.0,
        district_method: str = "unknown",
        zoning_code: str | None = None,
        jurisdiction_id: str | None = None,
        jurisdiction_name: str | None = None,
        normalized_address: str | None = None,
        project_id: str | None = None,
        clarification_answers: dict[str, str] | None = None,
        bypass_support_gate: bool = False,  # eval-harness only; must stay False for all real requests
        trace_recorder: PipelineTraceRecorder | None = None,
    ) -> AnalyzeResult:
        from app import services as service_helpers

        recorder = trace_recorder or PipelineTraceRecorder(project_id=project_id)
        combined_description = service_helpers._merge_project_context(
            project_description,
            clarification_answers,
        )
        context = PipelineContext(
            project_id=project_id,
            normalized_address=normalized_address,
            project_description=project_description,
            combined_description=combined_description,
            district=district,
            district_confidence=district_confidence,
            district_method=district_method,
            zoning_code=zoning_code,
            location_already_resolved=normalized_address is not None,
            jurisdiction_id=jurisdiction_id,
            jurisdiction_name=jurisdiction_name,
            clarification_answers=clarification_answers or {},
        )

        settings = get_settings()
        analysis_provider = service_helpers.get_analysis_provider()
        retrieval_provider = service_helpers.get_retrieval_provider()
        embedding_provider = get_embedding_provider(settings)
        context.analysis_provider = analysis_provider.name
        context.retrieval_provider = retrieval_provider.name
        context.embedding_provider = embedding_provider.name

        recorder.record("intake", "started")
        intake = self.intake_tool.extract(context)
        context.intake = intake
        if intake.district_method in GUESSED_DISTRICT_METHODS and intake.district_confidence < 0.7:
            # Projects saved before the guesses were removed still carry one.
            context.district, context.district_method, context.district_confidence = "unknown", "unknown", 0.0
        district = context.district
        jurisdiction_id = context.jurisdiction_id
        jurisdiction_name = context.jurisdiction_name
        recorder.record(
            "intake",
            "completed",
            {
                "inferred_use": intake.inferred_use,
                "missing_detail_count": len(intake.missing_details),
                "clarification_required": intake.clarification_required,
            },
        )
        recorder.record(
            "intake.address_normalization",
            "completed" if intake.address_confidence >= 0.3 else "warning",
            {
                "normalized_address": context.normalized_address,
                "confidence": intake.address_confidence,
            },
        )
        recorder.record(
            "intake.jurisdiction_resolution",
            "completed" if intake.jurisdiction_confidence >= 0.7 else "warning",
            {
                "jurisdiction_id": jurisdiction_id,
                "jurisdiction_name": jurisdiction_name,
                "confidence": intake.jurisdiction_confidence,
                "method": intake.jurisdiction_method,
            },
        )
        recorder.record(
            "intake.district_resolution",
            "completed" if intake.district_confidence >= 0.7 else "warning",
            {
                "district": district,
                "confidence": intake.district_confidence,
                "method": intake.district_method,
                "parcel_id": intake.parcel_id,
            },
        )
        recorder.record(
            "location",
            "completed" if district != "unknown" else "warning",
            {
                "jurisdiction_id": jurisdiction_id,
                "jurisdiction_name": jurisdiction_name,
                "district": district,
            },
        )
        if (
            context.jurisdiction_id
            and context.jurisdiction_supported is False
            and not bypass_support_gate
        ):
            recorder.record(
                "unsupported_jurisdiction_early_exit",
                "warning",
                {"jurisdiction_id": jurisdiction_id, "jurisdiction_name": jurisdiction_name},
            )
            return self._unsupported_jurisdiction_result(
                context=context,
                intake=intake,
                jurisdiction_name=jurisdiction_name,
                analysis_provider_name=analysis_provider.name,
                retrieval_provider_name=retrieval_provider.name,
                embedding_provider_name=embedding_provider.name,
                recorder=recorder,
            )

        retrieval_error: str | None = None
        retrieval_source_store = getattr(retrieval_provider, "source_store", None)
        source_readiness = (
            ensure_source_index_ready(retrieval_source_store)
            if retrieval_source_store
            else ensure_source_index_ready()
        )

        recorder.record("retrieval", "started")
        retrieval_result: "RetrievalProviderResult | None" = None
        effective_district = district if intake.district_confidence >= 0.7 else "unknown"
        try:
            retrieval_result = retrieval_provider.retrieve(
                RetrievalProviderRequest(
                    district=effective_district,
                    inferred_use=intake.inferred_use,
                    project_description=context.combined_description,
                    jurisdiction_id=jurisdiction_id,
                    # Only meaningful alongside a trusted district, and it is a pure
                    # tie-break, so an unrecognised code costs nothing.
                    district_code=context.zoning_code if effective_district != "unknown" else None,
                )
            )
            citations = retrieval_result.citations
        except Exception as exc:
            citations = []
            logger.exception("Retrieval failed")
            retrieval_error = type(exc).__name__
            recorder.record("retrieval", "failed", {"error": retrieval_error})
        else:
            # Build trace details, injecting diagnostics when available
            retrieval_trace: dict = {
                "citation_count": len(citations),
                "provider": retrieval_provider.name,
            }
            if retrieval_result is not None and retrieval_result.diagnostics is not None:
                diag = retrieval_result.diagnostics
                is_cache_hit = diag.fallback_reason == "cache_hit"
                retrieval_trace.update(
                    {
                        "query_text": diag.query_text,
                        "sql_chunk_count": diag.sql_chunk_count,
                        "vector_hit_count": diag.vector_hit_count,
                        "vector_provider": diag.vector_provider,
                        "fallback_used": diag.fallback_used,
                        "fallback_reason": diag.fallback_reason,
                        "cache_hit": is_cache_hit,
                        "elapsed_ms": round(diag.elapsed_ms, 1),
                    }
                )
            recorder.record(
                "retrieval",
                "completed" if citations else "warning",
                retrieval_trace,
            )
        context.citations = citations
        context.evidence_chunks = retrieval_result.chunks if retrieval_result is not None else []

        confidence = service_helpers._confidence_score(intake.missing_details, citations)
        if not source_readiness.index_ready:
            confidence = max(0.1, min(confidence, 0.55))

        recorder.record("compliance", "started")
        compliance = self.compliance_tool.analyze(
            context,
            analysis_provider,
            citations,
            context.evidence_chunks,
        )
        decision = compliance.decision
        # The score counts sources and details, so it is only a ceiling on the model's own certainty.
        if compliance.confidence is not None:
            confidence = min(confidence, compliance.confidence)
        validation_source_store = (
            retrieval_source_store
            if retrieval_provider.name in {"source_registry", "hybrid_local"}
            else None
        )
        validation = CitationTool(validation_source_store).validate(
            citations=citations,
            jurisdiction_id=jurisdiction_id,
            answer="\n".join([compliance.summary, *(f.summary for f in compliance.compliance.findings)] if compliance.compliance else [compliance.summary]),
            evidence="\n".join(chunk.chunk_text for chunk in context.evidence_chunks),
        )
        if decision == "unknown" or validation.confidence_adjustment != "none":
            confidence = min(confidence, 0.3)
        confidence = round(confidence, 2)
        if compliance.compliance:
            compliance.compliance = compliance.compliance.model_copy(update={"confidence": confidence})
        summary = compliance.summary
        permits_override = compliance.permits_override
        follow_up = list(compliance.follow_up_questions)
        warnings = list(context.warnings) + list(compliance.warnings)
        if note := parcel_gis.map_note(jurisdiction_id):
            warnings.insert(0, note)
        recorder.record(
            "compliance",
            "skipped" if not citations else ("warning" if compliance.warnings else "completed"),
            {
                "provider": analysis_provider.name,
                "used_model": compliance.used_model,
                "decision": decision,
                "structured": compliance.compliance is not None,
                "compliance_confidence": compliance.compliance.confidence if compliance.compliance else None,
            },
        )

        status = "success"
        stage_reports = self.report_tool.build_initial_stage_reports(
            intake=intake,
            district=district,
            jurisdiction_name=jurisdiction_name,
        )

        if retrieval_error:
            warnings.append("The ordinance search was unavailable, so no zoning decision was made. Please run the review again in a few minutes.")

        if not source_readiness.index_ready:
            warnings.extend(source_readiness.warnings)
            warnings.append("Source index readiness is incomplete; verify this result with the planning office.")

        retrieval_report = self.report_tool.build_retrieval_report(
            citations=citations,
            retrieval_provider_name=retrieval_provider.name,
            district=district,
            inferred_use=intake.inferred_use,
        )
        stage_reports.append(retrieval_report)

        if not citations:
            warnings.append(
                "No relevant ordinances were found in the current zoning source registry. Please contact the planning office."
            )

        # Answers would not help while the analysis is down, and asking would make the re-run free.
        unavailable = compliance.unavailable or retrieval_error is not None
        if intake.missing_details and not unavailable:
            status = "needs_clarification"
            follow_up.extend(intake.clarification_questions)
            stage_reports[0].status = "needs_clarification"
            stage_reports[0].headline = "The project brief needs a few more details before the zoning call is reliable."
            stage_reports[0].details.extend([f"Missing: {field}" for field in intake.missing_details])

        if question := compliance.required_question:
            # Ask it alone unless other details are missing; it covers the construction scope.
            status = "needs_clarification"
            others = [q for q in intake.clarification_questions if "construction scope" not in q]
            follow_up = [question, *others]
            stage_reports[0].status = "needs_clarification"
            stage_reports[0].headline = "One answer about new construction can change this zoning call."

        if not validation.valid or not citations:
            recorder.record(
                "citation_validation",
                "warning",
                {
                    "citation_coverage": validation.citation_coverage,
                    "unsupported_claim_count": len(validation.unsupported_claims),
                    "invalid_citation_ids": validation.invalid_citation_ids,
                },
            )
        else:
            recorder.record(
                "citation_validation",
                "completed",
                {"citation_coverage": validation.citation_coverage},
            )
        warnings.extend(validation.warnings)
        named = [claim for claim in validation.unsupported_claims if claim.startswith("The answer names section")]
        warnings.extend(named)
        if citations and not validation.valid and (not named or len(named) < len(validation.unsupported_claims)):
            warnings.append("Some of the sources behind this answer could not be confirmed for this jurisdiction, so its confidence was lowered.")

        if confidence < 0.6 or not citations or district == "unknown":
            if status != "needs_clarification":
                status = "low_confidence"
            warnings.append("Confidence is low due to incomplete evidence or conflicting context.")
            warnings.append("Human-in-the-loop fallback: verify the parcel directly with the zoning or planning office.")

        checklist = self.report_tool.build_checklist(
            citations=citations,
            permits_override=permits_override,
            decision=decision,
        )
        deduped_follow_up = service_helpers._dedupe_follow_up_questions(follow_up)

        stage_reports.append(
            PipelineStageReport(
                key="compliance",
                label="Analyze Compliance",
                status=(
                    "warning"
                    if status == "low_confidence"
                    else ("needs_clarification" if status == "needs_clarification" else "completed")
                ),
                headline=summary,
                details=[
                    f"Decision: {decision}",
                    f"Confidence: {confidence:.2f}",
                    f"Citation coverage: {validation.citation_coverage:.2f}",
                ],
            )
        )
        stage_reports.append(
            PipelineStageReport(
                key="checklist",
                label="Generate Checklist",
                status="completed" if checklist.steps else "warning",
                headline="Prepared permit steps, required documents, and review departments.",
                details=[
                    f"Checklist steps: {len(checklist.steps)}",
                    f"Permits: {len(checklist.permits)}",
                    f"Warnings: {len(warnings)}",
                ],
            )
        )
        recorder.record("report", "completed")

        return AnalyzeResult(
            status=status,
            trace_id=context.trace_id,
            pipeline=PipelineMetadata(
                version=PIPELINE_VERSION,
                prompt_version=PROMPT_VERSION,
                provider=analysis_provider.name,
                rag_provider=retrieval_provider.name,
                embedding_provider=embedding_provider.name,
                trace_id=context.trace_id,
            ),
            trust_indicators=self._build_trust_indicators(
                context=context,
                source_readiness=source_readiness,
                source_store=retrieval_source_store,
                citation_count=len(citations),
            ),
            citation_validation=validation,
            pipeline_stages=stage_reports,
            agents=stage_reports,
            feasibility=Feasibility(decision=decision, confidence=confidence, summary=summary),
            compliance=compliance.compliance,
            checklist=checklist,
            citations=citations,
            disclaimers=service_helpers.DISCLAIMER_TEXT,
            follow_up_questions=deduped_follow_up,
            warnings=warnings,
            analysis_unavailable=unavailable,
        )

    def _unsupported_jurisdiction_result(
        self,
        *,
        context: PipelineContext,
        intake,
        jurisdiction_name: str | None,
        analysis_provider_name: str,
        retrieval_provider_name: str,
        embedding_provider_name: str,
        recorder: PipelineTraceRecorder,
    ) -> AnalyzeResult:
        from app import services as service_helpers

        stage_reports = self.report_tool.build_initial_stage_reports(
            intake=intake,
            district=context.district,
            jurisdiction_name=jurisdiction_name,
        )
        stage_reports.append(
            PipelineStageReport(
                key="retrieval",
                label="Retrieve Sources",
                status="skipped",
                headline="Skipped source retrieval because this jurisdiction is not currently supported.",
                details=["No source coverage is configured for this jurisdiction."],
            )
        )
        compliance = self.compliance_tool.analyze(context, service_helpers.get_analysis_provider(), [])
        stage_reports.append(
            PipelineStageReport(
                key="compliance",
                label="Analyze Compliance",
                status="skipped",
                headline=compliance.summary,
                details=["Decision: unknown", "Confidence: 0.30"],
            )
        )
        checklist = self.report_tool.build_checklist(citations=[], permits_override=[])
        stage_reports.append(
            PipelineStageReport(
                key="checklist",
                label="Generate Checklist",
                status="completed",
                headline="Prepared fallback steps for checking this property with the planning office.",
                details=[f"Checklist steps: {len(checklist.steps)}"],
            )
        )
        validation = CitationValidationResult(
            valid=False,
            citation_coverage=0.0,
            unsupported_claims=["The requested jurisdiction is not currently supported."],
            invalid_citation_ids=[],
            confidence_adjustment="downgrade_low_confidence",
            warnings=[],
            jurisdiction_id=context.jurisdiction_id,
        )
        warnings = [
            f"{jurisdiction_name or 'This jurisdiction'} is not currently supported.",
            "Human-in-the-loop fallback: contact the local planning office before acting.",
            *compliance.warnings,
        ]
        recorder.record("retrieval", "skipped", {"reason": "unsupported_jurisdiction"})
        recorder.record("compliance", "skipped", {"reason": "unsupported_jurisdiction"})
        recorder.record("citation_validation", "warning", {"citation_coverage": 0.0})
        recorder.record("report", "completed")

        return AnalyzeResult(
            status="low_confidence",
            trace_id=context.trace_id,
            pipeline=PipelineMetadata(
                version=PIPELINE_VERSION,
                prompt_version=PROMPT_VERSION,
                provider=analysis_provider_name,
                rag_provider=retrieval_provider_name,
                embedding_provider=embedding_provider_name,
                trace_id=context.trace_id,
            ),
            trust_indicators=self._build_trust_indicators(
                context=context,
                source_readiness=None,
                source_store=None,
                citation_count=0,
            ),
            citation_validation=validation,
            pipeline_stages=stage_reports,
            agents=stage_reports,
            feasibility=Feasibility(
                decision="unknown",
                confidence=0.3,
                summary=compliance.summary,
            ),
            compliance=compliance.compliance,
            checklist=checklist,
            citations=[],
            disclaimers=service_helpers.DISCLAIMER_TEXT,
            follow_up_questions=[
                "Contact the local planning office for zoning district and permit path confirmation."
            ],
            warnings=warnings,
        )

    def _build_trust_indicators(
        self,
        *,
        context: PipelineContext,
        source_readiness,
        source_store,
        citation_count: int,
    ) -> TrustIndicators:
        from app.rag.vector_store import get_vector_index_status
        from app.storage import store

        settings = get_settings()
        # A partial index should lower displayed trust, not read as fully ready.
        vector_status = get_vector_index_status(
            settings,
            expected_chunk_count=(
                source_readiness.chunk_count if source_readiness is not None else None
            ),
        )
        source_count = source_readiness.source_count if source_readiness is not None else 0
        source_index_ready = source_readiness.index_ready if source_readiness is not None else False
        vector_readiness = (
            source_index_ready
            if settings.vector_provider == "none"
            else bool(source_index_ready and vector_status.ready)
        )
        timestamp_store = source_store or store
        last_source_update = (
            timestamp_store.get_latest_audit_timestamp("source.reindex.completed")
            or timestamp_store.get_latest_audit_timestamp("source.index.auto_reindex.completed")
            or timestamp_store.get_latest_audit_timestamp("source.import.completed")
            or timestamp_store.get_latest_audit_timestamp("source.seed.completed")
        )

        return TrustIndicators(
            jurisdiction_analyzed=bool(context.jurisdiction_id)
            and context.jurisdiction_supported is not False,
            jurisdiction_supported=context.jurisdiction_supported,
            jurisdiction_name=context.jurisdiction_name,
            zoning_district=context.district,
            zoning_code=context.zoning_code,
            district_confidence=context.district_confidence,
            district_source=context.district_method,
            source_count=source_count,
            citation_count=citation_count,
            vector_readiness=vector_readiness,
            last_source_update=last_source_update,
        )
