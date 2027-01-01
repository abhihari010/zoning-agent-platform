"""Per-district prose use lists keep their district and permission type (#300)."""

import pytest

from services.ingestion.scraper.district_split import name_districts, split_by_district, split_sections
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


def test_a_pattern_splits_each_district_section_at_its_numbered_parts():
    text = """6.17.1
INTENT:
Highway commercial.
6.17.2
PERMITTED USES:
6.17.2.1
Hotels;
6.17.3.
USES PERMITTED BY APPROVAL AS SPECIAL EXCEPTION:
6.17.3.1
Light manufacturing."""
    b4 = SectionRecord(section_ref="6.17", heading="6.17 - B-4 BUSINESS DISTRICT", text=text, url="https://x/?nodeId=B4")
    overlay = SectionRecord(section_ref="6.28", heading="6.28 - CO OVERLAY", text="6.28.1\nINTENT:\nAesthetics.", url="https://x/?nodeId=CO")
    pieces = split_sections([b4, overlay], "6.*")
    assert [(p.section_ref, p.heading) for p in pieces] == [
        ("6.17.1", "6.17 - B-4 BUSINESS DISTRICT - INTENT"),
        ("6.17.2", "6.17 - B-4 BUSINESS DISTRICT - PERMITTED USES"),
        ("6.17.3", "6.17 - B-4 BUSINESS DISTRICT - USES PERMITTED BY APPROVAL AS SPECIAL EXCEPTION"),
        ("6.28", "6.28 - CO OVERLAY"),
    ]
    assert "\n".join(p.text for p in pieces[:3]) == text  # nothing lost or repeated
    assert len({p.url for p in pieces}) == len(pieces)
    with pytest.raises(ValueError):
        split_sections([overlay], "6.*")


def test_parts_numbered_and_titled_on_one_line_become_one_record_each():
    # Culpeper County (#371): the kennel line's chunk never said it was a conditional use.
    text = """The following regulations shall apply in all A-1 Districts:
3-2-1 Permitted principal uses and structures:
3-2-1.1a Agriculture.
3-2-2 Conditional uses: In addition to the uses permitted as of right, with a use permit:
3-2-2.11 Kennels and boarding facilities.
3-2-3. Accessory Uses and Structures:
3-2-3.2 Home occupations."""
    a1 = SectionRecord(section_ref="3-2", heading="3-2. - Uses Allowed.", text=text, url="https://x/?nodeId=A1")
    signs = SectionRecord(section_ref="11-2", heading="11-2. - Applicability.", text="11-2-1 Signs:\nAll signs.", url="https://x/?nodeId=S")
    pieces = split_sections([a1, signs], "*-2")
    assert [(p.section_ref, p.heading) for p in pieces] == [
        ("3-2", "3-2. - Uses Allowed. - Permitted principal uses and structures"),
        ("3-2-2", "3-2. - Uses Allowed. - Conditional uses"),
        ("3-2-3", "3-2. - Uses Allowed. - Accessory Uses and Structures"),
        ("11-2", "11-2. - Applicability."),
    ]
    assert "\n".join(p.text for p in pieces[:3]) == text
    assert pieces[0].url == a1.url and len({p.url for p in pieces}) == len(pieces)


def test_titles_take_the_district_from_the_division_above_them():
    def section(heading: str, *breadcrumb: str) -> SectionRecord:
        return SectionRecord(section_ref="Sec. 1", heading=heading, text="Text.", url="https://x/", breadcrumb=list(breadcrumb))

    general = section("Sec. 23-6.1.2. - Allowable uses.", "DIVISION 1. - ESTABLISHMENT OF DISTRICTS AND ALLOWABLE USES")
    c1 = section("Sec. 23-6.17.3. - Special uses.", "ARTICLE 6. - ZONING DISTRICTS", "DIVISION 17. - COMMERCIAL 1 (C-1) DISTRICT")
    named = name_districts([general, c1])
    assert [r.heading for r in named] == [
        "Sec. 23-6.1.2. - Allowable uses.",
        "Sec. 23-6.17.3. - Special uses. - COMMERCIAL 1 (C-1) DISTRICT",
    ]
    # Danville (#322) numbers its districts "ARTICLE 3.C: - ".
    sr = section("B. - Permitted Uses.", "ARTICLE 3.C: - S-R, SUBURBAN RESIDENTIAL DISTRICT")
    assert name_districts([sr])[0].heading == "B. - Permitted Uses. - S-R, SUBURBAN RESIDENTIAL DISTRICT"
    with pytest.raises(ValueError):
        name_districts([general])


def test_titles_take_the_district_from_the_sections_beside_them():
    def section(ref: str, topic: str) -> SectionRecord:
        return SectionRecord(
            section_ref=ref, heading=f"{ref}. - {topic}", text="Text.", url="https://x/",
            breadcrumb=["ARTICLE IV. - BASE ZONING DISTRICTS"],
        )

    records = [
        section("Sec. 35.2-42.1", "R-2 District purpose."),
        section("Sec. 35.2-42.2", "Authorized uses."),
        section("Sec. 35.2-59.1", "Purpose."),
        # No subsection number, so nothing ties these two together.
        section("Sec. 114-251", "M-1 District purpose."),
        section("Sec. 114-252", "Findings of fact."),
    ]
    changed = [new.heading for old, new in zip(records, name_districts(records)) if old != new]
    assert changed == ["Sec. 35.2-42.2. - Authorized uses. - R-2 District"]
