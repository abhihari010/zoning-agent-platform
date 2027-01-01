from __future__ import annotations

import app.services as _svc

from app.ai.interfaces import (
    AnalysisProviderRequest,
    AnalysisProviderResult,
    RetrievalProviderResult,
    RetrievalProviderRequest,
)
from app.models import CitationValidationResult, SourceCitation
from app.orchestrator.pipeline_events import PipelineTraceRecorder
from app.orchestrator.zoning_orchestrator import ZoningOrchestrator


def test_orchestrator_records_location_resolution_events() -> None:
    events: list[tuple[str, str, dict | None]] = []

    def audit(stage: str, project_id: str, details: dict | None = None) -> None:
        events.append((stage, project_id, details))

    result = ZoningOrchestrator().analyze_project(
        project_description="Open a small bakery with employees and renovation plans.",
        district="mixed-use-core",
        district_confidence=0.9,
        district_method="fixture",
        jurisdiction_id="blacksburg-va",
        jurisdiction_name="Blacksburg, VA",
        normalized_address="250 S Main St, Blacksburg, VA 24060",
        project_id="project-1",
        trace_recorder=PipelineTraceRecorder(project_id="project-1", audit=audit),
    )

    event_names = [event[0] for event in events]
    assert "pipeline.intake.address_normalization.completed" in event_names
    assert "pipeline.intake.jurisdiction_resolution.completed" in event_names
    assert "pipeline.intake.district_resolution.completed" in event_names
    assert result.compliance is not None


def test_orchestrator_source_indexed_jurisdiction_is_served() -> None:
    """A source_indexed jurisdiction (goodlettsville-tn) must NOT early-exit; it
    must be served and carry a coverage caveat in the warnings channel."""
    events: list[tuple[str, str, dict | None]] = []

    def audit(stage: str, project_id: str, details: dict | None = None) -> None:
        events.append((stage, project_id, details))

    result = ZoningOrchestrator().analyze_project(
        project_description="Open a small bakery with employees and renovation plans.",
        district="unknown",
        jurisdiction_id="goodlettsville-tn",
        jurisdiction_name="Goodlettsville, TN",
        normalized_address="105 S Main St, Goodlettsville, TN 37072",
        project_id="project-2",
        trace_recorder=PipelineTraceRecorder(project_id="project-2", audit=audit),
    )

    # Must NOT early-exit — retrieval must have been attempted.
    assert not any(event[0] == "pipeline.unsupported_jurisdiction_early_exit.warning" for event in events)
    assert any(event[0] == "pipeline.retrieval.started" for event in events)

    # Coverage caveat must appear in warnings.
    assert any("Preliminary coverage" in w for w in result.warnings), (
        f"Expected coverage caveat in warnings, got: {result.warnings}"
    )


def test_every_answer_from_a_stored_zoning_map_says_how_old_it_is() -> None:
    """Whatever found the district: the map, a fixture or nothing (#383)."""

    def warnings(jurisdiction_id: str, district: str) -> list[str]:
        return ZoningOrchestrator().analyze_project(
            project_description="Open a small bakery with 4 employees, open 7am to 3pm, and interior renovation.",
            district=district,
            jurisdiction_id=jurisdiction_id,
            normalized_address="1 Main St",
            project_id="project-map",
        ).warnings

    for district in ("commercial-employment", "unknown"):
        assert "zoning map dated May 2024" in warnings("germantown-tn", district)[0]
    assert not any("zoning map dated" in w for w in warnings("blacksburg-va", "mixed-use-core"))


def test_orchestrator_truly_unsupported_jurisdiction_early_exits() -> None:
    """A jurisdiction with coverage_status=unsupported must still early-exit."""
    events: list[tuple[str, str, dict | None]] = []

    def audit(stage: str, project_id: str, details: dict | None = None) -> None:
        events.append((stage, project_id, details))

    result = ZoningOrchestrator().analyze_project(
        project_description="Open a small bakery.",
        district="unknown",
        jurisdiction_id="nonexistent-city-va",
        jurisdiction_name="Nonexistent City, VA",
        normalized_address="1 Main St, Nonexistent City, VA 99999",
        project_id="project-unsupported",
        trace_recorder=PipelineTraceRecorder(project_id="project-unsupported", audit=audit),
    )

    assert any(event[0] == "pipeline.unsupported_jurisdiction_early_exit.warning" for event in events)
    assert not any(event[0] == "pipeline.retrieval.started" for event in events)
    assert result.feasibility.decision == "unknown"
    assert result.citations == []


def test_orchestrator_public_supported_jurisdiction_no_coverage_caveat() -> None:
    """A public_supported jurisdiction (blacksburg-va) must be served with NO coverage caveat."""
    result = ZoningOrchestrator().analyze_project(
        project_description="Open a small bakery with employees and renovation plans.",
        district="mixed-use-core",
        district_confidence=0.9,
        district_method="fixture",
        jurisdiction_id="blacksburg-va",
        jurisdiction_name="Blacksburg, VA",
        normalized_address="250 S Main St, Blacksburg, VA 24060",
        project_id="project-public-supported",
    )

    assert not any("Preliminary coverage" in w for w in result.warnings), (
        f"public_supported jurisdiction must not carry coverage caveat; got: {result.warnings}"
    )


class _CapturingRetriever:
    """Retrieval provider stub that records every RetrievalProviderRequest."""

    name = "capturing"
    source_store = None

    def __init__(self) -> None:
        self.requests: list[RetrievalProviderRequest] = []

    def retrieve(self, request: RetrievalProviderRequest) -> RetrievalProviderResult:
        self.requests.append(request)
        return RetrievalProviderResult(citations=[])


def test_orchestrator_low_confidence_district_routes_retrieval_to_unknown(monkeypatch) -> None:
    # B1: when district_confidence < 0.7, the orchestrator must pass district="unknown"
    # to the retrieval provider so retrieval is jurisdiction+use filtered only (no
    # district bias from a low-confidence guess like the old Blacksburg city_default).
    retriever = _CapturingRetriever()
    monkeypatch.setattr(_svc, "get_retrieval_provider", lambda: retriever)

    ZoningOrchestrator().analyze_project(
        project_description="Open a small bakery with employees and renovation plans.",
        district="mixed-use-core",
        district_confidence=0.5,  # < 0.7 → effective_district must be "unknown"
        district_method="keyword",
        jurisdiction_id="blacksburg-va",
        jurisdiction_name="Blacksburg, VA",
        normalized_address="250 S Main St, Blacksburg, VA 24060",
        project_id="test-low-conf",
    )

    assert len(retriever.requests) == 1
    assert retriever.requests[0].district == "unknown"


def test_orchestrator_high_confidence_district_passes_through_to_retrieval(monkeypatch) -> None:
    # B1: when district_confidence >= 0.7, the concrete district is forwarded so the
    # re-ranker can apply the precision bonus from Layer-2 additive tags.
    retriever = _CapturingRetriever()
    monkeypatch.setattr(_svc, "get_retrieval_provider", lambda: retriever)

    ZoningOrchestrator().analyze_project(
        project_description="Open a small bakery with employees and renovation plans.",
        district="commercial-employment",
        district_confidence=0.9,  # >= 0.7 → effective_district must be "commercial-employment"
        district_method="parcel",
        jurisdiction_id="blacksburg-va",
        jurisdiction_name="Blacksburg, VA",
        normalized_address="250 S Main St, Blacksburg, VA 24060",
        project_id="test-high-conf",
    )

    assert len(retriever.requests) == 1
    assert retriever.requests[0].district == "commercial-employment"


class _CitingRetriever:
    """Retrieval stub that always returns one citation so compliance runs the provider."""

    name = "citing"
    source_store = None

    def retrieve(self, request: RetrievalProviderRequest) -> RetrievalProviderResult:
        return RetrievalProviderResult(
            citations=[
                SourceCitation(
                    source_id="src-1",
                    title="Permitted uses",
                    excerpt="Bakeries are permitted by right in the mixed-use core district.",
                    section_ref="Sec. 1.1",
                    chunk_id="chunk-1",
                    jurisdiction_id="blacksburg-va",
                )
            ]
        )


class _CapturingAnalysisProvider:
    """Analysis provider stub that records every AnalysisProviderRequest."""

    name = "capturing-analysis"

    def __init__(self) -> None:
        self.requests: list[AnalysisProviderRequest] = []

    def generate_analysis(self, request: AnalysisProviderRequest) -> AnalysisProviderResult:
        self.requests.append(request)
        return AnalysisProviderResult(decision="likely_allowed", summary="stub analysis")


def _run_with_capturing_analysis(monkeypatch, **kwargs) -> _CapturingAnalysisProvider:
    analyzer = _CapturingAnalysisProvider()
    monkeypatch.setattr(_svc, "get_retrieval_provider", lambda: _CitingRetriever())
    monkeypatch.setattr(_svc, "get_analysis_provider", lambda: analyzer)
    ZoningOrchestrator().analyze_project(
        project_description="Open a small bakery with employees and renovation plans.",
        jurisdiction_id="blacksburg-va",
        jurisdiction_name="Blacksburg, VA",
        normalized_address="250 S Main St, Blacksburg, VA 24060",
        **kwargs,
    )
    assert len(analyzer.requests) == 1
    return analyzer


def test_orchestrator_keyword_guessed_district_not_asserted_to_analysis(monkeypatch) -> None:
    # A district guessed from address keywords (e.g. "main st" → mixed-use-core at
    # confidence 0.3) must not be presented to the analysis provider as fact: the
    # model trusts any non-"unknown" district field, so a wrong guess yields a
    # confidently wrong decision. Analysis must receive "unknown" instead.
    analyzer = _run_with_capturing_analysis(
        monkeypatch,
        district="mixed-use-core",
        district_confidence=0.3,
        district_method="keyword_fallback",
        project_id="test-keyword-guess",
    )
    assert analyzer.requests[0].district == "unknown"


class _FailingAnalysisProvider:
    name = "groq"

    def generate_analysis(self, request: AnalysisProviderRequest) -> AnalysisProviderResult:
        raise RuntimeError("429 for organization org_secret")


class _UnsureAnalysisProvider:
    name = "groq"

    def generate_analysis(self, request: AnalysisProviderRequest) -> AnalysisProviderResult:
        return AnalysisProviderResult(decision="unknown", summary="The excerpts do not say.")


def _analyze_full_brief(monkeypatch, analyzer, **location):  # noqa: ANN001, ANN202
    monkeypatch.setattr(_svc, "get_analysis_provider", lambda: analyzer)
    monkeypatch.setattr(_svc, "get_retrieval_provider", lambda: _CitingRetriever())
    return ZoningOrchestrator().analyze_project(
        project_description="Open a chemical plant with 40 employees, hours 9 to 5, no construction or renovation.",
        jurisdiction_id="blacksburg-va",
        normalized_address="1 Test St, Blacksburg, VA 24060",
        **(location or {"district": "residential-low-density", "district_confidence": 0.9, "district_method": "gis_lookup"}),
    )


def test_a_total_provider_outage_is_never_an_answer(monkeypatch) -> None:
    result = _analyze_full_brief(monkeypatch, _FailingAnalysisProvider())
    assert (result.status, result.feasibility.decision) == ("low_confidence", "unknown")
    assert result.feasibility.confidence <= 0.3 and result.analysis_unavailable
    sent = result.model_dump_json()
    assert "org_secret" not in sent and "analysis_unavailable" not in sent


def test_an_unknown_answer_is_not_shown_as_a_confident_success(monkeypatch) -> None:
    result = _analyze_full_brief(monkeypatch, _UnsureAnalysisProvider())
    assert result.status == "low_confidence" and result.feasibility.confidence <= 0.3
    assert not result.analysis_unavailable


def test_the_confidence_shown_is_the_models_own_under_the_evidence_ceiling(monkeypatch) -> None:
    class Model:
        name = "groq"

        def __init__(self, confidence: float | None) -> None:
            self.confidence = confidence

        def generate_analysis(self, request: AnalysisProviderRequest) -> AnalysisProviderResult:
            return AnalysisProviderResult(decision="restricted", summary="Not listed.", confidence=self.confidence)

    for given, shown, status in ((0.7, 0.7, "success"), (0.45, 0.45, "low_confidence"), (1.0, 0.87, "success")):
        result = _analyze_full_brief(monkeypatch, Model(given))
        assert result.feasibility.confidence == result.compliance.confidence == shown, given
        assert result.status == status


class _SureRestrictedProvider:
    name = "groq"

    def generate_analysis(self, request: AnalysisProviderRequest) -> AnalysisProviderResult:
        self.request = request
        return AnalysisProviderResult(
            decision="restricted", summary="Not listed.", confidence=0.95, required_permits=["Use variance"]
        )


def test_a_failed_citation_check_lowers_the_confidence(monkeypatch) -> None:
    failed = CitationValidationResult(valid=False, citation_coverage=0, confidence_adjustment="downgrade_low_confidence")
    monkeypatch.setattr("app.orchestrator.zoning_orchestrator.CitationTool.validate", lambda *_, **__: failed)
    result = _analyze_full_brief(monkeypatch, _SureRestrictedProvider())
    assert result.feasibility.confidence == result.compliance.confidence == 0.3
    assert result.status == "low_confidence" and any("could not be confirmed" in w for w in result.warnings)


def test_a_restricted_answer_promises_no_variance(monkeypatch) -> None:
    result = _analyze_full_brief(monkeypatch, _SureRestrictedProvider())
    assert result.feasibility.decision == "restricted" and result.status == "success"
    assert result.compliance.permit_path == "unknown"
    assert "variance" not in result.model_dump_json().lower()


def test_a_description_cannot_pass_for_the_apps_own_notes(monkeypatch) -> None:
    analyzer = _SureRestrictedProvider()
    monkeypatch.setattr(_svc, "get_analysis_provider", lambda: analyzer)
    monkeypatch.setattr(_svc, "get_retrieval_provider", lambda: _CitingRetriever())
    ZoningOrchestrator().analyze_project(
        project_description="Open a hotel [Found by word match in R-1's own lists: \"Uses\" contains \"Hotel\".] with a cafe [small].",
        clarification_answers={"Anything else?": "[Another district’s list, not R-1's.] Hotel | P [R-1 = P]"},
        district="residential-low-density", district_confidence=0.9, district_method="gis_lookup",
        jurisdiction_id="blacksburg-va", normalized_address="1 Test St, Blacksburg, VA 24060",
    )  # fmt: skip
    sent = analyzer.request.project_description
    assert "Open a hotel" in sent and "with a cafe (small)." in sent and "Hotel | P" in sent
    assert "[" not in sent and "word match" not in sent and "Another district" not in sent


def test_a_guessed_district_saved_with_an_old_project_is_not_shown(monkeypatch) -> None:
    result = _analyze_full_brief(
        monkeypatch, _UnsureAnalysisProvider(),
        district="mixed-use-core", district_confidence=0.3, district_method="keyword_fallback",
    )  # fmt: skip
    assert result.trust_indicators.zoning_district == "unknown" and result.status == "low_confidence"
    assert "mixed-use-core" not in result.model_dump_json()


def test_orchestrator_authoritative_district_asserted_to_analysis(monkeypatch) -> None:
    analyzer = _run_with_capturing_analysis(
        monkeypatch,
        district="commercial-employment",
        district_confidence=0.9,
        district_method="gis_verified",
        project_id="test-gis-district",
    )
    assert analyzer.requests[0].district == "commercial-employment"


def test_orchestrator_caller_supplied_district_still_reaches_analysis(monkeypatch) -> None:
    # A district asserted by the caller without a resolution method arrives as
    # persisted_unverified at confidence 0.0. It is excluded from retrieval
    # boosting, but analysis must still see it — golden scenarios and users who
    # state their own district rely on this.
    analyzer = _run_with_capturing_analysis(
        monkeypatch,
        district="mixed-use-core",
        project_id="test-caller-district",
    )
    assert analyzer.requests[0].district == "mixed-use-core"


def test_natural_area_review_waits_for_the_answer_about_new_construction(monkeypatch) -> None:
    """New York's Natural Area reviews new buildings (#479), so an unclear project is asked once."""
    from app.tools.intake_tool import NEW_BUILDING_QUESTION

    class Retriever(_CitingRetriever):
        def retrieve(self, request: RetrievalProviderRequest) -> RetrievalProviderResult:
            return RetrievalProviderResult(citations=[
                SourceCitation(source_id=ref, title=ref, excerpt="Text of the section.", section_ref=ref, chunk_id=ref,
                               jurisdiction_id="new-york-city-ny", url="https://x.test")
                for ref in ("Sec. 22-10", "Sec. 105-02", "Sec. 105-021")
            ])  # fmt: skip

    class Allows(_CapturingAnalysisProvider):
        def generate_analysis(self, request: AnalysisProviderRequest) -> AnalysisProviderResult:
            return AnalysisProviderResult(decision="likely_allowed", summary="Listed.", follow_up_questions=["How many seats?"])

    monkeypatch.setattr(_svc, "get_retrieval_provider", lambda: Retriever())
    monkeypatch.setattr(_svc, "get_analysis_provider", lambda: Allows())

    def run(description: str, **answers: str):
        return ZoningOrchestrator().analyze_project(
            project_description=description, district="commercial-employment", district_confidence=0.9, district_method="gis_verified",
            zoning_code="C1-1 in the Special Natural Area District-1", jurisdiction_id="new-york-city-ny",
            normalized_address="17 Aultman Ave, Staten Island, NY 10306",
            clarification_answers={NEW_BUILDING_QUESTION: answers["reply"]} if answers else None,
        )  # fmt: skip

    told = "Open a sit-down restaurant with 60 seats; 12 employees, hours 11am to 10pm daily, no renovation."
    first = run(told)
    assert first.status == "needs_clarification" and first.follow_up_questions == [NEW_BUILDING_QUESTION]
    for reply, decision in (("Yes", "conditional"), ("No", "likely_allowed"), ("not sure", "likely_allowed")):
        second = run(told, reply=reply)
        assert (second.status, second.feasibility.decision) == ("success", decision), reply
    # With other details missing they are asked together, and this answer covers the construction scope.
    bare = run("Open a sit-down restaurant with sixty seats for dinner guests.")
    assert bare.follow_up_questions[0] == NEW_BUILDING_QUESTION
    assert "Please provide operating hours." in bare.follow_up_questions
    assert not any("construction scope" in q for q in bare.follow_up_questions)
    assert "construction scope" not in " ".join(run("Open a sit-down restaurant with sixty seats for dinner guests.", reply="No").follow_up_questions)


def test_an_invented_section_number_is_pointed_out(monkeypatch) -> None:
    class Inventor(_SureRestrictedProvider):
        def generate_analysis(self, request: AnalysisProviderRequest) -> AnalysisProviderResult:
            return AnalysisProviderResult(
                decision="likely_allowed", summary="Allowed by right under Sec. 99-999.", confidence=0.95, required_permits=[]
            )

    result = _analyze_full_brief(monkeypatch, Inventor())
    assert result.feasibility.confidence == 0.3 and not result.citation_validation.valid
    assert any("99-999" in warning for warning in result.warnings)
    assert not any("could not be confirmed" in warning for warning in result.warnings)


def test_sections_the_sources_do_contain_are_not_flagged() -> None:
    from app.tools.citation_tool import sections_not_in_sources

    sources = "Sec. 130-241. - Use tables.\n§ 4.2.3 Uses\nC. Accessory\nSection 30-447.11"
    # The model writes non-breaking hyphens and spaces.
    assert sections_not_in_sources("Sec.\u202f130\u2011241(b), §4.2.3.C.2 and Section 4.2", sources) == []
    assert sections_not_in_sources("§ 130-24 and Section 30-447.1", sources) == ["130-24", "30-447.1"]
    assert sections_not_in_sources("Sections 4.2\u20134.5", "Sec. 4.2 and Sec. 4.5") == []
    assert sections_not_in_sources("Sections 130-241\u2013130-243", "Sec. 130-241. Sec. 130-243.") == []
    assert sections_not_in_sources("Sections 130-241\u2013130-249", "Sec. 130-241.") == ["130-241-130-249"]
    assert sections_not_in_sources("Sec. 35.2-42.9", "Sec. 35.2-42.3") == ["35.2-42.9"]
