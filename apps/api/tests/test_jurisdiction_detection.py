"""Regression tests for address -> jurisdiction detection.

Independent cities (VA) are their own county-equivalent, so geocoders return no
administrative_area_level_2 for them. Detection must still resolve them from
locality + state alone; requiring a county component rejected every real address
(the whole VA independent-city set resolved to us-va-unknown-county-* / unsupported).
"""
from __future__ import annotations

from app.jurisdictions import detect_jurisdiction


def _components(locality=None, county=None, state="Virginia"):
    out = []
    if locality:
        out.append({"long_name": locality, "types": ["locality"]})
    if county:
        out.append({"long_name": county, "types": ["administrative_area_level_2"]})
    out.append({"long_name": state, "short_name": "VA", "types": ["administrative_area_level_1"]})
    out.append({"long_name": "United States", "short_name": "US", "types": ["country"]})
    return out


def test_independent_city_resolves_without_county_component():
    # Geocoders omit the county for VA independent cities.
    match = detect_jurisdiction("921 Quail St, Norfolk, VA 23513", _components(locality="Norfolk"))
    assert match.recognized
    assert match.jurisdiction_id == "norfolk-va"


def test_county_jurisdiction_still_requires_county():
    match = detect_jurisdiction(
        "1 Harrison St SE, Leesburg, VA 20175",
        _components(locality="Leesburg", county="Loudoun County"),
    )
    assert match.recognized
    assert match.jurisdiction_id == "loudoun-county-va"


def test_surrounding_county_keeps_its_city_postal_addresses():
    # Albemarle County addresses carry the postal city "Charlottesville"; the county
    # component must send them to the county, not the independent city.
    county = detect_jurisdiction(
        "1600 Seminole Trl, Charlottesville, VA 22901",
        _components(locality="Charlottesville", county="Albemarle County"),
    )
    assert county.jurisdiction_id == "albemarle-county-va"
    city = detect_jurisdiction("242 Shamrock Rd, Charlottesville, VA 22903", _components(locality="Charlottesville"))
    assert city.jurisdiction_id == "charlottesville-va"


def test_locality_town_still_resolves():
    match = detect_jurisdiction(
        "400 Clay St SW, Blacksburg, VA 24060",
        _components(locality="Blacksburg", county="Montgomery County"),
    )
    assert match.recognized
    assert match.jurisdiction_id == "blacksburg-va"


def test_unknown_locality_is_not_recognized():
    match = detect_jurisdiction("123 Nowhere Rd, Faketown, VA", _components(locality="Faketown"))
    # Falls through to the unsupported us-va-* synthetic, never a real supported record.
    assert match.jurisdiction_id in (None,) or match.jurisdiction_id.startswith("us-va-")
    assert not match.supported


def test_entry_listing_only_the_state_abbreviation_resolves():
    # Google returns long_name "Tennessee" / short_name "TN". brentwood-tn lists only
    # "TN", and comparing the long name alone sent every real Brentwood address to
    # the unsupported fallback while address-string evals kept passing.
    components = [
        {"long_name": "Brentwood", "types": ["locality"]},
        {"long_name": "Williamson County", "types": ["administrative_area_level_2"]},
        {"long_name": "Tennessee", "short_name": "TN", "types": ["administrative_area_level_1"]},
        {"long_name": "United States", "short_name": "US", "types": ["country"]},
    ]
    match = detect_jurisdiction("1500 Murray Ln, Brentwood, TN 37027, USA", components)
    assert match.jurisdiction_id == "brentwood-tn"
    assert match.coverage_status == "public_supported"
