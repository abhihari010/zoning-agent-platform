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
