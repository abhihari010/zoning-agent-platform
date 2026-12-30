from __future__ import annotations

import importlib.util
import sys
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location(
    "derive_gis_district_categories", REPO_ROOT / "scripts" / "derive_gis_district_categories.py"
)
assert spec and spec.loader
derive = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = derive
spec.loader.exec_module(derive)


def test_heading_led_by_a_roman_looking_code_still_defines_it():
    # LEAD reads a leading "I-" as a roman numeral; Fairfax's industrial districts
    # went unmapped because "I-2 Low ..." was stripped to "2 Low ...".
    assert derive.defines("I-2 Low Intensity Industrial District", "I-2")
    assert derive.defines("I-I Industrial Institutional District", "I-I")


def test_dotted_subsection_number_is_not_a_district_code():
    # "4102.5.II" is subsection II of 4102.5; it mapped I-I to commercial.
    assert not derive.defines("4102.5.II Retail Sales, Large", "I-I")


def test_outline_table_name_stops_at_the_line_end():
    # Nashville's "A. Agricultural Districts: AG, AR2a. / B. Residential Districts:".
    text = "A.\nAgricultural Districts: AG, AR2a.\nB.\nResidential Districts:\n1.\nSingle-Family Districts:\na.\nRS80 (80,000 square foot lot)."
    sources = [{"title": "17.08.010 - Zoning districts established.", "full_text": text}]
    found = derive.established_table(sources, ["AG", "RS80"])
    assert found["AG"][0] == "agricultural"
    assert found["RS80"][0] == "residential-low-density"


def test_plain_zoning_districts_table_outranks_a_lookalike_heading():
    # Knoxville's I-H (Heavy Industrial) folded onto its "IH Infill Housing Overlay"
    # heading and came out residential; section 3.1 names it. C-G-1 is not listed
    # there, so it takes its parent C-G.
    text = "C-G General Commercial Zoning District\nI-H Heavy Industrial Zoning District\nIH Infill Housing Overlay Zoning District"
    found = derive.established_table([{"title": "3.1 - ZONING DISTRICTS", "full_text": text}], ["I-H", "C-G-1", "SW-1"])
    assert found["I-H"][0] == "industrial-zone"
    assert found["C-G-1"][0] == "commercial-employment"
    assert "SW-1" not in found
    assert not derive.ESTABLISHED.search("8.1 - AG GENERAL AGRICULTURAL ZONING DISTRICT")


def test_a_district_is_not_named_by_the_next_row_of_its_table():
    text = (
        "RU-24 Residential Urban-24 MUC-40 Mixed Use Corridor M-2 Heavy Industrial District CBD Central Business "
        "District HE-1 Higher education district I-1 Light industrial district PD-IP Planned Development-Industrial Park"
    )
    codes = ["RU-24", "MUC-40", "M-2", "CBD", "HE-1", "I-1", "Planned Unit Development"]
    found = derive.established_table([{"title": "Zoning districts established", "full_text": text}], codes)
    assert found["RU-24"][0] == "residential-low-density"
    assert found["M-2"][0] == "industrial-zone"
    assert "HE-1" not in found and "Planned Unit Development" not in found
