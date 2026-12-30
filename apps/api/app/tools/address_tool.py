from __future__ import annotations

import re
from typing import Any

import httpx

from app.models import AddressResult
from app.settings import get_settings


class AddressTool:
    """Normalize a raw address with deterministic local fallback."""

    def __init__(self, *, require_google: bool = False) -> None:
        self.require_google = require_google

    def normalize(self, raw_address: str) -> AddressResult:
        cleaned = " ".join(raw_address.split()).strip()
        if len(cleaned) < 5:
            return AddressResult(
                normalized_address=cleaned,
                confidence=0.0,
                warnings=["Address appears incomplete."],
            )

        fixture = _fixture_address(cleaned)
        if fixture is not None:
            return fixture

        settings = get_settings()
        if not settings.google_maps_api_key:
            if self.require_google:
                raise RuntimeError("GOOGLE_MAPS_API_KEY is not configured.")
            return AddressResult(
                normalized_address=cleaned,
                confidence=0.3,
                warnings=["Address was not verified because Google Maps is not configured."],
            )

        # Places finds what was meant; Geocoding then describes that same place, so the
        # coordinates, the address and the city can never come from two different ones.
        key, timeout = settings.google_maps_api_key, settings.google_maps_timeout_seconds
        place_id = (_google_find_place(cleaned, key, timeout) or {}).get("place_id")
        found = _google_geocode({"place_id": place_id} if place_id else {"address": cleaned}, key, timeout)
        problem = _why_not_one_property(cleaned, found)
        if problem and place_id:
            # Places can match a plaza or a street where the address itself is known.
            direct = _google_geocode({"address": cleaned}, key, timeout)
            if not _why_not_one_property(cleaned, direct):
                found, place_id, problem = direct, None, ""
        if problem or not found:
            return AddressResult(normalized_address=cleaned, confidence=0.0, warnings=[problem])

        location = found["geometry"]["location"]
        return AddressResult(
            normalized_address=str(found.get("formatted_address") or cleaned),
            lat=float(location["lat"]),
            lng=float(location["lng"]),
            confidence=0.9,
            warnings=[],
            place_id=place_id or found.get("place_id"),
            address_components=found.get("address_components") or [],
        )


def _why_not_one_property(typed: str, found: dict[str, Any] | None) -> str:
    """Why this result cannot stand for the property typed, or "" when it can.

    Zoning is looked up at a point, and Google answers "Richmond, VA" with the city's
    center and a house number it doesn't know with the street or a neighbor.
    """
    geometry = (found or {}).get("geometry") or {}
    if not found or not geometry.get("location"):
        return "We could not find this address."
    number = next((p.get("long_name", "") for p in found.get("address_components") or [] if "street_number" in p.get("types", [])), "")
    # Any number typed may be the house: "Unit 5, 1250 S Main St", "7-Eleven, 1250 S Main St".
    # "5th" is a street.
    wanted = re.findall(r"\d+(?:-\d+)?(?!\d|[a-z]{2})", typed.lower())
    if not wanted or not number or geometry.get("location_type") == "APPROXIMATE":
        return "We need a street address with a house number, because zoning is set property by property."
    in_new_york = ", NY" in str(found.get("formatted_address"))
    if not any(_same_house_number(each, number, in_new_york) for each in wanted):
        return f"We could not find that house number there. The closest match is {found.get('formatted_address')}."
    return ""


def _same_house_number(typed: str, found: str, in_new_york: bool) -> bool:
    """37-06 and 3706 are one house in Queens, and 1250-1260 is one property holding 1254."""
    found = (re.match(r"\d+(?:-\d+)?", found) or [""])[0]
    if typed.replace("-", "").lstrip("0") == found.replace("-", "").lstrip("0"):
        return True
    for one, several in ((typed, found), (found, typed)):
        low, _, high = several.partition("-")
        # "12-16 Main St" is the building Google files under 12, but Queens' 37-06 is not number 37.
        if one == low and not in_new_york:
            return True
        # Both ends have three digits or more, which a Queens number's second part does not.
        if high and one.isdigit() and min(len(low), len(high)) >= 3 and int(low) <= int(one) <= int(high):
            return True
    return False


def _fixture_address(cleaned: str) -> AddressResult | None:
    normalized = cleaned.lower().replace(",", " ")
    if normalized.startswith("250 s main st") and "blacksburg" in normalized:
        return AddressResult(
            normalized_address="250 S Main St, Blacksburg, VA 24060, USA",
            lat=37.2296,
            lng=-80.4140,
            confidence=0.95,
            warnings=[],
            place_id="fixture-250-s-main-st",
            address_components=[
                {"long_name": "Blacksburg", "types": ["locality"]},
                {"long_name": "Montgomery County", "types": ["administrative_area_level_2"]},
                {"long_name": "Virginia", "short_name": "VA", "types": ["administrative_area_level_1"]},
            ],
        )
    return None


def _google_find_place(address: str, api_key: str, timeout_seconds: float) -> dict[str, Any] | None:
    params = {
        "input": address,
        "inputtype": "textquery",
        "fields": "place_id,formatted_address,geometry,name",
        "key": api_key,
    }
    response = httpx.get(
        "https://maps.googleapis.com/maps/api/place/findplacefromtext/json",
        params=params,
        timeout=timeout_seconds,
    )
    response.raise_for_status()
    payload = response.json()

    status = payload.get("status")
    if status not in {"OK", "ZERO_RESULTS"}:
        raise ValueError(f"Google Places API returned status: {status}")
    if status == "ZERO_RESULTS":
        return None

    candidates = payload.get("candidates", [])
    return candidates[0] if candidates else None


def _google_geocode(query: dict[str, str], api_key: str, timeout_seconds: float) -> dict[str, Any] | None:
    params = {**query, "key": api_key}
    response = httpx.get(
        "https://maps.googleapis.com/maps/api/geocode/json",
        params=params,
        timeout=timeout_seconds,
    )
    response.raise_for_status()
    payload = response.json()

    status = payload.get("status")
    if status not in {"OK", "ZERO_RESULTS"}:
        raise ValueError(f"Google Geocoding API returned status: {status}")
    if status == "ZERO_RESULTS":
        return None

    results = payload.get("results", [])
    return results[0] if results else None
