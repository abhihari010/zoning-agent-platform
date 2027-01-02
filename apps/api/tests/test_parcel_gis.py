from __future__ import annotations

import json

import httpx
import pytest

from app.models import ParcelResult
from app.tools import parcel_gis
from app.tools.parcel_tool import ParcelTool


BLACKSBURG_LAT = 37.200801
BLACKSBURG_LNG = -80.395809


def _arcgis_payload(**attributes: object) -> dict[str, object]:
    return {"features": [{"attributes": attributes}]}


@pytest.fixture(autouse=True)
def _enable_gis_with_a_clean_cache(monkeypatch):
    # conftest turns the lookup off for the suite at large; these tests are the ones
    # that exercise it, always against a stubbed transport.
    monkeypatch.setenv("PARCEL_GIS_ENABLED", "true")
    parcel_gis.clear_cache()
    yield
    parcel_gis.clear_cache()


def _stub_get(monkeypatch, payload, *, capture: dict | None = None):
    def fake_get(url, params=None, timeout=None, headers=None):
        if capture is not None:
            capture["url"] = url
            capture["params"] = params
            capture["timeout"] = timeout
            capture["headers"] = headers
        return httpx.Response(200, json=payload, request=httpx.Request("GET", url))

    monkeypatch.setattr(parcel_gis.httpx, "get", fake_get)


def test_lookup_maps_zoning_code_to_district(monkeypatch):
    captured: dict = {}
    _stub_get(
        monkeypatch,
        _arcgis_payload(ZONING="R-4", PARCEL_ID="090112", JURISDICTI="BLACKSBURG"),
        capture=captured,
    )

    result = parcel_gis.lookup("blacksburg-va", BLACKSBURG_LAT, BLACKSBURG_LNG)

    assert result is not None
    assert result.zoning_code == "R-4"
    assert result.district == "residential-low-density"
    assert result.parcel_id == "090112"

    geometry = json.loads(captured["params"]["geometry"])
    assert geometry == {
        "x": BLACKSBURG_LNG,
        "y": BLACKSBURG_LAT,
        "spatialReference": {"wkid": 4326},
    }
    assert captured["params"]["spatialRel"] == "esriSpatialRelIntersects"
    # Arlington's server 404s httpx's default User-Agent.
    assert not captured["headers"]["User-Agent"].startswith("python-httpx")


def test_lookup_folds_separator_differences_between_layer_and_ordinance(monkeypatch):
    # The layer records "R1"; christiansburg's ordinance article reads "R-1".
    _stub_get(monkeypatch, _arcgis_payload(ZONING="R1", PARCEL_ID="1", JURISDICTI="CHRISTIANSBURG"))

    result = parcel_gis.lookup("christiansburg-va", 37.13, -80.41)

    assert result is not None
    assert result.district == "residential-low-density"


def test_lookup_rejects_a_parcel_in_a_different_jurisdiction(monkeypatch):
    # Shared county layer: a geocode just outside the town limits must not be answered
    # with the county's zoning under the town's name.
    _stub_get(monkeypatch, _arcgis_payload(ZONING="R2", PARCEL_ID="015255", JURISDICTI="MONTGOMERY"))

    assert parcel_gis.lookup("blacksburg-va", BLACKSBURG_LAT, BLACKSBURG_LNG) is None


def test_lookup_reports_an_unmapped_code_without_guessing(monkeypatch):
    _stub_get(monkeypatch, _arcgis_payload(ZONING="UNIV", PARCEL_ID="42", JURISDICTI="BLACKSBURG"))

    result = parcel_gis.lookup("blacksburg-va", BLACKSBURG_LAT, BLACKSBURG_LNG)

    assert result is not None
    assert result.zoning_code == "UNIV"
    assert result.district is None


def test_lookup_returns_none_when_upstream_fails(monkeypatch):
    def boom(url, params=None, timeout=None, headers=None):
        raise httpx.ConnectTimeout("upstream down")

    monkeypatch.setattr(parcel_gis.httpx, "get", boom)

    assert parcel_gis.lookup("blacksburg-va", BLACKSBURG_LAT, BLACKSBURG_LNG) is None


def test_lookup_returns_none_on_an_arcgis_error_payload(monkeypatch):
    _stub_get(monkeypatch, {"error": {"code": 400, "message": "Invalid geometry"}})

    assert parcel_gis.lookup("blacksburg-va", BLACKSBURG_LAT, BLACKSBURG_LNG) is None


def test_lookup_skips_unconfigured_jurisdictions_and_missing_coordinates(monkeypatch):
    def unexpected(url, params=None, timeout=None, headers=None):  # pragma: no cover - must not run
        raise AssertionError("no network call expected")

    monkeypatch.setattr(parcel_gis.httpx, "get", unexpected)

    assert parcel_gis.lookup("richmond-va", BLACKSBURG_LAT, BLACKSBURG_LNG) is None
    assert parcel_gis.lookup("blacksburg-va", None, None) is None


def test_lookup_is_disabled_by_settings(monkeypatch):
    def unexpected(url, params=None, timeout=None, headers=None):  # pragma: no cover - must not run
        raise AssertionError("no network call expected")

    monkeypatch.setattr(parcel_gis.httpx, "get", unexpected)
    monkeypatch.setenv("PARCEL_GIS_ENABLED", "false")

    assert parcel_gis.lookup("blacksburg-va", BLACKSBURG_LAT, BLACKSBURG_LNG) is None


def test_lookup_caches_repeat_requests(monkeypatch):
    calls = {"n": 0}

    def counting_get(url, params=None, timeout=None, headers=None):
        calls["n"] += 1
        return httpx.Response(
            200,
            json=_arcgis_payload(ZONING="DC", PARCEL_ID="150029", JURISDICTI="BLACKSBURG"),
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(parcel_gis.httpx, "get", counting_get)

    for _ in range(3):
        assert parcel_gis.lookup("blacksburg-va", 37.228082, -80.412765) is not None

    assert calls["n"] == 1


def test_parcel_tool_uses_gis_when_no_fixture_matches(monkeypatch):
    _stub_get(monkeypatch, _arcgis_payload(ZONING="GC", PARCEL_ID="029406", JURISDICTI="BLACKSBURG"))

    result = ParcelTool().lookup(
        "9999 Unlisted Ave, Blacksburg, VA",
        37.184805,
        -80.408010,
        "blacksburg-va",
    )

    assert result.zoning_district == "commercial-employment"
    assert result.zoning_code == "GC"
    assert result.parcel_id == "029406"
    assert result.method == "gis_lookup"
    # Must clear the orchestrator's 0.7 district-confidence gate to reach retrieval.
    assert result.confidence >= 0.7


def test_parcel_tool_prefers_a_fixture_over_the_network(monkeypatch):
    def unexpected(url, params=None, timeout=None, headers=None):  # pragma: no cover - must not run
        raise AssertionError("no network call expected")

    monkeypatch.setattr(parcel_gis.httpx, "get", unexpected)

    result = ParcelTool().lookup(
        "810 Ellett Rd, Blacksburg, VA",
        37.200801,
        -80.395809,
        "blacksburg-va",
    )

    assert result.method == "gis_verified"
    assert result.zoning_district == "residential-low-density"


def test_parcel_tool_has_no_district_when_gis_is_silent(monkeypatch):
    _stub_get(monkeypatch, {"features": []})

    result = ParcelTool().lookup(
        "9999 Industrial Way, Blacksburg, VA",
        37.19,
        -80.39,
        "blacksburg-va",
    )

    assert result.zoning_district is None
    assert result.method == "unknown"


@pytest.mark.parametrize("fails", ["zoning layer", "town boundary"])
def test_an_outage_is_not_remembered(monkeypatch, fails):
    """One timeout used to answer for that address until the server restarted."""
    down = True

    def fake_get(url, params=None, timeout=None, headers=None):
        is_town = "boundary.test" in url
        if down and is_town == (fails == "town boundary"):
            raise httpx.ReadTimeout("slow")
        attributes = {"NAME": "Bridgewater"} if is_town else {"ZONING": "R-1"}
        hit = is_town or fails == "zoning layer"
        payload = _arcgis_payload(**attributes) if hit else {"features": []}
        return httpx.Response(200, json=payload, request=httpx.Request("GET", url))

    config = {
        "url": "https://zoning.test/0", "zoning_field": "ZONING", "district_categories": {"R-1": "residential-low-density"},
        "outside_boundary": {"url": "https://boundary.test/0", "name_field": "NAME"},
    }  # fmt: skip
    monkeypatch.setattr(parcel_gis, "load_gis_sources", lambda: {"test-va": config})
    monkeypatch.setattr(parcel_gis.httpx, "get", fake_get)

    assert parcel_gis.lookup("test-va", 38.0, -78.0) is None
    down = False
    found = parcel_gis.lookup("test-va", 38.0, -78.0)
    assert found.zoning_code == ("R-1" if fails == "zoning layer" else "Bridgewater")
    monkeypatch.undo()


def test_parcel_tool_does_not_guess_a_district_for_an_unmapped_code(monkeypatch):
    _stub_get(monkeypatch, _arcgis_payload(ZONING="UNIV", PARCEL_ID="42", JURISDICTI="BLACKSBURG"))

    result = ParcelTool().lookup(
        "9999 Unlisted Ave, Blacksburg, VA",
        BLACKSBURG_LAT,
        BLACKSBURG_LNG,
        "blacksburg-va",
    )

    assert result.zoning_district is None
    assert result.zoning_code == "UNIV"
    assert result.confidence < 0.7
    assert result.warnings and "UNIV" in result.warnings[0]


def test_configured_layers_have_the_fields_the_query_needs():
    for jurisdiction_id, config in parcel_gis.load_gis_sources().items():
        provider = config.get("provider", "arcgis")
        assert provider in ("arcgis", "arcgis_layer_per_district", "stored_map", "boundary_only"), jurisdiction_id
        if provider == "boundary_only":
            assert config["outside_boundary"]["url"].startswith("https://"), jurisdiction_id
            continue
        if provider == "stored_map":
            mapped = {f["properties"][config["zoning_field"]] for f in parcel_gis._load_zoning_map(config["file"])}
            assert mapped == set(config["district_categories"]), jurisdiction_id
            assert config.get("map_note"), jurisdiction_id  # a stored map goes out of date
            continue
        assert config.get("url", "").startswith("https://"), jurisdiction_id
        assert config.get("zoning_field"), jurisdiction_id
        if provider == "arcgis_layer_per_district":
            # Without the id -> name map there is nothing to read the code from.
            assert config.get("layers"), jurisdiction_id
        # The guard only runs when both halves are present, so a lone one is a silent
        # hole: a shared county layer would answer with a neighbouring town's zoning.
        assert bool(config.get("jurisdiction_field")) == bool(config.get("jurisdiction_value")), jurisdiction_id


def test_every_derived_district_category_records_its_evidence():
    # "Derived from the city's own ordinance, never guessed" is only checkable if the
    # sentence behind each mapping is committed alongside it.
    evidence_path = parcel_gis.GIS_SOURCES_PATH.with_name("parcel_gis_district_evidence.json")
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    for jurisdiction_id, config in parcel_gis.load_gis_sources().items():
        if config.get("curated"):
            continue
        recorded = evidence.get(jurisdiction_id, {})
        missing = sorted(set(config["district_categories"]) - set(recorded))
        assert not missing, f"{jurisdiction_id}: {missing}"


def test_configured_district_categories_use_the_known_vocabulary():
    known = {
        "residential-low-density",
        "commercial-employment",
        "industrial-zone",
        "mixed-use-core",
        "agricultural",
    }
    sources = parcel_gis.load_gis_sources()

    assert sources, "expected at least one configured jurisdiction"
    for jurisdiction_id, config in sources.items():
        if config.get("provider") == "boundary_only":
            continue
        categories = config["district_categories"]
        assert categories, f"{jurisdiction_id} has no district categories"
        for code, district in categories.items():
            assert district in known, f"{jurisdiction_id}:{code} -> {district}"


def test_intake_carries_the_jurisdictions_own_zoning_code_into_the_report(monkeypatch):
    # The point of the lookup is that a report can say "your parcel is zoned R-4" rather
    # than only the coarse bucket, so the code has to survive intake and reach the
    # trust indicators the frontend renders.
    _stub_get(monkeypatch, _arcgis_payload(ZONING="DC", PARCEL_ID="150029", JURISDICTI="BLACKSBURG"))

    from app.orchestrator.pipeline_context import PipelineContext
    from app.tools.intake_tool import IntakeTool

    context = PipelineContext(
        project_description="Open a small bakery in an existing storefront.",
        combined_description="Open a small bakery in an existing storefront.",
        raw_address="250 S Main St, Blacksburg, VA",
        district="unknown",
        jurisdiction_id="blacksburg-va",
    )
    resolved = ParcelResult(
        parcel_id="150029",
        zoning_district="mixed-use-core",
        zoning_code="DC",
        confidence=0.9,
        method="gis_lookup",
    )
    monkeypatch.setattr(ParcelTool, "lookup", lambda *args, **kwargs: resolved)

    IntakeTool().extract(context)

    assert context.zoning_code == "DC"
    assert context.district == "mixed-use-core"


def test_layer_per_district_service_reads_the_district_from_the_layer_name(monkeypatch):
    # Springfield, TN draws each district as its own layer instead of storing a code
    # column, so the answer is whichever layer contains the point.
    captured: dict = {}
    _stub_get(
        monkeypatch,
        {"layers": [{"id": 12, "features": [{"attributes": {"OBJECTID": 1}}]},
                    {"id": 21, "features": []}]},
        capture=captured,
    )

    result = parcel_gis.lookup("springfield-tn", 36.509, -86.885)

    assert result is not None
    assert result.zoning_code == "R10"
    assert result.district == "residential-low-density"
    # One request for the whole service, not one per district.
    assert "layerDefs" in captured["params"]


def test_layer_per_district_declines_when_two_layers_claim_the_point(monkeypatch):
    _stub_get(
        monkeypatch,
        {"layers": [{"id": 12, "features": [{"attributes": {"OBJECTID": 1}}]},
                    {"id": 11, "features": [{"attributes": {"OBJECTID": 2}}]}]},
    )

    assert parcel_gis.lookup("springfield-tn", 36.509, -86.885) is None


def test_parcel_tool_flags_a_parcel_the_layer_puts_outside_the_jurisdiction(monkeypatch):
    # Metro Nashville's layer marks Belle Meade, Berry Hill, Forest Hills and Oak Hill
    # "Satellite City": inside Davidson County, but zoned by their own councils.
    _stub_get(monkeypatch, _arcgis_payload(ZONE_DESC="Satellite City"))

    result = ParcelTool().lookup("4705 Harding Pike, Nashville, TN", 36.12039, -86.85235, "nashville-davidson-tn")

    assert result.method == "gis_outside_jurisdiction"
    assert result.zoning_district is None
    assert result.zoning_code == "Satellite City"


def test_lookup_flags_a_town_the_county_layer_names(monkeypatch):
    # Fairfax County's layer also carries the Towns of Herndon and Vienna, which zone
    # their own land; a "Vienna, VA" postal address may be either.
    monkeypatch.setitem(
        parcel_gis.load_gis_sources(),
        "fake-county-va",
        {
            "url": "https://example.test/Zoning/FeatureServer/0",
            "zoning_field": "ZONECODE",
            "jurisdiction_field": "JURISDICTION",
            "jurisdiction_value": "FAKE COUNTY",
            "outside_jurisdiction_values": ["TOWN OF VIENNA"],
        },
    )
    _stub_get(monkeypatch, _arcgis_payload(ZONECODE="AC", JURISDICTION="TOWN OF VIENNA"))
    town = parcel_gis.lookup("fake-county-va", 38.9012, -77.2653)
    assert town is not None and town.outside_jurisdiction and town.zoning_code == "TOWN OF VIENNA"

    parcel_gis.clear_cache()
    _stub_get(monkeypatch, _arcgis_payload(ZONECODE="AC", JURISDICTION="SOME OTHER PLACE"))
    assert parcel_gis.lookup("fake-county-va", 38.9012, -77.2653) is None


def test_lookup_names_the_town_where_the_county_layer_is_blank(monkeypatch):
    # Rockingham County's zoning layer stops at each town's edge, and geocoders file a
    # Bridgewater address under the county.
    boundary = {"features": [{"attributes": {"OFFICIAL_NAME": "Town of Bridgewater"}}]}

    def fake_get(url, params=None, timeout=None, headers=None):
        payload = boundary if "Corporate_Boundaries" in url else {"features": []}
        return httpx.Response(200, json=payload, request=httpx.Request("GET", url))

    monkeypatch.setattr(parcel_gis.httpx, "get", fake_get)
    town = parcel_gis.lookup("rockingham-county-va", 38.3821, -78.9767)
    assert town is not None and town.outside_jurisdiction and town.zoning_code == "Town of Bridgewater"
    assert town.district is None

    # Blank and in no town either: still no answer, not "outside".
    parcel_gis.clear_cache()
    boundary["features"] = []
    assert parcel_gis.lookup("rockingham-county-va", 38.3821, -78.9767) is None


def test_a_boundary_layer_without_a_name_column_uses_the_configured_name(monkeypatch):
    # Culpeper County's layer for its one town holds only a web page title.
    def fake_get(url, **kwargs):
        rows = [{"attributes": {"Title": "Click Here for Projects"}}] if "TownofCulpeper" in url else []
        return httpx.Response(200, json={"features": rows}, request=httpx.Request("GET", url))

    monkeypatch.setattr(parcel_gis.httpx, "get", fake_get)
    town = parcel_gis.lookup("culpeper-county-va", 38.4731, -77.9966)
    assert town.outside_jurisdiction and town.zoning_code == "Town of Culpeper"


def test_a_town_the_county_layer_also_draws_is_checked_first(monkeypatch):
    # Hanover County's zoning layer covers the Town of Ashland, which has its own ordinance.
    town = {"rows": [{"attributes": {"GlobalID": "x"}}]}

    def fake_get(url, **kwargs):
        if "Ashland_Boundary" in url and town["rows"] is None:
            raise httpx.ConnectTimeout("down")
        rows = town["rows"] if "Ashland_Boundary" in url else [{"attributes": {"CLASS": "B-1"}}]
        return httpx.Response(200, json={"features": rows}, request=httpx.Request("GET", url))

    monkeypatch.setattr(parcel_gis.httpx, "get", fake_get)
    found = parcel_gis.lookup("hanover-county-va", 37.7590, -77.4797)
    assert found.outside_jurisdiction and found.zoning_code == "Town of Ashland"

    parcel_gis.clear_cache()
    town["rows"] = []
    assert parcel_gis.lookup("hanover-county-va", 37.7590, -77.4797).zoning_code == "B-1"

    # Can't tell whether it is in the town: no answer beats the county's.
    parcel_gis.clear_cache()
    town["rows"] = None
    assert parcel_gis.lookup("hanover-county-va", 37.7590, -77.4797) is None


def test_a_blank_spot_inside_the_city_itself_is_not_outside_it(monkeypatch):
    # "Johnson City, TN" is also the postal name for land the city does not zone.
    name = {}

    def fake_get(url, params=None, timeout=None, headers=None):
        features = [{"attributes": {"NAME": name["is"]}}] if "GeopoliticalArea" in url else []
        return httpx.Response(200, json={"features": features}, request=httpx.Request("GET", url))

    monkeypatch.setattr(parcel_gis.httpx, "get", fake_get)
    name["is"] = "Johnson City"
    assert parcel_gis.lookup("johnson-city-tn", 36.3165, -82.353) is None
    parcel_gis.clear_cache()
    name["is"] = "Washington County"
    county = parcel_gis.lookup("johnson-city-tn", 36.22, -82.50)
    assert county is not None and county.outside_jurisdiction and county.zoning_code == "Washington County"


def test_a_road_inside_the_city_limits_is_not_outside_the_city(monkeypatch):
    # Mt. Juliet's zoning skips roads; much of the county also has a "Mt. Juliet" address (#385).
    limits = {"rows": [{"attributes": {"NAME": "MT. JULIET"}}]}

    def fake_get(url, **kwargs):
        if "Administration_City" in url and limits["rows"] is None:
            raise httpx.ConnectTimeout("down")
        rows = limits["rows"] if "Administration_City" in url else []
        return httpx.Response(200, json={"features": rows}, request=httpx.Request("GET", url))

    monkeypatch.setattr(parcel_gis.httpx, "get", fake_get)
    assert parcel_gis.lookup("mt-juliet-tn", 36.2, -86.514) is None

    parcel_gis.clear_cache()
    limits["rows"] = []
    county = parcel_gis.lookup("mt-juliet-tn", 36.1529, -86.4754)
    assert county.outside_jurisdiction and county.zoning_code == "outside the city limits"

    # Can't tell a road from outside: say nothing.
    parcel_gis.clear_cache()
    limits["rows"] = None
    assert parcel_gis.lookup("mt-juliet-tn", 36.2, -86.514) is None


def test_a_stored_zoning_map_needs_no_live_layer(monkeypatch):
    # Germantown publishes its zoning only as a PDF, so its shapes are kept in the repo (#383).
    def fake_get(url, **kwargs):
        raise httpx.ConnectTimeout("down")

    monkeypatch.setattr(parcel_gis.httpx, "get", fake_get)
    found = parcel_gis.lookup("germantown-tn", 35.114776, -89.802872)
    assert (found.zoning_code, found.district) == ("C-2", "commercial-employment")
    # The map prints RE-1; the ordinance says R-E-1.
    assert ParcelTool().lookup("1 Main St", 35.050391, -89.762763, "germantown-tn").zoning_code == "R-E-1"

    # Off the map, only the city limits layer can say a point is outside the city.
    assert parcel_gis.lookup("germantown-tn", 35.05, -89.66) is None
    parcel_gis.clear_cache()
    _stub_get(monkeypatch, {"features": []})
    assert parcel_gis.lookup("germantown-tn", 35.05, -89.66).outside_jurisdiction


def test_a_stored_map_leaves_out_holes_and_places_two_districts_claim(monkeypatch, tmp_path):
    def square(low, high):
        return [[low, low], [high, low], [high, high], [low, high], [low, low]]

    shapes = {"A": [square(0, 10), square(4, 6)], "B": [square(4, 5)], "C": [square(8, 12)]}
    features = [{"properties": {"Z": z}, "geometry": {"coordinates": rings}} for z, rings in shapes.items()]
    (tmp_path / "x").write_text(json.dumps({"features": features}))
    monkeypatch.setattr(parcel_gis, "ZONING_MAPS_DIR", tmp_path)

    def at(x, y):
        return (parcel_gis._query_stored_map({"file": "x"}, y, x) or {}).get("Z")

    assert [at(1, 1), at(4.5, 4.5), at(5.5, 5.5), at(9, 9), at(11, 11), at(20, 1)] == ["A", "B", None, None, "C", None]


def test_danville_map_codes_become_the_ordinances_own():
    """The map's ``SR`` was read as SR-R, and ``IM`` matched no M-I section (#322)."""

    from app.source_classifier import classify_source, load_classification_rules
    from app.models import SourceRegistryEntry

    pack = parcel_gis.GIS_SOURCES_PATH.parent / "source_packs" / "va" / "danville-va" / "manifest.json"
    rules = load_classification_rules(pack)
    sources = [SourceRegistryEntry(**s) for s in json.loads(pack.read_text(encoding="utf-8"))["sources"]]
    ordinance = {code for s in sources for code in classify_source(s, rules)[0]}
    config = parcel_gis.load_gis_sources()["danville-va"]

    assert parcel_gis.ordinance_code("danville-va", "IM") == "M-I"
    assert parcel_gis.ordinance_code("danville-va", None) is None
    assert parcel_gis.ordinance_code("norfolk-va", "SF-6") == "SF-6"
    assert {parcel_gis.ordinance_code("danville-va", c) for c in config["district_categories"]} <= ordinance


def test_new_york_overlay_and_special_district_maps_decide_over_the_base_district(monkeypatch):
    maps = {"nyzd": {"ZONEDIST": "R6"}, "nyco": {}, "nysp": {}}

    def fake_get(url, params=None, timeout=None, headers=None):
        found = maps[next(name for name in maps if f"/{name}/" in url)]
        if found is None:
            raise httpx.ConnectError("down")
        found = found if isinstance(found, list) else [found] if found else []
        payload = {"features": [{"attributes": each} for each in found]}
        return httpx.Response(200, json=payload, request=httpx.Request("GET", url))

    monkeypatch.setattr(parcel_gis.httpx, "get", fake_get)

    def lookup():
        parcel_gis.clear_cache()
        return parcel_gis.lookup("new-york-city-ny", 40.7, -73.9)

    assert (lookup().zoning_code, lookup().district) == ("R6", "residential-low-density")
    maps["nyco"] = {"OVERLAY": "C2-4"}
    assert (lookup().zoning_code, lookup().district) == ("C2-4", "commercial-employment")
    maps["nysp"] = {"SDNAME": "Special Clinton District"}
    assert (lookup().zoning_code, lookup().district) == ("C2-4 in the Special Clinton District", None)
    # Where two special districts overlap, both are named, so neither one's rules answer alone.
    maps["nysp"] = [{"SDNAME": "Special Midtown District"}, {"SDNAME": "Special Clinton District "}]
    assert lookup().zoning_code == "C2-4 in the Special Clinton District and the Special Midtown District"
    assert lookup().district is None
    # A map that is down must not leave the base district's rules standing.
    maps["nysp"] = None
    assert lookup() is None


@pytest.mark.parametrize(
    "county", ["loudoun-county-va", "prince-william-county-va", "albemarle-county-va", "fairfax-county-va", "roanoke-county-va"]
)
def test_a_town_inside_the_county_is_not_answered_from_the_countys_rules(monkeypatch, county):
    town = {"features": [{"attributes": {"NAME": "Leesburg town"}}]}
    reply = {"tigerweb": town}

    def fake_get(url, **_):
        payload = reply.get("tigerweb", {"features": []}) if "tigerweb" in url else {"features": []}
        return httpx.Response(200, json=payload, request=httpx.Request("GET", url))

    monkeypatch.setattr(parcel_gis.httpx, "get", fake_get)
    found = parcel_gis.lookup(county, 39.1157, -77.5636)
    assert found is not None and found.outside_jurisdiction and found.zoning_code == "Leesburg town"

    reply.clear()
    parcel_gis.clear_cache()
    assert parcel_gis.lookup(county, 39.0438, -77.4874) is None  # in no town: the county's, district unknown


@pytest.mark.parametrize(
    ("county", "field", "code"),
    [
        ("loudoun-county-va", "ZO_ZONE", "TOWNS"),
        ("prince-william-county-va", "ZoningDistrict", "TWN"),
        ("albemarle-county-va", "Zoning", "Town of Scottsville"),
    ],
)
def test_a_town_the_countys_own_map_marks_is_outside_it(monkeypatch, county, field, code):
    """These maps fill their towns with a code of their own, so the Census is never asked."""

    def fake_get(url, **_):
        return httpx.Response(200, json={"features": [{"attributes": {field: code}}]}, request=httpx.Request("GET", url))

    monkeypatch.setattr(parcel_gis.httpx, "get", fake_get)
    found = parcel_gis.lookup(county, 39.1157, -77.5636)
    assert found is not None and found.outside_jurisdiction


def test_two_districts_at_one_point_give_no_district(monkeypatch):
    def features(*codes):
        return {"features": [{"attributes": {"ZONING": code}} for code in codes]}

    config = {"url": "https://gis.test/0", "zoning_field": "ZONING", "district_categories": {"CC": "mixed-use-core"}}
    monkeypatch.setattr(parcel_gis, "load_gis_sources", lambda: {"test-va": config})

    _stub_get(monkeypatch, features("CC", "W-1"))
    assert parcel_gis.lookup("test-va", 1.0, 1.0) is None
    # Stacked parcels in one district are not a conflict.
    _stub_get(monkeypatch, features("CC", "CC"))
    assert parcel_gis.lookup("test-va", 2.0, 2.0).zoning_code == "CC"
    monkeypatch.undo()


def test_henrico_conditional_codes_use_their_base_district():
    # Sec. 24-3603: the map writes a base district rezoned with conditions as "R-6C" (#556).
    from app.tools.parcel_gis import load_gis_sources, map_note, ordinance_code

    assert ordinance_code("henrico-county-va", "B-2C") == "B-2"
    assert ordinance_code("henrico-county-va", "R-2AC") == "R-2A"
    assert ordinance_code("henrico-county-va", "B-2") == "B-2"
    codes = load_gis_sources()["henrico-county-va"]["ordinance_codes"]
    assert codes and all(code == f"{base}C" for code, base in codes.items())
    assert "conditions" in map_note("henrico-county-va")


def test_use_table_marks_are_put_in_words():
    # Henrico's "R" (by right) was read as "restricted", and its "P" needs a permit (Sec. 24-4202, #556).
    from app.tools.compliance_tool import _mark_in_words
    from app.tools.parcel_gis import use_table_marks

    marks = use_table_marks("henrico-county-va")
    text = "Restaurant | [B-3 = R]\nBar | [B-3 = R/P]\nKennel | [B-3 = X]\nFarm | [B-3 = —]"
    assert _mark_in_words(text, "B-3", marks).split("\n") == [
        "Restaurant | [B-3 = R, allowed by right]",
        "Bar | [B-3 = R/P, allowed by right or needs a Provisional Use Permit]",
        "Kennel | [B-3 = X]",
        "Farm | [B-3 = —, prohibited]",
    ]
    assert _mark_in_words("Inn | [AR = S*]", "AR", use_table_marks("bedford-county-va")) == "Inn | [AR = S*, needs a special use permit]"
    assert "Planning Commission" in _mark_in_words("Inn | [PRD = R*]", "PRD", use_table_marks("bedford-county-va"))
    assert use_table_marks("fairfax-county-va") == {} and _mark_in_words(text, "B-3", {}) == text


def test_loudoun_transition_subdistricts_use_their_districts_column():
    # Sec. 2.03.01: TR-3UBF/LF and TR-3LBR are subdistricts of TR-3; Table 3.02.03 has one TR-3 column (#558).
    from app.tools.parcel_gis import ordinance_code

    assert ordinance_code("loudoun-county-va", "TR3UBF") == "TR-3"
    assert ordinance_code("loudoun-county-va", "TR1LF") == "TR-1"
    assert ordinance_code("loudoun-county-va", "TR10") == "TR10"
