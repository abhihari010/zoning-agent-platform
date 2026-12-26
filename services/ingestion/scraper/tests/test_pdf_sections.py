"""The pdf fetcher's table-of-contents split (pure; needs no PDF or pdfplumber)."""

from services.ingestion.scraper.fetchers.pdf import effective_date, split_sections

TOC = (
    "CONTENTS\n"
    "§5.1. Residential (R) Districts Use Tables ...................... 5-1\n"
    "§5.6. R-6, One-Family Dwelling District ......................... 5-12\n"
)


def test_one_record_per_toc_entry_linked_to_its_page():
    pages = [
        TOC,
        "§5.1. Residential (R) Districts Use Tables\n| Use | R-6 |\n| One-family detached | P |",
        "§5.6. R-6, One-Family Dwelling District\nUses shall be as specified in §5.1.",
    ]

    records = split_sections(pages, url="https://example.gov/aczo.pdf")

    assert [r.section_ref for r in records] == ["§5.1", "§5.6"]
    assert records[1].heading == "§5.6. R-6, One-Family Dwelling District"
    assert records[1].url == "https://example.gov/aczo.pdf#page=3"
    assert "| One-family detached | P |" in records[0].text


def test_wrapped_cross_reference_is_not_a_heading():
    # A sentence can wrap so a line opens with "§5.6." -- only the heading carries
    # the TOC's own title after the number.
    pages = [
        TOC,
        "§5.1. Residential (R) Districts Use Tables\nas modified under\n§5.6. A sign as permitted by this section",
        "§5.6. R-6, One-Family Dwelling District\nbody",
    ]

    records = split_sections(pages, url="u")

    assert [r.section_ref for r in records] == ["§5.1", "§5.6"]
    assert "A sign as permitted" in records[0].text


def test_out_of_order_sample_heading_is_not_a_section():
    # Charlottesville numbers sections "2.1.1." with no §, and its how-to page
    # shows a sample district heading long before that district's own page.
    toc = "".join(f"{n}. {t} ........ 2-{i}\n" for i, (n, t) in enumerate([
        ("2.1.1", "How to Use this Article"), ("2.1.2", "Applicability"), ("2.2.1", "Summary"),
        ("2.2.2", "R-A Residential A"), ("2.3.2", "RX-3 Residential Mixed Use 3")]))
    pages = [
        toc,
        "2.1.1. How to Use this Article\nexample:\n2.3.2. RX-3 Residential Mixed Use 3\nend of sample",
        "2.1.2. Applicability\nbody\n2.2.1. Summary\nx\n2.2.2. R-A Residential A\ny",
        "2.3.2. RX-3 Residential Mixed Use 3\nthe real one",
    ]

    records = split_sections(pages, url="u")

    assert [r.node_id for r in records] == ["2.1.1", "2.1.2", "2.2.1", "2.2.2", "2.3.2"]
    assert "end of sample" in records[0].text
    assert records[-1].text.endswith("the real one")


def test_effective_date_from_cover():
    assert effective_date("Zoning Ordinance\n2026\nEffective June 13, 2026") == "2026-06-13"
    assert effective_date("ADOPTED | DECEMBER 18, 2023\nAMENDED | FEBRUARY 17, 2026") == "2026-02-17"
    assert effective_date("no date here") is None


def test_section_prefix_and_missing_final_dot():
    # Columbia, TN prints "SECTION 4.3 BUILDING STANDARD" and "4.3.9 USES".
    pages = [
        "SECTION 4.3 BUILDING STANDARD ........ 46\n4.3.9 USES ........ 213\n4.3.10 ENCROACHMENTS ........ 262",
        "SECTION 4.3 BUILDING STANDARD\nx\n4.3.9 USES\nsubject to\n4.3.9 and Table 4.3.9.A-1\nend",
        "4.3.10 ENCROACHMENTS\ny",
    ]

    records = split_sections(pages, url="u")

    assert [r.node_id for r in records] == ["4.3", "4.3.9", "4.3.10"]
    assert records[1].text.endswith("end")


def test_list_of_headings_opening_an_article_is_skipped():
    # Spring Hill, TN repeats each article's headings in a bare list before the article.
    listing = "ARTICLE 8. USES\n8.1 GENERAL\n8.2 USE MATRIX\n8.3 STANDARDS\n"
    pages = [
        "8.1 GENERAL ........ 8-1\n8.2 USE MATRIX ........ 8-1\n8.3 STANDARDS ........ 8-9",
        listing + "8.1 GENERAL\nrules\n8.2 USE MATRIX\n| Use | R-1 |",
        "| Bar | S |",
        "more",
        "8.3 STANDARDS\nlast",
    ]

    records = split_sections(pages, url="u")

    assert [(r.node_id, r.url) for r in records] == [("8.1", "u#page=2"), ("8.2", "u#page=2"), ("8.3", "u#page=5")]
    assert "| Bar | S |" in records[1].text


def test_code_chapter_without_page_numbers_splits_at_its_own_headings():
    # Campbell County, VA: "§ 22-12." in the contents, "Sec. 22-12." in the body.
    pages = [
        "§ 22-12. Business District (B-LC)\n§ 22-12.1. General Business District (B-GC)",
        "Sec. 22-12. Business District (B-LC).\n1. Offices.\nSec. 22-12.1. General Business District (B-GC).",
        "2. Hotels, see\n§22-13 of this Code.",
    ]

    records = split_sections(pages, url="u")

    assert [(r.section_ref, r.url) for r in records] == [("§22-12", "u#page=2"), ("§22-12.1", "u#page=2")]
    assert "2. Hotels" in records[1].text


def test_code_headings_with_a_subsection_number_or_a_dash_before_the_title():
    # Bedford County, VA prints both "Sec. 30-79. - Uses" and "Sec. 30-79-2. Use table."
    pages = ["Sec. 30-79. - Permitted uses by district.\nSec. 30-79-1. Purpose.\nShows uses.\nSec. 30-79-2. Permitted use table.\n| Use | AP |"]

    records = split_sections(pages, url="u")

    assert [r.section_ref for r in records] == ["§30-79", "§30-79-1", "§30-79-2"]
    assert records[0].heading == "§30-79. Permitted uses by district."
