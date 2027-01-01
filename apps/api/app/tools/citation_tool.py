from __future__ import annotations

import re

from app.models import CitationValidationResult, SourceCitation, SourceRegistryEntry
from app.jurisdictions import source_applies_to_jurisdiction
from app.repositories import StoreRepository


_SECTION = re.compile(r"(?:§+|\bsec(?:tion|tions|s)?\b\.?)\s*(\d[\w.:-]*)", re.IGNORECASE)
_DASHES = str.maketrans("\u2010\u2011\u2012\u2013\u2212", "-----")


def sections_not_in_sources(answer: str, sources: str) -> list[str]:
    """Section numbers the answer names that no retrieved source contains.

    A subsection or parent of one that is there counts as there: "4.2.3.C" and "4.2" for "4.2.3".
    """
    sources = sources.translate(_DASHES)

    def there(part: str) -> bool:
        while part and not re.search(rf"(?<![\w.-]){re.escape(part)}(?!\w)", sources, re.IGNORECASE):
            # Drop a lettered tail or its digit, never the section number itself.
            shorter = re.sub(r"(?:[.:-]?[A-Za-z]|(?<=[A-Za-z])[.:-]\d+)$", "", part)
            part = shorter if shorter != part else ""
        return bool(part)

    missing = []
    for number in dict.fromkeys(m.rstrip(".:-") for m in _SECTION.findall(answer.translate(_DASHES))):
        # A range of two sections: "4.2-4.5", or "130-241-130-243" where numbers hold a hyphen.
        # "130-24" alone is one section, and "24" would be found as an ordinary number.
        parts = number.split("-")
        ends = ["-".join(parts[: len(parts) // 2]), "-".join(parts[len(parts) // 2 :])]
        is_range = len(parts) == 4 or (len(parts) == 2 and all("." in end for end in ends))
        if not there(number) and not (is_range and all(map(there, ends))):
            missing.append(number)
    return missing


class CitationTool:
    def __init__(self, source_store: StoreRepository | None = None) -> None:
        self.source_store = source_store

    def validate(
        self,
        *,
        citations: list[SourceCitation],
        jurisdiction_id: str | None,
        answer: str = "",
        evidence: str = "",
    ) -> CitationValidationResult:
        warnings: list[str] = []
        unsupported_claims: list[str] = []
        invalid_ids: list[str] = []

        if not citations:
            unsupported_claims.append("No retrieved source chunks are available for this analysis.")

        known_sources = self._known_sources(citations)
        # An empty registry has nothing to check against, so it flags nothing.
        has_registry = bool(known_sources) or bool(self.source_store and self.source_store.get_source_count())
        for citation in citations:
            if not citation.source_id:
                invalid_ids.append("<missing>")
                continue
            if has_registry and citation.source_id not in known_sources:
                invalid_ids.append(citation.source_id)
                unsupported_claims.append(f"{citation.source_id} was not found in the local source registry.")
            source = known_sources.get(citation.source_id)
            source_jurisdiction = source.jurisdiction_id if source else citation.jurisdiction_id
            source_metadata = source.metadata if source else citation.metadata
            if (
                jurisdiction_id
                and not source_applies_to_jurisdiction(
                    source_jurisdiction_id=source_jurisdiction,
                    source_metadata=source_metadata,
                    target_jurisdiction_id=jurisdiction_id,
                )
            ):
                invalid_ids.append(citation.source_id)
                unsupported_claims.append(
                    f"{citation.source_id} belongs to {source_jurisdiction or 'an unknown jurisdiction'}, not {jurisdiction_id}."
                )
            if not citation.effective_date:
                warnings.append(f"{citation.source_id} is missing an effective date.")

        sources = "\n".join([evidence, *(f"{c.section_ref} {c.title}\n{c.excerpt}" for c in citations)])
        for number in sections_not_in_sources(answer, sources) if citations else []:
            unsupported_claims.append(f"The answer names section {number}, which is not in the sources we found.")

        invalid_ids = list(dict.fromkeys(invalid_ids))
        unsupported_claims = list(dict.fromkeys(unsupported_claims))
        valid = not invalid_ids and not unsupported_claims
        coverage = 1.0 if citations and valid else 0.0
        return CitationValidationResult(
            valid=valid,
            citation_coverage=coverage,
            unsupported_claims=unsupported_claims,
            invalid_citation_ids=invalid_ids,
            confidence_adjustment="none" if valid else "downgrade_low_confidence",
            warnings=warnings,
            jurisdiction_id=jurisdiction_id,
        )

    def _known_sources(self, citations: list[SourceCitation]) -> dict[str, SourceRegistryEntry]:
        """The cited sources only: loading all of them read every ordinance's full text per question."""
        if not self.source_store:
            return {}
        cited = dict.fromkeys(citation.source_id for citation in citations if citation.source_id)
        found = (self.source_store.get_source(source_id) for source_id in cited)
        return {source.source_id: source for source in found if source}
