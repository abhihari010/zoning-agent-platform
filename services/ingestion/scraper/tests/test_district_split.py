"""Per-district prose use lists keep their district and permission type (#300)."""

import pytest

from services.ingestion.scraper.district_split import split_by_district
from services.ingestion.scraper.fetchers.base import SectionRecord

TEXT = """Table 3.1 sets forth the uses for each district.
Table 3.1. District Uses and Standards
A-1 Agricultural.
The purpose of the A-1 district is farming.
(a)
Uses permitted by right:
Agriculture.
(b)
Conditional use permit:
Hotel/motel.
(c)
Requirements:
(a)
One dwelling unit per six (6) acres.
(b)
Gross density.
(Ord. No. 1)
Falmouth Redevelopment Area Overlay (FR).
(a)
Uses permitted by right. All uses permitted in the underlying district.
Table 3.1(a) Standards for Transfer of Development Rights (TDR)
B-3 Office.
(a)
Uses permitted by right:
Dwelling, multifamily."""


def _record(text: str) -> SectionRecord:
    return SectionRecord(section_ref="Sec. 28-35", heading="Sec. 28-35. - Table of uses", text=text, url="https://x/?nodeId=S35")


def test_each_list_names_its_district_and_permission_type():
    # The fetcher's text still has the blank lines the manifest builder removes.
    pieces = split_by_district(_record(TEXT.replace("\n", "\n\n")))
    assert [(p.section_ref, p.heading) for p in pieces] == [
        ("Sec. 28-35", "Sec. 28-35. - Table of uses"),
        ("Sec. 28-35, A-1(a)", "Sec. 28-35 - A-1 Agricultural - Uses permitted by right"),
        ("Sec. 28-35, A-1(b)", "Sec. 28-35 - A-1 Agricultural - Conditional use permit"),
        ("Sec. 28-35, A-1(c)", "Sec. 28-35 - A-1 Agricultural - Requirements"),
        ("Sec. 28-35, FR(a)", "Sec. 28-35 - Falmouth Redevelopment Area Overlay (FR) - Uses permitted by right"),
        # B-3 allows apartments only through a rights transfer; the heading must say so.
        ("Sec. 28-35, Table 3.1(a), B-3(a)",
         "Sec. 28-35 - Table 3.1(a) Standards for Transfer of Development Rights (TDR) - B-3 Office - Uses permitted by right"),
    ]
    assert "\n".join(p.text for p in pieces) == TEXT  # nothing lost or repeated
    assert len({p.url for p in pieces}) == len(pieces)


def test_a_section_without_the_lists_is_refused():
    with pytest.raises(ValueError):
        split_by_district(_record("Short title."))
