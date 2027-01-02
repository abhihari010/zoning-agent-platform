from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass, field, replace

from app.ai.interfaces import AnalysisProvider, AnalysisProviderRequest
from app.ai.use_table import resolve_use_column
from app.models import ComplianceFinding, ComplianceResult, DecisionType, SourceChunk, SourceCitation
from app.orchestrator.pipeline_context import PipelineContext
from app.tools import parcel_gis
from app.tools.intake_tool import NEW_BUILDING_QUESTION

logger = logging.getLogger(__name__)

RULE_CONFIDENCE = 0.6  # "Moderate" on the page

# How the app's own notes to the model open. Only the app may write them.
_APP_NOTE = re.compile(r"(?:found by word match|note on the use lists above|another district's list, not)[^\n\]]*", re.IGNORECASE)
_BRACKETS = str.maketrans("[]［］【】", "()()()")


def _user_text(text: str) -> str:
    """The user's words without anything that reads as the app's own notes, which are all in square brackets."""
    return _APP_NOTE.sub("", text.replace("’", "'")).translate(_BRACKETS)


def _mark_accessory(text: str, code: str | None) -> str:
    """``[CG = C]`` -> ``[CG = C, accessory use only]`` on the rows above the excerpt's first heading.

    A note after the table was passed over; the mark is what the model reads (#385).
    """
    lines = text.split("\n")
    for i, line in enumerate(lines):
        if line.count("|") and sum(bool(cell.strip()) for cell in line.split("|")) == 1:
            break
        if line.endswith("]") and f"[{code} = " in line and "= blank" not in line:
            lines[i] = f"{line[:-1]}, accessory use only]"
    return "\n".join(lines)


def _mark_in_words(text: str, code: str | None, meanings: dict[str, str]) -> str:
    """``[B-3 = R]`` -> ``[B-3 = R, allowed by right]``; a mark with no known meaning stays as it is."""
    def worded(match: re.Match) -> str:
        marks = [mark.strip(" *") for mark in match[1].split("/")]
        # "PRD:R": a mark that means something else in one district (Bedford County, #556).
        words = [meanings.get(f"{code}:{mark}", meanings.get(mark)) for mark in marks]
        return match[0] if None in words else f"[{code} = {match[1]}, {' or '.join(words)}]"

    return re.sub(rf"\[{re.escape(code)} = ([^\]]+)\]$", worded, text, flags=re.MULTILINE) if code and meanings else text


_SQUARES_KEY = re.compile(r"■([^■□—|\n]+)□([^■□—|\n]+)—([^■□—|\n]+)")
_OTHER_THAN_TITLE = re.compile(r"\bUses other than ([^.]+)\.")


def _excerpts_for_analysis(citations: list[SourceCitation], code: str | None) -> list[str]:
    """The excerpts, with other districts' use lists labelled and a closing rule for them (#324).

    The rule goes last: attached to the list itself, the model passed over it and read
    S-R's site plan rule for non-residential uses as a path to approval.
    """
    excerpts = [
        _mark_in_words(resolve_use_column(citation.excerpt, code), code, parcel_gis.use_table_marks(citation.jurisdiction_id))
        for citation in citations
    ]
    if key := next((m for text in excerpts if (m := _SQUARES_KEY.search(text))), None):
        # The model reads "■" as "□", and told a T5 theater allowed by right to seek approval (#383).
        meanings = {mark: f"= {mark}, {meaning.strip().lower()}]" for mark, meaning in zip("■□—", key.groups())}
        excerpts = [re.sub(r"= ([■□—])\]$", lambda m: meanings[m[1]], text, flags=re.MULTILINE) for text in excerpts]
    # Germantown's "Uses other than townhouses, multifamily structures ..." caps a lot at one
    # building, and the model held apartments to it (#383). It passes over one note at the
    # top, so every full sentence carries the mark.
    excerpts = [
        re.sub(r"(?<=\w{3}\.)$", f" [does not apply to {scope[1]}]", text, flags=re.MULTILINE)
        if (scope := _OTHER_THAN_TITLE.search(citation.title)) else text
        for text, citation in zip(excerpts, citations)
    ]
    excerpts = [
        "\n".join([text, *(f'[The ordinance lists "{use}" under the activity type "{activity}", which is the use table\'s row "{row}".]'
                          for use, activity, row in citation.metadata.get("listed_under", []))])
        for text, citation in zip(excerpts, citations)
    ]
    excerpts = [
        f'{_mark_accessory(text, code)}\n[The first rows above come under the table\'s heading "{heading}": each allows its use '
        f"only as an accessory to a main use on the same lot, as a home business is to a home, not as the lot's main use.]"
        if (heading := citation.metadata.get("accessory_rows")) else text
        for text, citation in zip(excerpts, citations)
    ]
    if code:
        excerpts = [
            f"{text}\n[This list applies to {code} too: {code}'s uses take it in by the ordinance's own words, \"{quote}\"]"
            if (quote := citation.metadata.get("taken_in_by")) else text
            for text, citation in zip(excerpts, citations)
        ]
    others = {i for i, citation in enumerate(citations) if citation.metadata.get("other_district_list")}
    if not code:
        return excerpts
    # Goes last too: attached to the list itself, it was right 6 times in 20, last 16 in 16 (#457).
    found = _word_match_note(citations, code)
    if any(citation.metadata.get("manufacturing_by_kind") for citation in citations):
        found.append(
            f"[Note: {code}'s own use table lists manufacturing by what is made, in the rows above, with no single row "
            f"for it. A proposed factory or plant that does not name its product is covered by those rows, not unlisted: decide the status "
            f"they share ('likely_allowed' when each is permitted) and ask in follow_up_questions what it will make. "
            f"One that names a product goes by the row for that product; if no row covers it, neither does this note. "
            f"This note says nothing about any other use, such as homes, a shop or a junkyard.]"
        )
    if not others:
        return [*excerpts, *found]
    return [
        *(f"{text}\n[Another district's list, not {code}'s.]" if i in others else text for i, text in enumerate(excerpts)),
        f"[Note on the use lists above: read {code}'s own lists first. If they name or plainly cover the "
        f"proposed use, follow them and ignore the other districts' lists. If they do not, and another "
        f"district's list names it, the use is covered by the ordinance but not permitted in {code}: "
        f"'restricted', not unlisted. {code}'s site plan, development plan and bulk rules apply only to uses "
        f"its lists allow, so they do not make a use its lists leave out 'conditional'.]",
        *found,
    ]


def _word_match_note(citations: list[SourceCitation], code: str) -> list[str]:
    """One closing note saying which list line names the use, read by code (#457)."""
    elsewhere = [(c, named) for c in citations if (named := c.metadata.get("named_only_here"))]
    if elsewhere:
        words = ", ".join(f'"{word}"' for word in dict.fromkeys(w for _, named in elsewhere for w in named["words"]))
        where = "; ".join(f'"{named["line"]}" in "{c.title}"' for c, named in elsewhere)
        return [f"[Found by word match: no line of {code}'s own lists contains {words}. Another district's list does: {where}.]"]
    own = [(c, lines) for c in citations if (lines := c.metadata.get("lines_naming_use"))]
    if not own:
        return []
    # Lines first, list last ("X" and "Y" in "Sec. 4") was read right only 12 times in 24; this way, 24.
    where = "; ".join(f'"{c.title}" contains ' + " and ".join(f'"{line}"' for line in lines) for c, lines in own)
    return [f"[Found by word match in {code}'s own lists: {where}.]"]


@dataclass
class ComplianceToolResult:
    decision: DecisionType
    summary: str
    permits_override: list[str] = field(default_factory=list)
    follow_up_questions: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    used_model: bool = False
    compliance: ComplianceResult | None = None
    # A question whose answer can change the decision, so the review waits for it.
    required_question: str | None = None
    # Every analysis provider failed, so there is no verdict to charge for.
    unavailable: bool = False
    # How sure the model is of the decision. None when no model gave one.
    confidence: float | None = None


class ComplianceTool:
    def analyze(
        self,
        context: PipelineContext,
        analysis_provider: AnalysisProvider,
        citations: list[SourceCitation],
        evidence_chunks: list[SourceChunk] | None = None,
    ) -> ComplianceToolResult:
        district = context.district
        if not citations:
            compliance = ComplianceResult(
                feasibility="unknown",
                confidence=0.3,
                summary="We could not find enough source material for this district and project type to make a reliable zoning call.",
                findings=[],
                required_permits=[],
                permit_path="unknown",
                warnings=["No citation-backed evidence was available."],
                unresolved_questions=["Confirm the applicable zoning district and use standards with the planning office."],
                citation_chunk_ids=[],
            )
            return ComplianceToolResult(
                decision="unknown",
                summary=compliance.summary,
                warnings=list(compliance.warnings),
                compliance=compliance,
            )

        missing_details = context.intake.missing_details if context.intake else []
        # An unmapped code is not sent: the model would take it for an identified district.
        district_code = context.zoning_code if district != "unknown" else None
        evidence_chunks = evidence_chunks or _chunks_from_citations(citations)
        try:
            provider_output = analysis_provider.generate_analysis(
                AnalysisProviderRequest(
                    project_description=_user_text(context.combined_description),
                    district=district,
                    citation_excerpts=_excerpts_for_analysis(citations, district_code),
                    missing_fields=missing_details,
                    chunks=evidence_chunks,
                    inferred_use=context.intake.inferred_use if context.intake else "general",
                    district_code=district_code,
                )
            )
        except Exception:
            # A district's name alone cannot say whether a use is allowed, so no model means
            # no answer. The error stays in the log: it can name the account it came from.
            logger.exception("%s analysis failed", analysis_provider.name)
            summary = (
                "Our analysis service is unavailable right now, so we could not decide this. "
                "Please run the review again in a few minutes."
            )
            compliance = _legacy_compliance_result(
                decision="unknown",
                summary=summary,
                required_permits=[],
                warnings=["The analysis service was unavailable, so no zoning decision was made."],
                citations=citations,
            )
            return ComplianceToolResult(
                decision="unknown",
                summary=summary,
                warnings=list(compliance.warnings),
                compliance=compliance,
                unavailable=True,
            )

        compliance = provider_output.compliance or _legacy_compliance_result(
            decision=provider_output.decision,
            summary=provider_output.summary,
            required_permits=provider_output.required_permits,
            warnings=provider_output.warnings,
            citations=citations,
        )
        compliance = _validate_compliance_citations(compliance, citations)
        decision = provider_output.decision
        if decision == "restricted":
            # No permit allows a use the district does not; the checklist says to ask the planning office.
            compliance = compliance.model_copy(update={"required_permits": []})
        confidence = provider_output.confidence
        others = [
            c for c in citations if c.metadata.get("other_district_list") and c.metadata.get("names_use", True)
        ]
        if decision == "unknown" and district_code and others:
            # Retrieval adds another district's list only when the parcel's own lists don't
            # name the use and that list does, so the ordinance covers the use but not here.
            # The model still answered "unknown" for Danville S-R auto repair about 1 run in 4
            # after the closing note (#324), so the rule is applied here, not only asked for.
            decision = "restricted"
            # The model's number was for "unknown". Two word matches agree on this one, but no
            # reader confirmed it, so it is never shown as strong.
            confidence = RULE_CONFIDENCE if confidence is not None else None
            refs = ", ".join(dict.fromkeys(c.section_ref or c.title for c in others))
            compliance = _legacy_compliance_result(
                decision=decision,
                summary=(
                    f"{district_code}'s use lists do not include this use, but another district's list does "
                    f"({refs}), so the ordinance does not permit it in {district_code}."
                ),
                required_permits=[],
                warnings=[*compliance.warnings, "Decided from the use lists: the model's answer was unknown."],
                citations=citations,
            )
        return _require_new_building_review(
            ComplianceToolResult(
                decision=decision,
                summary=compliance.summary or provider_output.summary,
                permits_override=compliance.required_permits,
                follow_up_questions=list(provider_output.follow_up_questions),
                warnings=list(compliance.warnings),
                used_model=analysis_provider.name != "deterministic",
                compliance=compliance,
                confidence=confidence,
            ),
            context,
            citations,
            district_code,
        )


def _require_new_building_review(
    result: ComplianceToolResult,
    context: PipelineContext,
    citations: list[SourceCitation],
    district_code: str | None,
) -> ComplianceToolResult:
    """Apply a district's review of every new building, which its use lists do not mention.

    A new building the model calls "allowed" becomes "conditional", and the review joins its permits.
    If the project does not say whether anything is built, ask; until then the summary carries the rule.

    New York's Natural Area districts (#479): told so by the excerpt, the model still answered
    "allowed" about 1 time in 6. Only with the sections behind the rule among the citations.
    """
    scope = context.intake.construction_scope if context.intake else "no_construction"
    if result.decision not in ("likely_allowed", "conditional") or scope not in ("new_construction", "unsure", None):
        return result
    rule = parcel_gis.new_building_review(context.jurisdiction_id, district_code)
    if not rule:
        return result
    behind = [c for c in citations if c.section_ref in rule["section_refs"] and c.chunk_id]
    if {c.section_ref for c in behind} != set(rule["section_refs"]):
        return result
    ids = [c.chunk_id for c in behind]
    if scope != "new_construction":
        if result.decision != "likely_allowed":
            return result
        summary = f"{result.summary} {rule['if_new']}"
        cited = list(dict.fromkeys([*result.compliance.citation_chunk_ids, *ids]))
        return replace(
            result,
            summary=summary,
            compliance=result.compliance.model_copy(update={"summary": summary, "citation_chunk_ids": cited}),
            required_question=NEW_BUILDING_QUESTION if scope is None else None,
        )
    # The model often lists the same review in its own words.
    permits = [rule["permit"], *(p for p in result.compliance.required_permits if rule["reviewer"].lower() not in p.lower())]
    result = replace(
        result,
        permits_override=permits,
        compliance=result.compliance.model_copy(update={"required_permits": permits, "permit_path": rule["permit_path"]}),
    )
    if result.decision == "conditional":
        return result
    summary = rule["summary"]
    finding = ComplianceFinding(category="general", status="conditional", summary=summary, citation_ids=ids, confidence=0.8)
    warnings = [*result.warnings, "Decided from the district's review of new buildings: the use alone would be allowed."]
    compliance = result.compliance.model_copy(
        update={
            "feasibility": "conditional",
            "summary": summary,
            "findings": [finding, *result.compliance.findings],
            "warnings": warnings,
            "citation_chunk_ids": list(dict.fromkeys([*ids, *result.compliance.citation_chunk_ids])),
        }
    )
    return replace(result, decision="conditional", summary=summary, warnings=warnings, compliance=compliance)


def _legacy_compliance_result(
    *,
    decision: DecisionType,
    summary: str,
    required_permits: list[str],
    warnings: list[str],
    citations: list[SourceCitation],
) -> ComplianceResult:
    citation_ids = [citation.chunk_id for citation in citations if citation.chunk_id]
    confidence = 0.5 if citation_ids else 0.3
    return ComplianceResult(
        feasibility=_feasibility_from_decision(decision),
        confidence=confidence,
        summary=summary,
        findings=[
            ComplianceFinding(
                category="general",
                status=_finding_status_from_decision(decision),
                summary=summary,
                citation_ids=[],  # the model named none, and the first three would be a guess
                confidence=confidence,
            )
        ],
        required_permits=required_permits,
        permit_path=_permit_path_from_decision(decision),
        warnings=list(warnings),
        unresolved_questions=[] if decision != "unknown" else ["Evidence is insufficient for a reliable zoning decision."],
        citation_chunk_ids=citation_ids,
    )


def _chunks_from_citations(citations: list[SourceCitation]) -> list[SourceChunk]:
    chunks: list[SourceChunk] = []
    for index, citation in enumerate(citations):
        chunk_id = citation.chunk_id or f"citation-{index}"
        text = citation.excerpt if len(citation.excerpt) >= 10 else f"{citation.excerpt} citation"
        text_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        chunks.append(
            SourceChunk(
                chunk_id=chunk_id,
                source_id=citation.source_id,
                title=citation.title,
                chunk_text=text,
                chunk_index=index,
                source_text_hash=text_hash,
                section_ref=citation.section_ref,
                jurisdiction_id=citation.jurisdiction_id,
                url=citation.url,
                effective_date=citation.effective_date,
                districts=[],
                uses=[],
                source_type=citation.source_type or "zoning_ordinance",
                retrieved_at=citation.retrieved_at,
                source_version=None,
                token_count=len(text.split()),
                metadata=citation.metadata,
            )
        )
    return chunks


def _validate_compliance_citations(
    compliance: ComplianceResult,
    citations: list[SourceCitation],
) -> ComplianceResult:
    valid_ids = {citation.chunk_id for citation in citations if citation.chunk_id}
    cited_ids = set(compliance.citation_chunk_ids)
    for finding in compliance.findings:
        cited_ids.update(finding.citation_ids)
    invalid_ids = sorted(cited_ids.difference(valid_ids))
    warnings = list(compliance.warnings)
    if invalid_ids:
        warnings.append(f"Invalid citation IDs were removed: {', '.join(invalid_ids)}")

    cleaned_findings = [
        finding.model_copy(
            update={"citation_ids": [chunk_id for chunk_id in finding.citation_ids if chunk_id in valid_ids]}
        )
        for finding in compliance.findings
    ]
    cleaned_chunk_ids = [chunk_id for chunk_id in compliance.citation_chunk_ids if chunk_id in valid_ids]
    confidence = compliance.confidence
    if not cleaned_chunk_ids and confidence > 0.3:
        confidence = 0.3
        warnings.append("Confidence capped because no valid citation IDs support the finding.")

    return compliance.model_copy(
        update={
            "confidence": confidence,
            "findings": cleaned_findings,
            "citation_chunk_ids": cleaned_chunk_ids,
            "warnings": warnings,
        }
    )


def _feasibility_from_decision(decision: DecisionType) -> str:
    if decision == "likely_allowed":
        return "feasible"
    if decision == "restricted":
        return "infeasible"
    if decision == "conditional":
        return "conditional"
    return "unknown"


def _finding_status_from_decision(decision: DecisionType) -> str:
    if decision == "likely_allowed":
        return "compliant"
    if decision == "restricted":
        return "non_compliant"
    if decision == "conditional":
        return "conditional"
    return "unknown"


def _permit_path_from_decision(decision: DecisionType) -> str:
    if decision == "likely_allowed":
        return "by-right"
    if decision == "conditional":
        return "special_use_permit"
    # No path for "restricted": many places do not grant a variance for a use.
    return "unknown"
