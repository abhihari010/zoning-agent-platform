from __future__ import annotations

from typing import Any

from app.jurisdictions import detect_jurisdiction, load_jurisdictions, place_part
from app.models import JurisdictionResult


class JurisdictionTool:
    """Resolve zoning jurisdiction and support status."""

    def resolve(
        self,
        address: str | None,
        lat: float | None,
        lng: float | None,
        explicit_jurisdiction: str | None,
        address_components: list[dict[str, Any]] | None = None,
    ) -> JurisdictionResult:
        if explicit_jurisdiction:
            match = _by_id(explicit_jurisdiction)
            if match:
                return JurisdictionResult(
                    jurisdiction_id=match.jurisdiction_id,
                    jurisdiction_name=match.name,
                    supported=match.supported,
                    coverage_status=match.coverage_status,
                    confidence=1.0,
                    method="explicit",
                    jurisdiction_type=match.jurisdiction_type,
                    state=match.state,
                    county=next(iter(match.county_names), None),
                    locality=next(iter(match.locality_names), None),
                    planning_contact=match.planning_contact or {},
                    official_source_urls=list(match.official_source_urls),
                    zoning_map_url=match.zoning_map_url,
                    warnings=_resolve_warnings(match.name, match.coverage_status),
                )
            return JurisdictionResult(
                jurisdiction_id=explicit_jurisdiction,
                jurisdiction_name=explicit_jurisdiction,
                supported=False,
                coverage_status="unsupported",
                confidence=0.7,
                method="explicit",
                warnings=[_unsupported_warning(explicit_jurisdiction)],
            )

        if address_components:
            match = detect_jurisdiction(address or "", address_components)
            if match.recognized:
                return JurisdictionResult(
                    jurisdiction_id=match.jurisdiction_id,
                    jurisdiction_name=match.name,
                    supported=match.supported,
                    coverage_status=match.coverage_status,
                    confidence=0.95,
                    method="geocode",
                    jurisdiction_type=match.jurisdiction_type,
                    state=match.state,
                    county=match.county,
                    locality=match.locality,
                    planning_contact=match.planning_contact or {},
                    official_source_urls=list(match.official_source_urls),
                    zoning_map_url=match.zoning_map_url,
                    warnings=_resolve_warnings(match.name or "this jurisdiction", match.coverage_status),
                )

        # Only without components: when the geocoder names a place we don't know, the text can't know better.
        normalized_address = place_part(address or "").lower()
        for jurisdiction in [] if address_components else load_jurisdictions():
            locality_match = any(name.lower() in normalized_address for name in jurisdiction.locality_names)
            county_match = any(name.lower() in normalized_address for name in jurisdiction.county_names)
            state_match = any(name.lower() in normalized_address for name in jurisdiction.state_names)
            if (locality_match or county_match) and state_match:
                return JurisdictionResult(
                    jurisdiction_id=jurisdiction.jurisdiction_id,
                    jurisdiction_name=jurisdiction.name,
                    supported=jurisdiction.supported,
                    coverage_status=jurisdiction.coverage_status,
                    confidence=0.85,
                    method="fixture",
                    jurisdiction_type=jurisdiction.jurisdiction_type,
                    state=jurisdiction.state,
                    county=next(iter(jurisdiction.county_names), None),
                    locality=next(iter(jurisdiction.locality_names), None),
                    planning_contact=jurisdiction.planning_contact or {},
                    official_source_urls=list(jurisdiction.official_source_urls),
                    zoning_map_url=jurisdiction.zoning_map_url,
                    warnings=_resolve_warnings(jurisdiction.name, jurisdiction.coverage_status),
                )

        if lat is not None and lng is not None:
            return JurisdictionResult(
                jurisdiction_id=None,
                jurisdiction_name=None,
                supported=False,
                confidence=0.2,
                method="geocode",
                warnings=["Coordinates did not resolve to a supported zoning jurisdiction."],
            )

        return JurisdictionResult(
            jurisdiction_id=None,
            jurisdiction_name=None,
            supported=False,
            confidence=0.0,
            method="unknown",
            warnings=["Jurisdiction could not be resolved from the address."],
        )


def _by_id(jurisdiction_id: str):
    for jurisdiction in load_jurisdictions():
        if jurisdiction.jurisdiction_id == jurisdiction_id:
            return jurisdiction
    return None


def _resolve_warnings(name: str, coverage_status: str) -> list[str]:
    """Return the appropriate warnings list for a resolved jurisdiction."""
    if coverage_status == "public_supported":
        return []
    if coverage_status == "source_indexed":
        return [_coverage_caveat(name)]
    return [_unsupported_warning(name)]


def _is_servable(coverage_status: str) -> bool:
    """Return True when a jurisdiction has enough indexed sources to serve answers.

    ``public_supported`` — fully QA-verified, no caveat needed.
    ``source_indexed``   — corpus indexed but not yet golden-set QA'd; served with caveat.
    Anything else (``unsupported`` / missing) is blocked.
    """
    return coverage_status in ("public_supported", "source_indexed")


def _coverage_caveat(name: str) -> str:
    return (
        f"Preliminary coverage — sources are indexed for {name} but not yet fully "
        "QA-verified. Results may be incomplete; confirm with the local planning office."
    )


def _unsupported_warning(name: str) -> str:
    return f"This tool does not yet support zoning review for {name}."
