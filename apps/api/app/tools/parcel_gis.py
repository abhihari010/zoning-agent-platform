"""Runtime zoning-district lookup against a jurisdiction's published GIS layer.

Zoning is a per-municipality legal designation, so no global geocoder carries it --
each city or county publishes its own parcel/zoning layer. This module turns the
coordinates we already get from the Google geocode into that jurisdiction's real
district code, and maps the code onto the coarse vocabulary the source packs are
tagged with.

Every failure path returns ``None``. A zoning answer must never depend on a third
party staying up: when the lookup cannot answer, the caller falls back to exactly
the behaviour it had before this module existed.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import httpx

from app.settings import get_settings

logger = logging.getLogger(__name__)

GIS_SOURCES_PATH = Path(__file__).resolve().parents[1] / "data" / "parcel_gis_sources.json"
ZONING_MAPS_DIR = GIS_SOURCES_PATH.parent / "zoning_maps"
# Arlington County's ArcGIS server answers httpx's default User-Agent with a 404, so
# every lookup identifies itself instead.
HEADERS = {"User-Agent": "zoning-agent/1.0 (+https://github.com/abhihari010/zoning-agent-platform)"}


@dataclass(frozen=True)
class ParcelGisResult:
    parcel_id: str | None
    zoning_code: str
    district: str | None
    attribution: str
    # The layer itself says this parcel is outside the jurisdiction it was queried
    # for -- Metro Nashville marks its satellite cities ZONE_DESC "Satellite City".
    outside_jurisdiction: bool = False


@lru_cache(maxsize=1)
def load_gis_sources() -> dict[str, Any]:
    if not GIS_SOURCES_PATH.exists():
        return {}
    try:
        with GIS_SOURCES_PATH.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, json.JSONDecodeError):
        logger.exception("Failed to load parcel GIS sources")
        return {}
    jurisdictions = payload.get("jurisdictions") if isinstance(payload, dict) else None
    return jurisdictions if isinstance(jurisdictions, dict) else {}


def lookup(jurisdiction_id: str, lat: float | None, lng: float | None) -> ParcelGisResult | None:
    """Resolve a parcel's zoning district from coordinates, or ``None``."""

    settings = get_settings()
    if not settings.parcel_gis_enabled:
        return None
    if not jurisdiction_id or lat is None or lng is None:
        return None
    if jurisdiction_id not in load_gis_sources():
        return None

    # Cached on the exact coordinates: a repeat request for the same address gets the
    # same floats back from the geocoder, so this collapses to one upstream call.
    # Rounding was tried and rejected -- it can walk a point across a parcel boundary.
    # A failure is caught out here so that the cache never holds one.
    try:
        return _lookup_cached(
            jurisdiction_id,
            float(lat),
            float(lng),
            settings.parcel_gis_timeout_seconds,
        )
    except Exception:  # noqa: BLE001 - an upstream outage must not fail the request
        logger.warning("Parcel GIS lookup failed for %s", jurisdiction_id, exc_info=True)
        return None


def map_note(jurisdiction_id: str | None) -> str | None:
    """What every answer must say about this jurisdiction's map, e.g. the date of a stored one."""
    return (load_gis_sources().get(jurisdiction_id or "") or {}).get("map_note")


def new_building_review(jurisdiction_id: str | None, zoning_code: str | None) -> dict[str, Any] | None:
    """The rule that a new building in this district needs a review its use alone would not, if any."""
    rules = (load_gis_sources().get(jurisdiction_id or "") or {}).get("new_building_reviews") or []
    return next((rule for rule in rules if rule["zoning_code_contains"] in (zoning_code or "")), None)


def outside_fallback(jurisdiction_id: str | None, outside_name: str | None) -> str | None:
    """The covered jurisdiction that zones a parcel this one's layer marks as outside, if any.

    "Herndon" is the postal name of a town and of a wide area of Fairfax County around it,
    so an address outside the town is the county's to answer, not an unsupported place.
    """

    config = load_gis_sources().get(jurisdiction_id or "") or {}
    return (config.get("outside_fallback") or {}).get(outside_name or "")


def clear_cache() -> None:
    _lookup_cached.cache_clear()
    _load_zoning_map.cache_clear()
    load_gis_sources.cache_clear()


@lru_cache(maxsize=2048)
def _lookup_cached(
    jurisdiction_id: str,
    lat: float,
    lng: float,
    timeout_seconds: float,
) -> ParcelGisResult | None:
    config = load_gis_sources().get(jurisdiction_id) or {}
    provider = str(config.get("provider", "arcgis"))
    if provider == "boundary_only":  # no zoning map, but the towns inside still zone themselves
        return _town_at(config, lat, lng, timeout_seconds)
    if provider not in ("arcgis", "arcgis_layer_per_district", "stored_map"):
        return None

    if provider == "arcgis_layer_per_district":
        return _lookup_layer_per_district(config, lat, lng, timeout_seconds)
    # Hanover County's layer also draws the Town of Ashland, which has its own ordinance,
    # so ask the town boundary first. If that fails, no answer beats the county's.
    if (config.get("outside_boundary") or {}).get("check_first"):
        town = _town_at(config, lat, lng, timeout_seconds)
        if town:
            return town
    if provider == "stored_map":
        attributes = _query_stored_map(config, lat, lng)
    else:
        found = _query_arcgis_all(config, lat, lng, timeout_seconds)
        field = str(config.get("zoning_field", "ZONING"))
        codes = {code for each in found if (code := str(each.get(field) or "").strip())}
        if len(codes) > 1:
            # Which one governs is not knowable here, so no district beats the first one listed.
            logger.warning("%s: %s districts overlap at one point: %s", jurisdiction_id, len(codes), sorted(codes))
            return None
        attributes = found[0] if found else None
    # New York City draws two more maps over its districts (#466). If either fails,
    # no answer beats the base district's.
    special, overlay = (
        _layer_values(config.get(layer), lat, lng, timeout_seconds) if attributes else []
        for layer in ("special_district", "commercial_overlay")
    )

    if attributes is None:
        return _town_at(config, lat, lng, timeout_seconds)

    expected = str(config.get("jurisdiction_value", "")).strip().upper()
    jurisdiction_field = str(config.get("jurisdiction_field", "")).strip()
    if expected and jurisdiction_field:
        actual = str(attributes.get(jurisdiction_field) or "").strip().upper()
        # A shared county layer serves several towns, and a geocode can land on a
        # neighbouring parcel. Answering with the wrong town's zoning is worse than
        # not answering.
        if actual != expected:
            # Some of those other jurisdictions are ones a geocoder files under this
            # one: Fairfax County's layer carries the Towns of Herndon and Vienna,
            # whose postal names also cover much of the unincorporated county. The
            # layer saying "TOWN OF VIENNA" is the only reliable signal of which
            # ordinance governs, so say so rather than answer nothing.
            outside = {str(v).strip().upper() for v in config.get("outside_jurisdiction_values") or []}
            if actual in outside:
                return ParcelGisResult(
                    parcel_id=None,
                    zoning_code=actual,
                    district=None,
                    attribution=str(config.get("attribution", "")).strip(),
                    outside_jurisdiction=True,
                )
            return None

    zoning_code = str(attributes.get(str(config.get("zoning_field", "ZONING"))) or "").strip()
    if not zoning_code:
        return None

    if overlay:
        # A C1 or C2 overlay sets the uses on the residence district's block it is drawn on.
        zoning_code = overlay[0]
    if special:
        # Its own chapter can change the district's uses, so this is a code of its own. Every
        # special district there is named: Midtown's edge also lies in the Clinton district,
        # and a category for Midtown alone must not answer for both.
        zoning_code = f"{zoning_code} in the {' and the '.join(sorted(special))}"

    parcel_id_field = str(config.get("parcel_id_field", "")).strip()
    parcel_id = str(attributes.get(parcel_id_field) or "").strip() if parcel_id_field else ""

    categories = config.get("district_categories")
    district = None
    if isinstance(categories, dict):
        district = _match_category(zoning_code, categories)

    return ParcelGisResult(
        parcel_id=parcel_id or None,
        zoning_code=zoning_code,
        district=district,
        attribution=str(config.get("attribution", "")).strip(),
        outside_jurisdiction=zoning_code in (config.get("outside_jurisdiction_codes") or []),
    )


def _layer_values(layer: dict[str, Any] | None, lat: float, lng: float, timeout_seconds: float) -> list[str]:
    if not layer:
        return []
    found = _query_arcgis_all(layer, lat, lng, timeout_seconds)
    values = (str(attributes.get(layer["zoning_field"]) or "").strip() for attributes in found)
    return list(dict.fromkeys(value for value in values if value))


def _town_at(config: dict[str, Any], lat: float, lng: float, timeout_seconds: float) -> ParcelGisResult | None:
    """Name the town a point is in.

    Rockingham County's zoning layer stops at each town's edge, and a geocoder files a
    Bridgewater address under the county. Without this the county's ordinance would
    answer for a parcel the town zones.
    """

    boundary = config.get("outside_boundary")
    if not isinstance(boundary, dict):
        return None
    name_field = str(boundary.get("name_field", "")).strip()
    attributes = _query_arcgis({"url": boundary.get("url"), "zoning_field": name_field}, lat, lng, timeout_seconds)
    name = str((attributes or {}).get(name_field) or "").strip()
    # Mt. Juliet publishes only its own limits: blank zoning inside them is a road, and a
    # point they don't hold is outside the city, whatever its postal name says.
    if boundary.get("own_limits_only") and attributes is None:
        name = str(boundary["name"])
    # A road or other unzoned gap inside the jurisdiction itself is not "outside" it.
    if not name or name == boundary.get("own_name"):
        return None
    # Culpeper County's one-town layer holds only a web page title, so its config names the town.
    name = str(boundary.get("name") or name)
    return ParcelGisResult(
        parcel_id=None,
        zoning_code=name,
        district=None,
        attribution=str(config.get("attribution", "")).strip(),
        outside_jurisdiction=True,
    )


def _lookup_layer_per_district(
    config: dict[str, Any],
    lat: float,
    lng: float,
    timeout_seconds: float,
) -> ParcelGisResult | None:
    """Resolve against a service that publishes one layer per zoning district.

    Springfield, TN draws each district as its own layer rather than storing the code
    in a column, so the layer's NAME is the code and the answer is whichever layer
    contains the point. ArcGIS answers all of them in a single request via layerDefs,
    so this still costs one round trip.
    """

    layers = config.get("layers")
    if not isinstance(layers, dict) or not layers:
        return None
    layer_ids = sorted(int(layer_id) for layer_id in layers)
    params = {
        "geometry": json.dumps({"x": lng, "y": lat, "spatialReference": {"wkid": 4326}}),
        "geometryType": "esriGeometryPoint",
        "inSR": "4326",
        "spatialRel": "esriSpatialRelIntersects",
        "layerDefs": json.dumps([{"layerId": i, "outFields": "OBJECTID"} for i in layer_ids]),
        "returnGeometry": "false",
        "f": "json",
    }
    response = httpx.get(str(config.get("url", "")).rstrip("/") + "/query",
                         params=params, timeout=timeout_seconds, headers=HEADERS)
    response.raise_for_status()
    payload = response.json()
    if isinstance(payload, dict) and payload.get("error"):
        raise ValueError(f"ArcGIS query returned an error: {payload['error']}")

    hits = [str(layer.get("id")) for layer in (payload.get("layers") or []) if layer.get("features")]
    # Overlapping planned-development layers can both answer; without a single winner
    # the honest result is no district rather than an arbitrary pick.
    if len(hits) != 1:
        return None

    zoning_code = str(layers.get(hits[0]) or "").strip()
    if not zoning_code:
        return None
    categories = config.get("district_categories")
    return ParcelGisResult(
        parcel_id=None,
        zoning_code=zoning_code,
        district=_match_category(zoning_code, categories) if isinstance(categories, dict) else None,
        attribution=str(config.get("attribution", "")).strip(),
    )


@lru_cache(maxsize=8)
def _load_zoning_map(name: str) -> list[dict[str, Any]]:
    return json.loads((ZONING_MAPS_DIR / name).read_text(encoding="utf-8"))["features"]


def _query_stored_map(config: dict[str, Any], lat: float, lng: float) -> dict[str, Any] | None:
    """Look the point up in a zoning map kept in the repo, for a city that publishes only a PDF.

    Germantown, TN's PDF holds its districts as georeferenced shapes (#383). A point two
    districts claim gets no district, like one that none does.
    """
    hits = [
        feature["properties"]
        for feature in _load_zoning_map(str(config["file"]))
        # Even-odd over all rings, so a hole's ring takes its area back out.
        if sum(_crossings(ring, lat, lng) for ring in feature["geometry"]["coordinates"]) % 2
    ]
    return hits[0] if len(hits) == 1 else None


def _crossings(ring: list[list[float]], lat: float, lng: float) -> int:
    """How many edges of a closed ring lie due east of the point."""
    return sum(
        (y1 > lat) != (y2 > lat) and lng < (x2 - x1) * (lat - y1) / (y2 - y1) + x1
        for (x1, y1), (x2, y2) in zip(ring, ring[1:])
    )


def use_table_marks(jurisdiction_id: str | None) -> dict[str, str]:
    """What the use table's marks mean, from its own key, where the model misreads them (#556).

    Henrico County's "R" is "by right", read as restricted; its "P" is a Provisional Use Permit.
    """
    return (load_gis_sources().get(jurisdiction_id or "") or {}).get("use_table_marks") or {}


def ordinance_code(jurisdiction_id: str, zoning_code: str | None) -> str | None:
    """The ordinance's own spelling of a map code, where the two differ.

    Danville's map says ``SR`` for the ordinance's S-R, which the model read as SR-R
    (Sandy River), and ``IM`` for M-I, which no separator folding can match (#322).
    """
    config = load_gis_sources().get(jurisdiction_id) or {}
    return (config.get("ordinance_codes") or {}).get(zoning_code, zoning_code)


def _match_category(zoning_code: str, categories: dict[str, Any]) -> str | None:
    normalized = _normalize_code(zoning_code)
    for code, district in categories.items():
        if _normalize_code(str(code)) == normalized:
            return str(district)
    return None


def _normalize_code(code: str) -> str:
    """Fold the punctuation and case differences between a GIS layer and an ordinance.

    A layer records ``R1`` where the ordinance article reads ``R-1``; both name the
    same district. Only separators are folded, so ``R1`` never collides with ``RM1``.
    """

    return "".join(ch for ch in code.upper() if ch.isalnum())


def _query_arcgis(
    config: dict[str, Any],
    lat: float,
    lng: float,
    timeout_seconds: float,
) -> dict[str, Any] | None:
    found = _query_arcgis_all(config, lat, lng, timeout_seconds, limit=1)
    return found[0] if found else None


def _query_arcgis_all(
    config: dict[str, Any],
    lat: float,
    lng: float,
    timeout_seconds: float,
    limit: int = 10,
) -> list[dict[str, Any]]:
    out_fields = [
        str(config.get(field, "")).strip()
        for field in ("zoning_field", "parcel_id_field", "jurisdiction_field")
    ]
    params = {
        "geometry": json.dumps({"x": lng, "y": lat, "spatialReference": {"wkid": 4326}}),
        "geometryType": "esriGeometryPoint",
        "inSR": "4326",
        "spatialRel": "esriSpatialRelIntersects",
        "outFields": ",".join(field for field in out_fields if field),
        "returnGeometry": "false",
        "resultRecordCount": str(limit),
        "f": "json",
    }

    url = str(config.get("url", "")).rstrip("/") + "/query"
    response = httpx.get(url, params=params, timeout=timeout_seconds, headers=HEADERS)
    response.raise_for_status()
    payload = response.json()

    if isinstance(payload, dict) and payload.get("error"):
        raise ValueError(f"ArcGIS query returned an error: {payload['error']}")

    features = (payload.get("features") if isinstance(payload, dict) else None) or []
    return [f["attributes"] for f in features[:limit] if isinstance(f.get("attributes"), dict)]
