from __future__ import annotations

import json
from dataclasses import dataclass

from app.ai.deterministic_provider import DeterministicAnalysisProvider
from app.ai.interfaces import AnalysisProviderRequest, AnalysisProviderResult
from app.ai.local_model_provider import COMPLIANCE_SCHEMA_JSON
from app.models import ComplianceFinding, ComplianceResult, SourceChunk, SourceCitation
from app.orchestrator.pipeline_context import PipelineContext
from app.prompts import PromptRenderer
from app.tools.compliance_tool import ComplianceTool


def _chunk(chunk_id: str = "chunk-1") -> SourceChunk:
    return SourceChunk(
        chunk_id=chunk_id,
        source_id="source-1",
        title="Zoning Rule",
        chunk_text="Food service uses may require zoning review and parking review.",
        chunk_index=0,
        source_text_hash="a" * 64,
        section_ref="Sec 1",
        jurisdiction_id="blacksburg-va",
        districts=["mixed-use-core"],
        uses=["food_service"],
    )


def _citation(chunk_id: str | None = "chunk-1") -> SourceCitation:
    return SourceCitation(
        source_id="source-1",
        title="Zoning Rule",
        excerpt="Food service uses may require zoning review and parking review.",
        section_ref="Sec 1",
        chunk_id=chunk_id,
        jurisdiction_id="blacksburg-va",
    )


def test_deterministic_compliance_returns_structured_result() -> None:
    result = DeterministicAnalysisProvider().generate_analysis(
        AnalysisProviderRequest(
            project_description="Convert garage to bakery with employees and renovation plans.",
            district="mixed-use-core",
            citation_excerpts=["Food service uses may require review."],
            missing_fields=[],
            chunks=[_chunk()],
            inferred_use="food_service",
        )
    )

    assert result.compliance is not None
    assert result.compliance.feasibility == "conditional"
    assert result.compliance.confidence == 0.5
    assert result.compliance.citation_chunk_ids == ["chunk-1"]


def test_no_citations_caps_confidence() -> None:
    result = ComplianceTool().analyze(
        PipelineContext(
            project_description="Open a bakery.",
            combined_description="Open a bakery.",
            district="mixed-use-core",
        ),
        DeterministicAnalysisProvider(),
        [],
    )

    assert result.compliance is not None
    assert result.compliance.feasibility == "unknown"
    assert result.compliance.confidence <= 0.3
    assert result.warnings


def test_invalid_citation_ids_rejected() -> None:
    @dataclass
    class FakeProvider:
        name: str = "fake"

        def generate_analysis(self, request: AnalysisProviderRequest) -> AnalysisProviderResult:
            compliance = ComplianceResult(
                feasibility="feasible",
                confidence=0.9,
                summary="Looks feasible.",
                findings=[
                    ComplianceFinding(
                        category="permitted_use",
                        status="compliant",
                        summary="Allowed.",
                        citation_ids=["fake-id"],
                        confidence=0.9,
                    )
                ],
                required_permits=["Zoning permit"],
                permit_path="by-right",
                warnings=[],
                unresolved_questions=[],
                citation_chunk_ids=["fake-id"],
            )
            return AnalysisProviderResult(
                decision="likely_allowed",
                summary="Looks feasible.",
                required_permits=["Zoning permit"],
                compliance=compliance,
            )

    result = ComplianceTool().analyze(
        PipelineContext(
            project_description="Open a bakery.",
            combined_description="Open a bakery.",
            district="mixed-use-core",
        ),
        FakeProvider(),
        [_citation("chunk-1")],
    )

    assert result.compliance is not None
    assert result.compliance.citation_chunk_ids == []
    assert result.compliance.findings[0].citation_ids == []
    assert any("Invalid citation IDs" in warning for warning in result.warnings)
    assert result.compliance.confidence <= 0.3


def test_compliance_uses_real_evidence_chunks() -> None:
    captured: dict = {}

    @dataclass
    class FakeProvider:
        name: str = "fake"

        def generate_analysis(self, request: AnalysisProviderRequest) -> AnalysisProviderResult:
            captured["chunk_ids"] = [chunk.chunk_id for chunk in request.chunks]
            compliance = ComplianceResult(
                feasibility="conditional",
                confidence=0.7,
                summary="Needs review.",
                findings=[
                    ComplianceFinding(
                        category="parking",
                        status="conditional",
                        summary="Parking review required.",
                        citation_ids=["real-chunk"],
                        confidence=0.7,
                    )
                ],
                required_permits=["Zoning review"],
                permit_path="special_use_permit",
                warnings=[],
                unresolved_questions=[],
                citation_chunk_ids=["real-chunk"],
            )
            return AnalysisProviderResult(
                decision="conditional",
                summary="Needs review.",
                required_permits=["Zoning review"],
                compliance=compliance,
            )

    real_chunk = _chunk("real-chunk")
    result = ComplianceTool().analyze(
        PipelineContext(
            project_description="Open a bakery.",
            combined_description="Open a bakery.",
            district="mixed-use-core",
        ),
        FakeProvider(),
        [_citation("real-chunk")],
        [real_chunk],
    )

    assert captured["chunk_ids"] == ["real-chunk"]
    assert result.compliance is not None
    assert result.compliance.citation_chunk_ids == ["real-chunk"]


def test_prompt_renderer_loads_templates() -> None:
    rendered = PromptRenderer().render(
        "compliance_synthesis.md",
        project_description="Open a bakery.",
        district="mixed-use-core",
        district_code="MXC-1",
        inferred_use="food_service",
        chunks_json="[]",
        compliance_schema_json="{}",
    )

    assert "Open a bakery." in rendered
    assert "mixed-use-core" in rendered
    assert "MXC-1" in rendered


def test_compliance_schema_is_valid_json() -> None:
    payload = json.loads(COMPLIANCE_SCHEMA_JSON)

    assert "feasibility" in payload
    assert "findings" in payload


class _CapturingProvider:
    """Records the request the tool built instead of calling a model."""

    name = "capture"

    def __init__(self) -> None:
        self.request: AnalysisProviderRequest | None = None

    def generate_analysis(self, request: AnalysisProviderRequest) -> AnalysisProviderResult:
        self.request = request
        return AnalysisProviderResult(decision="likely_allowed", summary="ok")


def _analyze_with(provider: _CapturingProvider, *, district_override: str | None) -> None:
    ComplianceTool().analyze(
        PipelineContext(
            project_description="Open a bakery.",
            combined_description="Open a bakery.",
            district="mixed-use-core",
            zoning_code="MXC-1",
        ),
        provider,
        [_citation()],
        [_chunk()],
        district_override=district_override,
    )


def test_analysis_request_carries_the_parcel_district_code() -> None:
    provider = _CapturingProvider()

    _analyze_with(provider, district_override=None)

    assert provider.request is not None
    assert provider.request.district_code == "MXC-1"


def test_analysis_request_drops_the_code_when_the_district_is_suppressed() -> None:
    # The orchestrator passes district_override="unknown" when it does not trust the
    # district guess. Sending the code anyway would hand the model a certainty the
    # pipeline explicitly decided it does not have.
    provider = _CapturingProvider()

    _analyze_with(provider, district_override="unknown")

    assert provider.request is not None
    assert provider.request.district_code is None


def _natural_area_answer(decision: str, *, scope: str | None = "new_construction", code: str | None = None,
                         refs: tuple[str, ...] = ("Sec. 105-02", "Sec. 105-021"), fail: bool = False,
                         permits: tuple[str, ...] = ()):  # fmt: skip
    from app.ai.interfaces import AnalysisProviderResult
    from app.models import IntakeResult, SourceCitation
    from app.orchestrator.pipeline_context import PipelineContext
    from app.tools.compliance_tool import ComplianceTool

    class Model:
        name = "groq"

        def generate_analysis(self, request):  # noqa: ANN001
            if fail:
                raise RuntimeError("provider down")
            return AnalysisProviderResult(decision=decision, summary="Listed as-of-right.", required_permits=list(permits))

    citations = [
        SourceCitation(chunk_id=ref, jurisdiction_id="new-york-city-ny", url="https://x.test", source_id=ref, title=ref, excerpt="Text of the section.", section_ref=ref)
        for ref in ("Sec. 22-10", *refs)
    ]  # fmt: skip
    context = PipelineContext(
        project_description="Build a house", combined_description="Build a house", district="residential-low-density",
        zoning_code=code or "R1-1 in the Special Natural Area District-1", jurisdiction_id="new-york-city-ny",
    )  # fmt: skip
    context.intake = IntakeResult(construction_scope=scope)
    return ComplianceTool().analyze(context, Model(), citations)


def test_new_building_where_the_district_reviews_each_one_is_conditional() -> None:
    """New York's Natural Area (#479): the model answered "allowed" about 1 time in 6."""
    result = _natural_area_answer("likely_allowed")
    assert result.decision == result.compliance.feasibility == "conditional"
    assert "105-02)" in result.summary and "105-021" in result.summary and "10,000 square feet" in result.summary
    assert {"Sec. 105-02", "Sec. 105-021"} <= set(result.compliance.citation_chunk_ids)
    assert result.summary == result.compliance.summary


def test_new_building_review_leaves_every_other_answer_alone() -> None:
    for decision in ("restricted", "unknown", "conditional"):
        result = _natural_area_answer(decision)
        assert result.decision == decision and result.summary == "Listed as-of-right."
    # An existing building, another district, or the sections not retrieved.
    assert _natural_area_answer("likely_allowed", scope="interior_work").decision == "likely_allowed"
    assert _natural_area_answer("likely_allowed", code="R1-1").decision == "likely_allowed"
    assert _natural_area_answer("likely_allowed", refs=("Sec. 105-02",)).decision == "likely_allowed"


def test_new_building_review_also_covers_the_deterministic_fallback(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr("app.tools.compliance_tool.deterministic_feasibility", lambda *_: ("likely_allowed", "Fits."))
    assert _natural_area_answer("", fail=True).decision == "conditional"


def test_new_building_review_is_listed_with_the_permits_whoever_decided() -> None:
    own_words = ("City Planning Commission approval", "Building permit")
    for decision in ("likely_allowed", "conditional"):
        result = _natural_area_answer(decision, permits=own_words)
        assert result.permits_override == ["City Planning Commission review unless exempt (Sec. 105-02 and 105-021)", "Building permit"]
        assert result.compliance.permit_path == "city_planning_commission_review"
    assert _natural_area_answer("restricted", permits=own_words).permits_override == list(own_words)


def test_new_building_review_asks_when_the_project_does_not_say() -> None:
    from app.tools.intake_tool import NEW_BUILDING_QUESTION

    asked, unsure = (_natural_area_answer("likely_allowed", scope=scope) for scope in (None, "unsure"))
    assert asked.required_question == NEW_BUILDING_QUESTION and unsure.required_question is None  # asked once only
    for result in (asked, unsure):
        assert result.decision == "likely_allowed" and "would also need City Planning Commission review" in result.summary
        assert not result.permits_override
    for quiet in ({"scope": "interior_work"}, {"scope": "no_construction"}, {"scope": None, "code": "R1-1"}):
        result = _natural_area_answer("likely_allowed", **quiet)
        assert result.required_question is None and result.summary == "Listed as-of-right."
    assert _natural_area_answer("restricted", scope=None).required_question is None
