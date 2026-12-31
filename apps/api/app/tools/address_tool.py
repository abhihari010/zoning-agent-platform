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
        matched = str(found.get("formatted_address") or cleaned)
        return AddressResult(
            normalized_address=matched,
            lat=float(location["lat"]),
            lng=float(location["lng"]),
            confidence=0.9,
            warnings=street_warning(cleaned, matched),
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


_DIRECTIONS = {"north": "n", "south": "s", "east": "e", "west": "w", "northeast": "ne", "northwest": "nw", "southeast": "se", "southwest": "sw"}
_STREET_TYPES = {
    "street": "st", "avenue": "ave", "av": "ave", "road": "rd", "drive": "dr", "lane": "ln", "court": "ct", "place": "pl",
    "boulevard": "blvd", "parkway": "pkwy", "circle": "cir", "terrace": "ter", "square": "sq", "trail": "trl", "plaza": "plz",
    "turnpike": "tpke", "crossing": "xing", "cove": "cv", "point": "pt", "ridge": "rdg", "alley": "aly", "expressway": "expy", "way": "way", "pike": "pike",
}  # fmt: skip
_SAME_WORD = {
    **_DIRECTIONS, **_STREET_TYPES, "mount": "mt", "fort": "ft", "saint": "st", "first": "1", "second": "2", "third": "3",
    "fourth": "4", "fifth": "5", "sixth": "6", "seventh": "7", "eighth": "8", "ninth": "9", "tenth": "10",
    "eleventh": "11", "twelfth": "12", "county": "co",
}  # fmt: skip
# "US-460", "US Hwy 460" and "Route 460" are one road.
_ROAD_WORDS = {"us", "state", "route", "rte", "rt", "sr", "hwy", "highway", "va", "jr"}
_STATE_ROUTE = re.compile(r"\b(?:tn|ny|ca)[ -](?=\d)|\b[a-z]{2}-(?=\d)")  # "TN-96" is Highway 96
_UNIT = re.compile(r"\b(?:suite|ste|apt|unit)\b\.? *#? *(?:\w*\d\w*|[a-z])\b|(?<=.)# *\w+", re.IGNORECASE)


def _street_words(text: str) -> list[str]:
    text = re.sub(r"['’.]", "", text.lower()).replace("mlk", "martin luther king").replace("dr martin luther", "martin luther")
    words = re.findall(r"[a-z0-9]+|,", _STATE_ROUTE.sub("", text))
    words = [re.sub(r"^(\d+)(?:st|nd|rd|th)$", r"\1", _SAME_WORD.get(word, word)) for word in words]
    return [word for word in words if word not in _ROAD_WORDS]


def street_warning(typed: str, matched: str) -> list[str]:
    """A warning when the matched address is on another street than the one typed.

    Google answers "1250 N Main St" with 1250 S Main St when only that one exists. It is a
    warning and not a refusal, because a typo or a renamed road looks the same from here.
    """
    place = _UNIT.sub("", matched)
    street = re.search(r"(?:^|, )(\d[\w-]*) ([^,]+)", place)
    if not street:
        return []
    in_new_york = ", NY" in matched
    address = _UNIT.sub("", typed)
    number = next((m for m in re.finditer(r"\d+(?:-\d+)?(?!\d|[a-z]{2})", address.lower()) if _same_house_number(m[0], street[1], in_new_york)), None)
    if not number:
        return []
    # "12B Oak St" and "12 1/2 Oak St" are on Oak St.
    after = _street_words(re.sub(r"^(?:-?[a-z]\b| 1/2\b)", "", address[number.end():], flags=re.IGNORECASE))
    directions = set(_DIRECTIONS.values())
    found = _street_words(street[2])
    name = [word for word in found if word not in directions]
    # Where the typed name ends is only known from the matched one: "Main St Salem" has no comma.
    said, end = [], 0
    while end < len(after) and len(said) < len(name) and after[end] != ",":
        if after[end] not in directions:
            said.append(after[end])
        end += 1
    if said != name:
        # "1250 Main Salem" leaves the type out, so the city comes next. "1250 Main Hill Rd" is another street.
        short = name[:-1] if len(name) > 1 and name[-1] in _STREET_TYPES.values() else name
        if said[: len(short)] != short or not set(said[len(short) :]) <= set(_street_words(place[street.end() :])):
            return [_street_text(typed, matched)]
    stated = {word for word in after[:end] if word in directions}
    if end < len(after) and after[end] in directions and (after[end] in found or after[end] not in _street_words(place)):
        stated.add(after[end])
    # Manhattan has a 100 E 42nd St and a 100 W 42nd St, so leaving the side out is a guess too.
    guessed = in_new_york and name[:1] and name[0].isdigit() and not stated and directions & set(found)
    return [_street_text(typed, matched)] if guessed or stated - set(found) else []


def _street_text(typed: str, matched: str) -> str:
    return (
        f'You entered "{typed}", and the closest match on the map is {matched}. '
        "Check that this is the right property, because zoning can change from one street to the next."
    )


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
