"""The parcel's use-table column is read in code, not counted by the model (#293)."""
from __future__ import annotations

from app.ai.use_table import resolve_use_column


def test_states_each_rows_entry_for_the_district() -> None:
    table = "| R-1 | C-N | C-R | Use Standards |\nCar Wash | | | SE | |\nRestaurant | | P | P | 38-42 |"
    assert resolve_use_column(table, "C-N").split("\n")[1:] == [
        "Car Wash | | [C-N = blank]",
        "Restaurant | 38-42 | [C-N = P]",
    ]


def test_another_districts_mark_cannot_be_miscounted_as_this_ones() -> None:
    """Fauquier County (#413): the model read the P under C-1 as MDP's."""
    table = "| Use | GA | MDP | C-1 | BP | Notes |\n| Day Care Center | SP | SP | P | A (administrative permit) | See 5-503 |"
    assert resolve_use_column(table, "MDP").split("\n")[1] == "| Day Care Center | See 5-503 | [MDP = SP]"


def test_a_parent_column_serves_its_subdistrict() -> None:
    table = "USE | U-RD | U-RA | U-CX | Standards |\nRetail | -- | -- | P | 38-738 |"
    assert resolve_use_column(table, "U-RA-3").endswith("[U-RA-3 = --]")


def test_two_label_columns() -> None:
    table = "| Use Category | Specific Use Types | CM | M-1 | Use Standards |\n| Storage | Mini-warehouse | | P | |"
    assert resolve_use_column(table, "M-1").endswith("[M-1 = P]")


def test_a_later_band_without_the_district_is_not_read_with_the_first_bands_columns() -> None:
    """Manassas: R-1 is in the residential band only."""
    table = "| A-1 | R-1 | R-2 | |\nDetached | P | P | P | |\n| B-3 | B-4 | I-1 | |\nDetached | P | | | |"
    assert resolve_use_column(table, "R1").split("\n")[1::2] == ["Detached | | [R1 = P]", "Detached | P | | | |"]


def test_leaves_what_it_cannot_read_alone() -> None:
    header = "USE | R-1 | C-1 | C-2 | Standards |"
    for row in (
        "Commercial Uses | | | | |",  # a heading, or a row whose marks were lost
        "All other warehouses | | | | 12.6 |",
        "Hotel | P | 38-42 |",  # merged cells shift the columns
    ):
        assert resolve_use_column(f"{header}\n{row}", "C-1") == f"{header}\n{row}"
    for text, code in ((f"{header}\nHotel | | P | | |", None), (f"{header}\nHotel | | P | | |", "I-1"),
                       ("USE | C | P | R |\nHotel | P | C | |", "C"), ("USE | C-1 | R-1 | C-1 |\nHotel | P | | |", "C-1")):
        assert resolve_use_column(text, code) == text


def test_repeated_columns_are_read_only_when_they_agree() -> None:
    """Chesapeake prints its codes under Rural, Suburban and Urban."""
    table = (
        "SIC | Use | Rural | Suburban | Urban | Condition* |\n"
        "| | C1 | A1 | C1 | A1 | C1 | A1 | |\n"
        "01 | Crops | P | P | | P | | P | 26 |"
    )
    assert resolve_use_column(table, "A-1").endswith("[A-1 = P]")
    assert resolve_use_column(table, "C-1") == table


def test_a_header_that_spells_out_its_codes() -> None:
    """Nashville lists ranges and families; Newport News puts the name beside the code."""
    nashville = (
        "| AG and AR2a | RS80 through RS3.75-A | RM2 through RM20-A-NS | MUL, MUL-NS, MUL-A, and MUL-A-NS | OR20 through OR40-A-NS |\n"
        "Two-family | PC | | P | SE | A |"
    )
    for code, mark in {"AR2A": "PC", "RS7.5": "blank", "RS10-A": "blank", "RM9-NS": "P", "MUL-A": "SE", "OR40": "A"}.items():
        assert resolve_use_column(nashville, code).endswith(f"[{code} = {mark}]"), code
    for code in ("RM40", "RS10-NS", "R10", "CS"):  # out of the range, a suffix it lacks, no column
        assert resolve_use_column(nashville, code) == nashville, code

    newport_news = (
        "| R1 SINGLE-FAMILY | R2 SINGLE-FAMILY | O1 OFFICE | C1 RETAIL COMMERCIAL | REFERENCES |\n"
        "2. TWO-FAMILY | | P | | C | | |"
    )
    assert resolve_use_column(newport_news, "R2").endswith("[R2 = P]")
    assert resolve_use_column(newport_news, "C1").endswith("[C1 = C]")


def test_headers_narrower_than_their_rows() -> None:
    """Loudoun's header holds only districts; Norfolk's last heading covers two cells."""
    loudoun = "TR-10 | AR-1 | AR-2 | CC -NC |\nResidential |\n5 | Dwelling, Tenant | 4.02.09 | P | | M | S |"
    assert resolve_use_column(loudoun, "AR2").endswith("[AR2 = M]")
    assert resolve_use_column(loudoun, "TR10").endswith("[TR10 = P]")
    norfolk = "USE CATEGORY | USE TYPE | SF-2 | SF-4 | R-C | PERFORMANCE STANDARDS |\n| Cemetery | | | P/C | | 4.2.3.C(2)(c) |"
    assert resolve_use_column(norfolk, "R-C").endswith("[R-C = P/C]")
    # A mark past the last district means the extra cell is not at the end.
    moved = norfolk.replace("| P/C | | 4.2.3.C(2)(c) |", "| P/C | C | 4.2.3.C(2)(c) |")
    assert resolve_use_column(moved, "R-C") == moved


def test_a_numbered_row_naming_a_district_is_not_a_header() -> None:
    table = "5 | R-1 | 20% | N/A |\n6 | TC | 10% | 5% |\n7 | CC-SC | 15% | N/A |"
    assert resolve_use_column(table, "TC") == table


def test_a_merged_header_is_read_only_when_its_columns_agree() -> None:
    """Spotsylvania (#304): "MU-4, MU-5" heads a ground-story and an upper-stories column."""
    table = (
        "| MU-1 | MU-2 | MU-3 | MU-4, MU-5 |\n"
        "| All Floors | All Floors | All Floors | Ground Story | Upper Stories |\n"
        "RESIDENTIAL |\n"
        "Dwelling, apartment | — | — | P | P | P |\n"
        "Public utility, light | S | S | S | S | — |"
    )
    assert resolve_use_column(table, "MU-5").split("\n")[2:] == [
        "RESIDENTIAL |",
        "Dwelling, apartment | — | — | P | P | P | [MU-5 = P]",
        "Public utility, light | S | S | S | S | — |",
    ]


def test_outline_numbers_and_footnotes_do_not_hide_the_column() -> None:
    """Mt. Juliet (#385): one "Uses" heading sits over an indent, a number and the name."""
    table = (
        "Principal Uses | R-10 | R-MHP(1) | RM-8 (1) |\n"
        "| | 1. | Duplex dwelling | P | | SUP(2) |\n"
        "Hotel | P | | C | 38-42 |"  # the extra cell is on the right, so the marks can't be placed
    )
    assert resolve_use_column(table, "RM-8").split("\n")[1:] == [
        "| | 1. | Duplex dwelling | [RM-8 = SUP(2)]",
        "Hotel | P | | C | 38-42 |",
    ]
    assert "[RM-8-PUD = SUP(2)]" in resolve_use_column(table, "RM-8-PUD")


def test_a_one_letter_district_is_read_only_when_no_mark_shares_its_letter():
    table = "Uses | A | RC | NB | CC |\nHotel | | | C | P |\nFarm | R | R | | |"
    assert resolve_use_column(table, "A").split("\n")[1:] == [
        "Hotel | [A = blank]", "Farm | [A = R]"]
    headless = "Hotel | | P | C | |\nFarm | P | | P | |"  # a chunk that lost its header: "C" is a mark
    assert resolve_use_column(headless, "C") == headless
    accessory = "Uses | A | RC | NB | CC |\nBarn | P | A | | |"  # here "A" is also the mark for an accessory use
    assert resolve_use_column(accessory, "A") == accessory


def test_a_use_with_one_cup_mark_and_a_footnote_is_a_row_not_a_new_header() -> None:
    """Collierville's "Auto dealership | CUP (26) | (26) ..." ended the table, hiding the rows below it (#428)."""
    table = (
        "| Use | MPO | SCC | GC | Footnotes |\n"
        "| Auto dealership |  |  | CUP (26) | (26) See Section 151.024. |\n"
        "| Auto rental |  | CUP | CUP |  |"
    )
    assert [line.rsplit(" ", 3)[-3:] for line in resolve_use_column(table, "SCC").split("\n")[1:]] == [
        ["[SCC", "=", "blank]"],
        ["[SCC", "=", "CUP]"],
    ]


def test_a_list_that_defines_districts_is_not_a_use_table() -> None:
    """Fairfax, Danville and Chesterfield name each district in a row; no row there says what another one allows."""
    lists = {
        "I-2": "R-C | Residential-Conservation | 2102.1 | I-2 | Industrial Research | 2104.2\n"
        "R-E | Residential Estate | 2102.3 | I-3 | Light Intensity Industrial | 2104.3",
        "CBC": "3.P | Central Business District | CBC |\n3.Q | Manufacturing District | M-I |",
        "RC": "Rural Community | RC | Rural Residential | 19.2-9 |\nTransition Residential | TR | Residential Neighborhood 8 | 19.2-13 |",
    }
    for code, table in lists.items():
        assert resolve_use_column(table, code) == table


def test_a_district_split_into_design_options_is_not_read() -> None:
    """Loudoun's R-1 has several side yards, and the one read was another district's (#496)."""
    table = (
        "| Standard | R-1 Requirements | R-2 Requirements | R-3 Requirements |\n"
        "6 | Side Yard (min) | 12 ft on 1 side | Suburban: 12 ft on 1 side | 9 ft | 9 ft | 9 ft | 12 ft on 1 side | 9 ft | 9 ft | 9 ft |"
    )
    assert resolve_use_column(table, "R1") == table
