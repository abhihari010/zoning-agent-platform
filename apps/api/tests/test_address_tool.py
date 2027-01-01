from __future__ import annotations

import pytest

from app.tools.address_tool import AddressTool, place_warning, street_warning


def test_normalize_known_address() -> None:
    result = AddressTool().normalize("250 S Main St, Blacksburg, VA")

    assert result.normalized_address == "250 S Main St, Blacksburg, VA 24060, USA"
    assert result.lat is not None
    assert result.lng is not None
    assert result.confidence >= 0.9
    assert result.warnings == []


def test_normalize_unknown_address_returns_warnings(monkeypatch) -> None:
    monkeypatch.delenv("GOOGLE_MAPS_API_KEY", raising=False)

    result = AddressTool().normalize("999 Mystery Road")

    assert result.normalized_address == "999 Mystery Road"
    assert result.confidence == 0.3
    assert result.warnings


def _google(monkeypatch, found: dict, place_id: str | None = "p1") -> list[dict]:
    """Mock both Google calls; returns the geocoding queries that were sent."""
    sent: list[dict] = []
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "test")
    monkeypatch.setattr("app.tools.address_tool._google_find_place", lambda *_: {"place_id": place_id} if place_id else None)
    monkeypatch.setattr("app.tools.address_tool._google_geocode", lambda query, *_: sent.append(query) or found)
    return sent


def _found(number: str | None = "1250", location_type: str = "ROOFTOP", state: str = "VA") -> dict:
    parts = [{"long_name": "Blacksburg", "types": ["locality"]}]
    if number:
        parts.append({"long_name": number, "types": ["street_number"]})
    return {
        "formatted_address": f"{number} S Main St, Blacksburg, {state}",
        "geometry": {"location": {"lat": 37.2, "lng": -80.4}, "location_type": location_type},
        "address_components": parts,
    }


def test_a_longer_house_number_is_not_the_fixture(monkeypatch) -> None:
    sent = _google(monkeypatch, _found())
    result = AddressTool().normalize("1250 S Main St, Blacksburg, VA")
    assert result.normalized_address.startswith("1250 ") and result.confidence == 0.9
    # The city must describe the same place as the coordinates.
    assert sent == [{"place_id": "p1"}]


@pytest.mark.parametrize(
    ("typed", "found", "says"),
    [
        ("Richmond, VA", _found(number=None, location_type="APPROXIMATE"), "house number"),
        ("1250 S Main St, Blacksburg", _found(number=None, location_type="GEOMETRIC_CENTER"), "house number"),
        ("99999 S Main St, Blacksburg", _found(), "could not find that house number"),
        ("S Main St, Blacksburg", _found(), "house number"),
        ("Unit 5, 1250 S Main St, Blacksburg", _found(number="1310"), "could not find that house number"),
        ("1250 5th St, Blacksburg", _found(number="5"), "could not find that house number"),
        ("37-06 30th St, Queens", _found(number="37-60"), "could not find that house number"),
        ("37-06 30th St, Queens", _found(number="37", state="NY"), "could not find that house number"),
        ("37 30th St, Queens", _found(number="37-06", state="NY"), "could not find that house number"),
        ("1250 Nowhere St, Blacksburg", {}, "could not find this address"),
    ],
)
def test_a_result_that_is_not_the_property_typed_is_refused(monkeypatch, typed, found, says) -> None:
    _google(monkeypatch, found, place_id=None)
    result = AddressTool().normalize(typed)
    assert result.confidence == 0 and says in result.warnings[0]


def test_a_place_without_a_house_number_falls_back_to_the_address_typed(monkeypatch) -> None:
    _google(monkeypatch, {})
    monkeypatch.setattr(
        "app.tools.address_tool._google_geocode",
        lambda query, *_: _found() if "address" in query else _found(number=None),
    )
    assert AddressTool().normalize("1250 S Main St, Blacksburg").confidence == 0.9


def test_other_ways_to_write_the_same_house_number_are_accepted(monkeypatch) -> None:
    for typed, number in (
        ("37-10 30th St, Queens", "37-10"),
        ("3710 30th St, Queens", "37-10"),
        ("12B Oak St, Salem", "12"),
        ("7-Eleven, 1250 S Main St", "1250"),
        ("1254 S Main St", "1250-1260"),
        ("12-16 S Main St", "12"),
        ("1250-60 S Main St", "1250"),
        ("1250-1260 S Main St", "1254"),
    ):
        _google(monkeypatch, _found(number=number))
        assert AddressTool().normalize(typed).confidence == 0.9


@pytest.mark.parametrize(
    ("typed", "matched", "same"),
    [
        ("1250 N Main St, Salem", "1250 S Main St, Salem, VA 24153, USA", False),
        ("1250 Main St NW, Salem", "1250 Main St SE, Salem, VA 24153, USA", False),
        ("1250 Oak St, Salem", "1250 Elm St, Salem, VA 24153, USA", False),
        ("1250 Old Main St, Salem", "1250 Main St, Salem, VA 24153, USA", False),
        ("1250 Main St, Salem", "1250 Old Main St, Salem, VA 24153, USA", False),
        ("100 5th St, New York", "100 5th Ave, New York, NY 10011, USA", False),
        ("100 Ave N, Brooklyn", "100 Avenue S, Brooklyn, NY 11223, USA", False),
        ("1250 main street salem va", "1250 Main St, Salem, VA 24153, USA", True),
        ("1250 Main, Salem", "1250 S Main St, Salem, VA 24153, USA", True),
        ("1250 Main Salem VA", "1250 Main St, Salem, VA 24153, USA", True),
        ("1250 South Main Street, Salem", "1250 S Main St #4, Salem, VA 24153, USA", True),
        ("Unit 5, 1250 S. Main St, Salem", "1250 S Main St, Salem, VA 24153, USA", True),
        ("12B Oak St, Salem", "12 Oak St, Salem, VA 24153, USA", True),
        ("12 1/2 Oak St, Salem", "12 Oak St, Salem, VA 24153, USA", True),
        ("350 Fifth Avenue, New York", "Empire State Building, 350 5th Ave, New York, NY 10118, USA", True),
        ("3706 30th St, Queens", "37-06 30th St, Long Island City, NY 11101, USA", True),
        ("400 US Hwy 460, Salem", "400 US-460, Salem, VA 24153, USA", True),
        ("12 St. Paul's St, Salem", "12 St Pauls St, Salem, VA 24153, USA", True),
        ("1 Avenue of the Americas, New York", "1 6th Ave, New York, NY 10013, USA", False),
        ("100 Main St North Chesterfield VA", "100 Main St, North Chesterfield, VA 23235, USA", True),
        ("5 Court Square, Salem", "5 Court Sq, Salem, VA 24153, USA", True),
        ("5 Old Court Rd, Salem", "5 Old Court Rd, Salem, VA 24153, USA", True),
        ("Salem, VA", "Salem, VA, USA", True),
        ("100 Oak Hill Ln, Salem, VA", "100 Oak Ln, Salem, VA 24153, USA", False),
        ("100 Church Hill Rd Salem VA", "100 Church St, Salem, VA 24153, USA", False),
        ("100 Oak Run, Salem", "100 Oak Rd, Salem, VA 24153, USA", False),
        ("100 42nd St, New York", "100 W 42nd St, New York, NY 10036, USA", False),
        ("100 West 42nd Street, New York", "100 W 42nd St, New York, NY 10036, USA", True),
        ("400 Highway 96, Franklin, TN", "400 TN-96, Franklin, TN 37064, USA", True),
        ("400 County Road 5, Salem", "400 Co Rd 5, Salem, VA 24153, USA", True),
        ("5 MLK Blvd, Salem", "5 Dr Martin Luther King Jr Blvd, Salem, VA 24153, USA", True),
        ("5 Eleventh St, Salem", "5 11th St, Salem, VA 24153, USA", True),
        ("Suite 100, 100 Main St, Salem", "100 Main St, Salem, VA 24153, USA", True),
        ("100 Main St Ste 4, Salem", "100 Main St Ste 4, Salem, VA 24153, USA", True),
        ("100 Main St Suite 4, Salem", "100 Main St #4, Salem, VA 24153, USA", True),
        ("100 Main St, Salem", "100 Main St Unit B, Salem, VA 24153, USA", True),
        ("100 42nd St W, New York", "100 W 42nd St, New York, NY 10036, USA", True),
        ("100 42nd St E, New York", "100 W 42nd St, New York, NY 10036, USA", False),
        ("100 5th Ave South, Brooklyn", "100 5th Ave S, Brooklyn, NY 11215, USA", True),
        ("#100 Oak St, Salem", "100 Elm St, Salem, VA 24153, USA", False),
        ("100 Cedar Dr Martinsville VA", "100 Cedar Ln, Martinsville, VA 24112, USA", False),
        ("100 Main apt 4 Salem VA 24153", "100 Main St, Salem, VA 24153, USA", True),
    ],
)
def test_a_match_on_another_street_is_pointed_out(typed, matched, same) -> None:
    assert street_warning(typed, matched) == [] if same else matched in street_warning(typed, matched)[0]


def test_an_accepted_address_on_another_street_carries_the_warning(monkeypatch) -> None:
    _google(monkeypatch, _found())
    result = AddressTool().normalize("1250 N Main St, Blacksburg")
    assert result.confidence == 0.9 and "1250 S Main St" in result.warnings[0]


_DANVILLE = [{"long_name": "Danville", "types": ["locality", "political"]}]


@pytest.mark.parametrize(
    ("typed", "matched", "places", "same"),
    [
        ("100 Main St, Abingdon, VA 24210", "100 Main St, Danville, VA 24541, USA", _DANVILLE, False),
        ("100 Main St Abingdon VA", "100 Main St, Danville, VA 24541, USA", _DANVILLE, False),
        ("100 Main St Danville VA", "100 Main St, Danville, VA 24541, USA", _DANVILLE, True),
        ("100 Main St, Danville, SC", "100 Main St, Danville, VA 24541, USA", _DANVILLE, False),
        # The same ZIP: Belle Meade's mail says Nashville.
        ("1 Oak St, Belle Meade, TN 37205", "1 Oak St, Nashville, TN 37205, USA", [], True),
        ("1 A St, Fairfax, VA", "1 A St, Vienna, VA 22180, USA", [{"long_name": "Fairfax County", "types": ["administrative_area_level_2"]}], True),
        ("37-06 30th Ave, Queens, NY", "37-06 30th Ave, Astoria, NY 11103, USA", [{"long_name": "Queens", "types": ["sublocality"]}], True),
        ("10 Oak St, Mount Juliet, TN", "10 Oak St, Mt. Juliet, TN 37122, USA", [], True),
        # The "Ct" is a street and not Connecticut.
        ("100 Main Ct, Danville", "100 Main Ct, Danville, VA 24541, USA", _DANVILLE, True),
    ],
)
def test_a_match_in_another_town_is_pointed_out(typed, matched, places, same) -> None:
    warnings = place_warning(typed, matched, places)
    assert warnings == [] if same else matched in warnings[0]


def test_the_built_in_address_is_only_blacksburg_virginia(monkeypatch) -> None:
    sent = _google(monkeypatch, _found("250", state="SC"))
    AddressTool().normalize("250 S Main St, Blacksburg, SC 29702")
    assert sent
