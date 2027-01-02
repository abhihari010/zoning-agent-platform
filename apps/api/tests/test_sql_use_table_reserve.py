"""The SQL keyword path must reserve the permitted-use table, like Qdrant does.

``_sql_keyword_retrieve`` is not a test-only branch: it serves deployments with
no vector store and every ``_fallback_to_sql`` degradation in production. It
previously applied only ``_diversify_ranked``, so the permitted-use table --
the primary evidence for a use decision -- was dropped by the top_n cutoff
exactly when retrieval was already degraded.

Pure fixtures, no Qdrant/Groq/Postgres.
"""
from __future__ import annotations

from dataclasses import replace

import pytest

from app.ai.hybrid_local_retriever import HybridLocalRetrievalProvider
from app.ai.interfaces import RetrievalProviderRequest
from app.models import SourceChunk

_TOP_N = 8  # _diversify_ranked default


def _chunk(
    chunk_id: str,
    text: str,
    section_ref: str,
    uses: list[str],
    districts: list[str] | None = None,
) -> SourceChunk:
    return SourceChunk(
        chunk_id=chunk_id,
        source_id=f"src-{chunk_id}",
        title=section_ref,
        chunk_text=text,
        chunk_index=0,
        source_text_hash="0" * 64,
        section_ref=section_ref,
        jurisdiction_id="testville",
        districts=districts or ["commercial-employment"],
        uses=uses,
    )


def _corpus() -> list[SourceChunk]:
    """One use table that loses the cutoff to a crowd of chattier prose chunks.

    The table row carries the answer but little vocabulary (a use matrix is
    mostly repeated ``P``/``C`` symbols), so plain token-overlap scoring ranks
    it below prose that echoes more of the query.
    """
    query_words = "restaurant seating patio parking sign hours employees kitchen"
    prose = [
        _chunk(
            f"prose-{i}",
            f"Sec. 7-{i}. General standards for {query_words} in business districts.",
            f"Sec. 7-{i}",
            ["general"],
        )
        for i in range(_TOP_N + 4)
    ]
    table = _chunk(
        "use-table",
        "Restaurant | P | P | C | P",
        "Sec. 7-602",
        ["general", "principal_uses"],
    )
    return [*prose, table]


def _request() -> RetrievalProviderRequest:
    return RetrievalProviderRequest(
        district="commercial-employment",
        inferred_use="general",
        project_description=(
            "Open a restaurant with patio seating, parking, a sign, "
            "extended hours, employees, and a kitchen."
        ),
        jurisdiction_id="testville",
    )


def test_sql_path_reserves_the_permitted_use_table() -> None:
    chunks = _corpus()
    result = HybridLocalRetrievalProvider(source_store=None)._sql_keyword_retrieve(
        _request(), chunks, start=0.0
    )
    refs = [c.section_ref for c in result.citations]

    # The guard: without the reserve the table is outranked and never cited.
    assert "Sec. 7-602" in refs, f"permitted-use table dropped from SQL retrieval: {refs}"


def test_use_table_would_not_survive_ranking_alone() -> None:
    """Keep the fixture honest: the table must genuinely lose on score.

    If chattier prose ever stops outranking it, the test above would pass for
    the wrong reason and stop guarding the reserve.
    """
    from app.ai.hybrid_local_retriever import _diversify_ranked, _score_chunk, _tokens

    request = _request()
    query_tokens = _tokens(request.query)
    ranked = sorted(
        ((_score_chunk(c, request, query_tokens), c) for c in _corpus()),
        key=lambda item: item[0],
        reverse=True,
    )
    survivors = {chunk.section_ref for _, chunk in _diversify_ranked(ranked)}
    assert "Sec. 7-602" not in survivors


def test_sql_path_reserves_the_use_standards_section() -> None:
    """The section that QUALIFIES a use must survive too, not just the use table.

    Accessory / additional-standards sections apply across every district, so they
    carry ``unknown`` and score +1.2 where the base-district sections score +2.0.
    They lose the cutoff to their own district's prose, and the answer comes back
    "likely_allowed" with the section that restricts it never in the excerpts --
    measured on hampton-va (Sec. 3-3) and henrico-county-va (Sec. 24-44xx), both
    of which sat at 0.400 required-citation recall because of it.
    """
    from app.ai.hybrid_local_retriever import _diversify_ranked, _score_chunk, _tokens

    query_words = "kennel dogs boarding runs setback screening noise neighbors"
    corpus = [
        _chunk(
            f"district-{i}",
            f"Sec. 4-{i}. Residential district regulations covering {query_words}.",
            f"Sec. 4-{i}",
            ["general"],
        )
        for i in range(_TOP_N + 4)
    ]
    standards = _chunk(
        "standards",
        "A private kennel requires a special use permit.",
        "Sec. 3-3",
        ["general", "use_standards"],
        districts=["unknown"],
    )
    corpus.append(standards)

    request = RetrievalProviderRequest(
        district="commercial-employment",
        inferred_use="general",
        project_description=f"Operate a private kennel: {query_words}.",
        jurisdiction_id="testville",
    )

    # Keep the fixture honest: the standards section must genuinely lose on score,
    # or the assertion below would pass without the reserve doing anything.
    query_tokens = _tokens(request.query)
    ranked = sorted(
        ((_score_chunk(c, request, query_tokens), c) for c in corpus),
        key=lambda item: item[0],
        reverse=True,
    )
    assert "Sec. 3-3" not in {chunk.section_ref for _, chunk in _diversify_ranked(ranked)}

    result = HybridLocalRetrievalProvider(source_store=None)._sql_keyword_retrieve(
        request, corpus, start=0.0
    )
    refs = [c.section_ref for c in result.citations]
    assert "Sec. 3-3" in refs, f"use-standards section dropped from SQL retrieval: {refs}"


def test_shipped_packs_never_tag_principal_uses_without_general() -> None:
    """A ``principal_uses`` marker is inert unless the chunk also carries ``general``.

    ``list_source_chunks_filtered`` keeps a chunk only when its ``uses_csv``
    matches the inferred use *or* the ``general`` wildcard, so a marker-only tag
    drops the use table from the candidate set before ``_score_chunk`` -- and so
    before ``_ensure_use_table_rows`` can reserve a slot for it. Measured on
    chesapeake-va at 0.350, below its 0.400 untagged baseline. Same reasoning for
    ``districts``: a table tagged only with raw zone codes fails the district
    filter, which passes ``unknown``/``*`` or the requested category.

    Same for ``use_standards``: its reserve runs after the same filter, so a
    marker-only tag is equally inert.
    """
    from app.ingestion import import_source_packs

    offenders = [
        (entry.jurisdiction_id, entry.section_ref, entry.uses, entry.districts)
        for entry in import_source_packs()
        if {"principal_uses", "use_standards"}.intersection(entry.uses)
        and (
            "general" not in entry.uses
            or not {"unknown", "*"}.intersection(entry.districts)
            and not _DISTRICT_CATEGORIES.intersection(entry.districts)
            # A special district's own rules: _ensure_special_district_rules fetches them by code.
            and ("principal_uses" in entry.uses or not all(" in the " in d for d in entry.districts))
        )
    ]
    assert offenders == []


# The coarse district vocabulary a request can carry (app/district_mapping.py).
_DISTRICT_CATEGORIES = {
    "residential-low-density",
    "commercial-employment",
    "industrial-zone",
    "agricultural",
    "mixed-use-core",
}


def test_legend_prose_does_not_fill_the_use_table_reserve() -> None:
    """A use-table section's legend prose is tagged like its table, and outranks it.

    Arlington's live eval (2026-10-11): two "A 'P' indicates..." chunks of §7.1
    filled both reserve slots, so the Restaurants row never reached the model
    and it answered "unknown". The reserve must prefer the row naming the use
    under the parcel's district column, over a sibling table that lacks it.
    """
    from app.ai.hybrid_local_retriever import _ensure_use_table_rows

    tagged = ["general", "principal_uses"]
    legend = [_chunk(f"legend-{i}", f"A P indicates a use permitted by-right {i}.", "§7.1", tagged) for i in range(2)]
    other_table = _chunk("ra-table", "| Use | RA-6 | RA-8 |\n| Restaurants | U | U |", "§6.1", tagged)
    row = _chunk("c-row", "| Use | C-1 | C-2 |\n| Restaurants | P | P |", "§7.1", tagged)
    ranked = [(4.1, legend[0]), (4.0, legend[1]), (3.99, other_table), (3.9, row)]
    request = RetrievalProviderRequest(
        district="commercial-employment",
        inferred_use="general",
        project_description="Open a sit-down restaurant with 60 seats.",
        jurisdiction_id="testville",
        district_code="C1",
    )

    top = _ensure_use_table_rows(ranked[:2], ranked, request=request)

    assert [c.chunk_id for _, c in top][2:] == ["c-row", "ra-table"]


def test_reserve_prefers_the_row_naming_the_use_over_a_shared_generic_word() -> None:
    """"Garden Center" must not tie "Retail Sales, General" for a retail store in a
    shopping center: a word many rows carry ("center") counts for less."""
    from app.ai.hybrid_local_retriever import _ensure_use_table_rows

    tagged = ["general", "principal_uses"]
    header = "| Use | C-5 | C-6 |\n"
    centers = [
        _chunk(f"c{i}", f"{header}| {name} | P | P |", "Use Table", tagged)
        for i, name in enumerate(["Garden Center", "Child Care Center", "Retreat Center"])
    ]
    retail = _chunk("retail", f"{header}| Retail Sales, General | P | P |", "Use Table", tagged)
    ranked = [(4.0 - i / 10, c) for i, c in enumerate([*centers, retail])]
    request = RetrievalProviderRequest(
        district="commercial-employment",
        inferred_use="general",
        project_description="Open a general retail store in a shopping center space.",
        jurisdiction_id="testville",
        district_code="C-6",
    )

    top = _ensure_use_table_rows([], ranked, request=request)

    assert top[0][1].chunk_id == "retail"


def test_reserved_row_brings_its_table_key() -> None:
    """A row's "PC" is unreadable without its key chunk ("P = permitted ...");
    Nashville's MUN office case answered "unknown" for want of it."""
    from app.ai.hybrid_local_retriever import _ensure_use_table_rows

    tagged = ["general", "principal_uses"]
    key = _chunk("key", "Key: P—Permitted; PC—Permitted with conditions.", "17.08.030", tagged)
    row = _chunk("row", "| Use | MUN | OR20 |\n| General office | PC | P |", "17.08.030", tagged)
    request = RetrievalProviderRequest(
        district="mixed-use",
        inferred_use="general",
        project_description="Convert part of a building into a general office.",
        jurisdiction_id="testville",
        district_code="MUN",
    )

    top = _ensure_use_table_rows([], [(4.0, row), (3.0, key)], request=request)

    assert [c.chunk_id for _, c in top] == ["row", "key"]


def test_prose_use_lists_of_the_parcels_own_district_are_always_present() -> None:
    """Stafford's live eval (2026-12-15) answered a B-2 auto repair question from the
    B-1 and SC lists: they were the vector hits, and any use list filled the reserve."""
    from app.ai.hybrid_local_retriever import _ensure_use_table_rows

    tagged = ["general", "principal_uses"]

    def use_list(code: str, kind: str) -> SourceChunk:
        chunk = _chunk(f"{code}-{kind}", f"{kind}: Drug store. Florist.", f"Sec. 1, {code}", tagged)
        return chunk.model_copy(update={"districts": ["commercial-employment", code]})

    siblings = [(6.0, use_list("B-1", "by right")), (5.9, use_list("SC", "by right"))]
    own = [(3.1, use_list("B-2", "by right")), (3.2, use_list("B-2", "conditional"))]
    request = RetrievalProviderRequest(
        district="commercial-employment",
        inferred_use="general",
        project_description="Open an automobile repair shop.",
        jurisdiction_id="testville",
        district_code="B2",
    )

    top = _ensure_use_table_rows(siblings, siblings + own, request=request)

    assert [c.chunk_id for _, c in top] == ["B-1-by right", "SC-by right", "B-2-conditional", "B-2-by right"]


def test_long_prose_lists_keep_the_line_naming_the_use_and_the_incorporating_sentence() -> None:
    """Johnson City's B-5 takes in "all uses permitted in the B-4 ... District": the model
    needs both B-4's hotel line and the sentence that makes it apply."""
    from app.ai.hybrid_local_retriever import _ensure_use_table_rows

    def part(cid: str, title: str, text: str) -> SourceChunk:
        chunk = _chunk(cid, text, cid, ["general", "principal_uses"])
        return chunk.model_copy(update={"districts": ["commercial-employment", "B-4", "B-5"], "title": title})

    b4, b5 = "6.17 - B-4 ARTERIAL BUSINESS - PERMITTED USES", "6.18 - B-5 COMMUNITY BUSINESS - PERMITTED USES"
    ranked = [(9.0 - i, part(f"filler-{i}", b4, "Bakeries; pharmacies; clinics.")) for i in range(5)]
    ranked += [
        (2.0, part("unrelated", b4, "Golf driving range;")),
        (1.9, part("hotel-line", b4, "Hospitals;\nHotels, motels, and extended stay facilities;")),
        (1.8, part("other-link", b4, "All uses permitted in the B-3 District;")),
        (1.7, part("own-link", b5, "All uses permitted in the B-4, Planned Arterial Business District.")),
    ]
    request = RetrievalProviderRequest(
        district="commercial-employment",
        inferred_use="general",
        project_description="Build a new 90-room hotel; 25 employees.",
        jurisdiction_id="testville",
        district_code="B-5",
    )

    ids = [c.chunk_id for _, c in _ensure_use_table_rows([], ranked, request=request)]

    # B-5's own list comes first (#376), then the best-ranked of the lists it takes in.
    assert ids == ["own-link", *(f"filler-{i}" for i in range(4)), "hotel-line"]


def test_definition_bridges_a_business_word_to_its_category_row() -> None:
    """Charlottesville's table has no "clinic" row, only "General medical" beside
    "Medical laboratory"; its live eval answered "unknown" in both runs. The
    ordinance's own definition ("examples include medical office or clinic")
    must pick the category row."""
    from app.ai.hybrid_local_retriever import _ensure_use_table_rows

    tagged = ["general", "principal_uses"]
    header = "| Use | RX-5 | CX-3 |\n"
    lab = _chunk("lab", f"{header}| Medical laboratory (up to 4,000 SF) | - | P |", "3.2.2", tagged)
    general = _chunk("general", f"{header}| General medical (up to 4,000 SF) | P* | P |", "3.2.2", tagged)
    glossary = _chunk(
        "defs",
        "1. General Medical\nOutpatient health care. Typical examples include medical office or clinic.\n"
        "2. Medical Laboratory\nA use that conducts medical research or testing.\n",
        "3.3.4",
        ["general"],
    )
    ranked = [(5.0, glossary), (4.0, lab), (3.9, general)]
    request = RetrievalProviderRequest(
        district="mixed-use-core",
        inferred_use="general",
        project_description="Open a medical clinic of 2,500 square feet.",
        jurisdiction_id="testville",
        district_code="RX-5",
    )

    top = _ensure_use_table_rows([], ranked, request=request, reserve=1)

    assert top[0][1].chunk_id == "general"


def test_defined_use_row_reads_the_tagged_definitions() -> None:
    """Knoxville has no "restaurant" row and many definitions mention restaurants;
    the one it is central to names the row. Size and hours must not decide it."""
    from app.ai.hybrid_local_retriever import _ensure_defined_use_row

    tagged = ["general", "principal_uses"]
    header = "PRINCIPAL USE | RN-1 | C-N |\n"
    names = ["Airport", "Micro-Brewery", "Cultural Facility", "Public Park", "Eating and Drinking Establishment"]
    rows = [_chunk(f"row-{i}", f"{header}{name} | | S |", "9.2", tagged) for i, name in enumerate(names)]
    definitions = _chunk(
        "defs",
        "Airport. Land and structures used for takeoff of aircraft, including terminals, hangars, towers, fuel storage, "
        "parking areas, car rental counters, retail stores, restaurants and other passenger services.\n"
        "Micro-Brewery. A facility under 2,000 square feet, open to the public, making beer.\n"
        "Cultural Facility. A facility providing access to exhibits, including museums, galleries, libraries, "
        "historical centers, auditoriums, gift shops and restaurants for visitors.\n"
        "Public Park. Open space with playgrounds, ballfields, trails, pools, picnic shelters and restaurants.\n"
        "Eating and Drinking Establishment. An establishment serving food. Restaurants and bars are included.\n",
        "2.3",
        ["general", "use_definitions"],
    )
    request = RetrievalProviderRequest(
        district="commercial-employment",
        inferred_use="general",
        project_description="Open a restaurant of 2,000 square feet; open 11am to 10pm daily.",
        jurisdiction_id="testville",
        district_code="C-N",
    )
    ranked = [(4.0, row) for row in rows]

    top = _ensure_defined_use_row([ranked[0]], ranked, [definitions], request)

    assert top[0] == ranked[0]  # nothing already reserved is displaced
    assert top[1][1].chunk_id == "row-4"
    assert "row-1" not in {chunk.chunk_id for _, chunk in top}
    assert _ensure_defined_use_row([ranked[0]], ranked, [], request) == [ranked[0]]


def test_activity_types_name_rows_that_start_with_outline_numbers() -> None:
    """Mt. Juliet (#385): "I. | General retail trade" is what a clothing store is, and only
    the "General retail sales and services" activity, listed past its first chunk, says so."""
    from app.ai.hybrid_local_retriever import _ensure_defined_use_row, _table_row_fit

    tagged = ["general", "principal_uses"]
    header = "| CG | CNS |\n"
    names = ["Convenience retail sales and services", "General retail trade", "Animal care", "Production for retail sale"]
    rows = [_chunk(f"row-{i}", f"{header}| {'FIBQ'[i]}. | {name} | P | |", "6-102", tagged) for i, name in enumerate(names)]
    texts = [
        "6.\nActivity type—Convenience retail sales and services.\na.\nGoods needed often.\nb.\nUse listing.\nBakeries\nRetail liquor stores (3,000 square feet sales floor)",
        "9.\nActivity type—General retail sales and services.\na.\nGoods for household use, but not family clothing stores that rent.\nb.\nUse listing.\nCamera stores",
        "Family clothing stores\nShoe stores\n10.\nActivity type—Animal care.\na.\nCare of pets.",
    ]
    definitions = [
        _chunk(f"defs-{i}", text, "3-103", ["general", "use_definitions"]).model_copy(update={"source_id": "defs", "chunk_index": i})
        for i, text in enumerate(texts)
    ]
    request = RetrievalProviderRequest(
        district="commercial-employment", inferred_use="general", project_description="Open a family clothing store with a 3,000 square foot sales floor.",
        jurisdiction_id="testville", district_code="CNS",
    )
    top = _ensure_defined_use_row([], [(4.0, row) for row in rows], definitions[::-1], request)
    assert top[0][1].chunk_id == "row-1"
    # and the model is told so, since the row alone never mentions clothing
    assert (top[1][1].chunk_id, top[1][1].metadata["listed_under"]) == (
        "defs-2", [["Family clothing stores", "General retail sales and services", "General retail trade"]]
    )

    assert not any(c.chunk_id == "defs-0" for _, c in top)  # a liquor store shares only "sales floor"

    # even when another section defines the same row in a line that lists none of its uses
    short = _chunk("short", "General retail trade [means] the sale of goods to the public from a building.", "2-103", ["general", "use_definitions"])
    assert "defs-2" in {c.chunk_id for _, c in _ensure_defined_use_row([], [(4.0, row) for row in rows], [short, *definitions], request)}

    nested = _chunk("nested", f"{header}| | 2. | Animal care | P | |", "6-102", tagged)
    fit = _table_row_fit(replace(request, project_description="Open an animal clinic."), [rows[0], nested])
    assert fit(nested) > fit(rows[0])


@pytest.mark.parametrize(("project", "row"), [
    ("Open a bank branch with no drive-through.", "Financial institutions"),
    ("Open a hair salon with five chairs.", "Barber/beauty shop"),
    ("Open a dental office with four treatment rooms.", "Dentists"),
    ("Open a veterinary clinic that treats dogs and cats.", "Veterinarians - animal clinic"),
    ("Open an indoor movie theater with four screens.", "Theatre, indoor"),
    ("Open a junkyard that buys wrecked cars.", "Junkyard/automobile graveyard"),
])
def test_everyday_names_find_the_row_the_table_words_differently(project: str, row: str) -> None:
    """Fauquier County (#416): none of these rows reached the model."""
    from app.ai.hybrid_local_retriever import _table_row_fit

    names = ["Financial institutions", "Barber/beauty shop", "Theatre, indoor", "Junkyard/automobile graveyard",
             "Drive-in recreation", "Vehicle Storage, Indoor", "General Industrial Use, commercial",
             "Dentists", "Veterinarians - animal clinic"]
    rows = {n: _chunk(n, f"| Use | C-1 | I-2 |\n| {n} | P | |", "3-313", ["general", "principal_uses"]) for n in names}
    request = RetrievalProviderRequest(
        district="commercial-employment", inferred_use="general", project_description=project,
        jurisdiction_id="testville", district_code="C-1",
    )
    heading = "5. All Commercial and Industrial 1 Districts:\nStorage of wrecked vehicles shall be screened."
    assert max(rows.values(), key=_table_row_fit(request, list(rows.values()), glossary=[heading])).chunk_id == row


def test_rows_cut_off_from_their_accessory_heading_are_marked() -> None:
    """Mt. Juliet (#385): "Residential occupancy | C" is one unit for an employee."""
    from app.ai.hybrid_local_retriever import _mark_accessory_rows
    from app.models import SourceCitation
    from app.tools.compliance_tool import _excerpts_for_analysis

    header = "| CG | CI |\n"
    table = [
        replace_index(_chunk(f"t-{i}", f"{header}{rows}", "6-102", ["principal_uses"]), i)
        for i, rows in enumerate([
            "| Wholesale sales | P | |\nAccessory uses and activities |\n| Accessory storage | P | P |",
            "| Residential occupancy | C | C |",
            "| Employee cafeteria | C | C |\nTemporary uses |\n| Carnival | C | C |",
            "| Christmas tree sales | P | P |",
        ])
    ]
    marked = [c for _, c in _mark_accessory_rows([(1.0, c) for c in table], table)]
    assert [c.metadata.get("accessory_rows") for c in marked] == [None, *["Accessory uses and activities"] * 2, None]
    # a gap in the table leaves the heading unknown
    assert "accessory_rows" not in _mark_accessory_rows([(1.0, table[2])], [table[0], table[2]])[0][1].metadata

    citation = SourceCitation(source_id="s", title="t", section_ref="6-102", excerpt=marked[1].chunk_text, metadata=marked[1].metadata)
    text = _excerpts_for_analysis([citation], "CG")[0]
    assert "[CG = C, accessory use only]" in text and 'heading "Accessory uses and activities"' in text
    # rows past the next heading are not accessory
    citation = citation.model_copy(update={"excerpt": marked[2].chunk_text})
    text = _excerpts_for_analysis([citation], "CG")[0]
    assert "| Employee cafeteria | [CG = C, accessory use only]" in text and "| Carnival | [CG = C]" in text


def replace_index(chunk: SourceChunk, index: int) -> SourceChunk:
    return chunk.model_copy(update={"chunk_index": index, "source_id": "table"})


def test_a_bracketed_means_definition_names_the_row() -> None:
    """Mt. Juliet (#385): "apartment" is in no row, and without the blank "Multifamily dwelling"
    row the model took an accessory row, "Residential occupancy", for apartments."""
    from app.ai.hybrid_local_retriever import _ensure_defined_use_row

    header = "| CG | CI |\n"
    rows = [_chunk(f"row-{i}", f"{header}{row}", "6-102", ["general", "principal_uses"])
            for i, row in enumerate(["| Residential occupancy | C | C |", "| | 3. | Multifamily dwelling | | |"])]
    definitions = _chunk(
        "defs", "Dwelling, multifamily [means] a building containing three or more dwelling units, including apartments.\n"
        "Residential occupancy [means] living quarters for a watchman employed on the site.",
        "2-103", ["general", "use_definitions"],
    )
    request = RetrievalProviderRequest(
        district="commercial-employment", inferred_use="general", project_description="Build an apartment building.",
        jurisdiction_id="testville", district_code="CG",
    )
    top = _ensure_defined_use_row([], [(4.0, row) for row in rows], [definitions], request)
    assert [chunk.chunk_id for _, chunk in top] == ["row-1"]


def test_a_key_line_reading_use_permitted_is_a_table_key() -> None:
    from app.ai.hybrid_local_retriever import _TABLE_KEY_PATTERN

    assert _TABLE_KEY_PATTERN.search("[Sec. 5-102. - Uses and structures.] P = Use permitted by right within the district.")
    assert _TABLE_KEY_PATTERN.search("Note\nP = Use permitted by right within the district.\nSUP = Principal use")
    assert not _TABLE_KEY_PATTERN.search("| P* | 3.6.2 |\n| KEY: P = Use permitted by right S = Special Use Permit |")


def test_column_fit_accepts_the_parent_district() -> None:
    """Chattanooga maps U-IX-3 (three stories); its table's column is U-IX."""
    from app.ai.hybrid_local_retriever import _column_fit

    table = _chunk("table", "USE | U-IX | R-1 | SC-2 |\nRestaurant | P | SC | -- |", "38-725", ["principal_uses"])

    assert _column_fit(table, "U-IX-3") == 1
    assert _column_fit(table, "R-1") == 2
    assert _column_fit(table, "R-10") == 0  # not a child of R-1
    assert _column_fit(table, "SC-1") == 0  # "SC" is a mark here, not a column
    assert _column_fit(table, "D-CX-6") == 0
    assert _column_fit(table, None) == 0


def test_reserve_ignores_how_the_project_runs_and_prefers_the_whole_label() -> None:
    """Fairfax's live eval (#295): "10 employees" picked "Residence for Manager or
    Employee", "new building" picked "New Vehicle Storage", and "general" picked
    "Retail Sales, General" for an office, so the right row never reached the model."""
    from app.ai.hybrid_local_retriever import _ensure_use_table_rows

    tagged = ["general", "principal_uses"]
    labels = [
        "Residence for Manager or Employee", "New Vehicle Storage", "Retail Sales, General", "Dwelling, Two-Family",
        "Restaurant", "Restaurant, Carryout", "Restaurant with Drive-Through",
        "Office", "Office in a Residential District", "Contractor's Office and Shop",
    ]  # fmt: skip
    ranked = [(4.0, _chunk(label, f"| Use | C-3 | C-8 |\n| {label} | P | P |", "Use Table", tagged)) for label in labels]

    def first(description: str) -> str:
        request = RetrievalProviderRequest(
            district="commercial-employment",
            inferred_use="general",
            project_description=description,
            jurisdiction_id="testville",
            district_code="C-3",
        )
        return _ensure_use_table_rows([], ranked, request=request)[0][1].chunk_id

    assert first("Open a sit-down restaurant in a new building on the lot; 10 employees.") == "Restaurant"
    assert first("Use an existing building as a general professional office; 30 employees.") == "Office"
    assert first("Build a new two-family home; no employees.") == "Dwelling, Two-Family"


def test_stem_folds_es_plurals() -> None:
    """Chesapeake's "Churches" row never matched a project for a "church"."""
    from app.ai.hybrid_local_retriever import _stem

    assert [_stem(w) for w in ("churches", "businesses", "boxes", "washes")] == ["church", "business", "box", "wash"]
    assert [_stem(w) for w in ("stores", "uses", "business", "houses")] == ["store", "use", "business", "house"]


def test_a_warehouse_finds_the_list_that_says_warehousing() -> None:
    """Kingsport M-1R (#336): "wholesaling, warehousing" sat past the best-ranked five, so
    the line allowing a warehouse was cut and the answer was 'restricted'."""
    from app.ai.hybrid_local_retriever import _ensure_use_table_rows, _stem

    tagged = ["general", "principal_uses"]
    lists = [_chunk(f"list-{i}", f"({i}) Machine shops;", f"114-19{i}", tagged) for i in range(6)]
    lists.append(_chunk("allows", "(3) Wholesaling, warehousing;", "114-197", tagged))
    ranked = [(9.0 - i, c.model_copy(update={"districts": ["M-1R"]})) for i, c in enumerate(lists)]
    request = RetrievalProviderRequest(
        district="industrial-zone", inferred_use="general", project_description="Build a new warehouse.",
        jurisdiction_id="testville", district_code="M-1R",
    )  # fmt: skip

    assert "allows" in {c.chunk_id for _, c in _ensure_use_table_rows([], ranked, request=request)}
    # Not every -ing word: a parking lot is not a park, nor housing a house.
    assert [_stem(w) for w in ("parking", "housing", "building")] == ["parking", "housing", "building"]


def test_a_district_with_the_same_uses_as_another_brings_the_sentence_saying_so() -> None:
    """Kingsport M-1R (#336): shown M-1's list but not "the same as for the M-1 district",
    the model answered that nothing permits a warehouse in M-1R."""
    from app.ai.hybrid_local_retriever import _ensure_use_table_rows

    tagged = ["general", "principal_uses"]
    lists = [_chunk(f"m1-{i}", f"({i}) Machine shops;", "114-197", tagged) for i in range(6)]
    same = _chunk("m1r", "Principal uses permitted in the M-1R district are the same as for the M-1 district.", "114-198", tagged)
    lists.append(same.model_copy(update={"title": "Sec. 114-198. - M-1R, Light Manufacturing Restricted District."}))
    ranked = [(9.0 - i, c.model_copy(update={"districts": ["M-1R"]})) for i, c in enumerate(lists)]
    request = RetrievalProviderRequest(
        district="industrial-zone", inferred_use="general", project_description="Build a new warehouse.",
        jurisdiction_id="testville", district_code="M-1R",
    )  # fmt: skip

    assert "m1r" in {c.chunk_id for _, c in _ensure_use_table_rows([], ranked, request=request)}


def test_a_districts_own_list_is_found_when_only_its_text_names_the_district() -> None:
    """Falls Church R-1B (#348): R-1A's lists filled the slots and R-1B's own was cut."""
    from app.ai.hybrid_local_retriever import _ensure_use_table_rows

    tagged = ["general", "principal_uses"]
    lists = [_chunk(f"r1a-{i}", f"({i}) Any conditional use permitted in the R-1A district;", "48-236", tagged) for i in range(7)]
    text = "Principal uses permitted by right in the R-1B, medium density district:\n(1)\nAny principal use permitted in the R-1A district."
    lists.append(_chunk("r1b", text, "48-260", tagged))
    ranked = [(9.0 - i, c.model_copy(update={"districts": ["R-1A", "R-1B"]})) for i, c in enumerate(lists)]
    request = RetrievalProviderRequest(
        district="residential-low-density", inferred_use="general", project_description="Open a restaurant.",
        jurisdiction_id="testville", district_code="R-1B",
    )  # fmt: skip

    found = {c.chunk_id for _, c in _ensure_use_table_rows([], ranked, request=request)}
    assert "r1b" in found and "r1a-6" not in found


def _prose_lists() -> list[SourceChunk]:
    def use_list(cid: str, code: str, text: str) -> SourceChunk:
        chunk = _chunk(cid, f"[Sec. 1 - Permitted uses. - {code} DISTRICT] {text}", cid, ["general", "principal_uses"])
        return chunk.model_copy(update={"districts": [code], "title": f"Permitted uses. - ({code}) DISTRICT"})

    return [
        use_list("c3-list", "C-3", "Retail sales establishment;\nOffices;\nHotel;"),
        use_list("r8-list", "R-8", "Dwelling, two-family;\nManagement office;"),
        use_list("mu-list", "MU", "Dwelling, apartment;\nHotel;"),
    ]


def _named_elsewhere(description: str, code: str | None) -> list[str]:
    from app.ai.hybrid_local_retriever import _ensure_use_named_elsewhere

    request = RetrievalProviderRequest(
        district="commercial-employment",
        inferred_use="general",
        project_description=description,
        jurisdiction_id="testville",
        district_code=code,
    )
    return [c.chunk_id for _, c in _ensure_use_named_elsewhere([], _prose_lists(), request)]


def test_a_use_the_parcels_lists_leave_out_brings_the_list_that_names_it() -> None:
    """#315: a C-3 parcel saw only commercial lists, so apartments looked unlisted."""
    assert _named_elsewhere("Build a 40-unit apartment building.", "C-3")[0] == "mu-list"
    assert _named_elsewhere("Build a duplex.", "C-3")[0] == "r8-list"  # "two-family"


def test_nothing_is_added_when_it_would_not_help() -> None:
    assert _named_elsewhere("Build a 90-room hotel.", "C-3") == []  # its own list names it
    assert _named_elsewhere("Run a falconry school.", "C-3") == []  # no district names it: stays unknown
    assert _named_elsewhere("Build a 40-unit apartment building.", "PRR") == []  # no list of its own to compare


def test_a_list_whose_title_hides_its_district_is_not_added() -> None:
    """Danville titles every list "B. - Permitted Uses.": it could pass for the parcel's own."""
    from app.ai.hybrid_local_retriever import _title_names_district

    chunk = _prose_lists()[2]
    assert _title_names_district(chunk)
    assert not _title_names_district(chunk.model_copy(update={"title": "B. - Permitted Uses."}))


def test_a_district_the_table_leaves_out_gets_its_own_prose_list() -> None:
    """York's table has no YVA column, and its "Restaurant" row for other districts kept
    YVA's own list out (#327)."""
    from app.ai.hybrid_local_retriever import _ensure_use_table_rows

    tagged = ["general", "principal_uses"]
    table = _chunk("table", "| Use | GB | LB |\n| Restaurant | P | S |", "Use Table", tagged)
    prose = _chunk("yva", "Permitted uses: gift shops;\nsit-down restaurants;", "YVA", tagged)
    prose = prose.model_copy(update={"districts": ["mixed-use-core", "YVA"]})

    def picked(code: str) -> list[str]:
        request = RetrievalProviderRequest(
            district="mixed-use-core", inferred_use="general", project_description="Open a restaurant.",
            jurisdiction_id="testville", district_code=code,
        )  # fmt: skip
        return [c.chunk_id for _, c in _ensure_use_table_rows([], [(2.0, table), (1.0, prose)], request=request)]

    assert picked("YVA")[0] == "yva"
    assert picked("GB") == ["table"]
    assert picked("PD") == ["table"]  # no list of its own: the table is still the best there is


def test_the_districts_own_list_is_not_crowded_out_by_the_lists_it_takes_in() -> None:
    """Hanover's M-1 takes in every B-1 and A-1 list, all tagged M-1: they filled the reserve,
    and a landscaping buffer table inside one passed for M-1's use table (#376)."""
    from app.ai.hybrid_local_retriever import _ensure_use_table_rows

    tagged = ["general", "principal_uses"]

    def listed(name: str, text: str, title: str) -> SourceChunk:
        return _chunk(name, text, title, tagged).model_copy(update={"districts": ["industrial-zone", "M-1", "B-1"]})

    own = listed("m1", "Dwellings for resident watchmen.", "Permitted uses. - M-1, Limited Industrial District.")
    taken_in = [listed(f"b1-{i}", "Bakery, retail.", "Permitted uses. - B-1 Neighborhood Business District.") for i in range(6)]
    buffer = listed("buffer", "| Apartment building buffer | 40 feet |", "Permitted uses. - B-1 Neighborhood Business District.")
    request = RetrievalProviderRequest(
        district="industrial-zone", inferred_use="general", project_description="Build an apartment building.",
        jurisdiction_id="testville", district_code="M-1",
    )  # fmt: skip
    for lists in (taken_in, [buffer, *taken_in]):
        ranked = [*((2.0, chunk) for chunk in lists), (1.0, own)]
        assert "m1" in [c.chunk_id for _, c in _ensure_use_table_rows([], ranked, request=request)]


def test_another_districts_list_is_labelled_for_the_model() -> None:
    """Danville S-R auto repair (#324): the model saw TW-C's line naming the use and still
    answered 'unknown' (unlisted) or 'conditional' (from S-R's site plan rule)."""
    from app.ai.hybrid_local_retriever import _ensure_use_named_elsewhere
    from app.models import SourceCitation
    from app.tools.compliance_tool import _excerpts_for_analysis

    request = RetrievalProviderRequest(
        district="commercial-employment", inferred_use="general", project_description="Build a 40-unit apartment building.",
        jurisdiction_id="testville", district_code="C-3",
    )  # fmt: skip
    own, _, other = _prose_lists()
    # Ranked already: still labelled, and not added twice.
    top = [chunk for _, chunk in _ensure_use_named_elsewhere([(1.0, own), (0.5, other)], _prose_lists(), request)]
    assert [c.chunk_id for c in top][:2] == ["c3-list", "mu-list"] and len({c.chunk_id for c in top}) == len(top)

    citations = [
        SourceCitation(source_id=c.source_id, title=c.title, excerpt=c.chunk_text, section_ref="1", metadata=c.metadata)
        for c in top[:2]
    ]
    plain = [own.chunk_text, other.chunk_text]
    sent = _excerpts_for_analysis(citations, "C-3")
    assert sent[0] == own.chunk_text
    assert sent[1].endswith("[Another district's list, not C-3's.]")
    assert sent[2].startswith("[Note on the use lists above: read C-3's own lists first.") and len(sent) == 3
    assert _excerpts_for_analysis(citations, None) == plain
    assert _excerpts_for_analysis(citations[:1], "C-3") == plain[:1]  # no other district's list: no note
    assert not other.metadata.get("other_district_list")  # the stored chunk is untouched


def _closing_note(description: str, lists: list[SourceChunk], code: str = "C-3") -> str | None:
    """The word-match note the model gets when every list is retrieved."""
    from app.ai.hybrid_local_retriever import _ensure_use_named_elsewhere, _note_lines_naming_the_use
    from app.models import SourceCitation
    from app.tools.compliance_tool import _excerpts_for_analysis

    request = RetrievalProviderRequest(
        district="commercial-employment", inferred_use="general", project_description=description,
        jurisdiction_id="testville", district_code=code,
    )  # fmt: skip
    top = _ensure_use_named_elsewhere([(1.0, c) for c in lists if code in c.districts], lists, request)
    top = _note_lines_naming_the_use(top, lists, request)
    citations = [
        SourceCitation(source_id=c.source_id, title=c.title, excerpt=c.chunk_text, section_ref="1", metadata=c.metadata)
        for _, c in top
    ]
    last = _excerpts_for_analysis(citations, code)[-1]
    return last if last.startswith("[Found by word match") else None


def test_a_closing_note_says_which_list_names_the_use() -> None:
    """#457: the model overlooked "Restaurant, general" in the parcel's own long list, and read
    another district's hotel line as the parcel's."""
    own, r8, other = _prose_lists()
    lists = [own, r8, other]
    assert _closing_note("Build an 80-room hotel for overnight guests.", lists) == (
        '[Found by word match in C-3\'s own lists: "Permitted uses. - (C-3) DISTRICT" contains "Hotel".]'
    )
    no_hotel = own.model_copy(update={"chunk_text": own.chunk_text.replace("\nHotel;", "")})
    assert _closing_note("Build an 80-room hotel for overnight guests.", [no_hotel, r8, other]) == (
        '[Found by word match: no line of C-3\'s own lists contains "hotel". '
        'Another district\'s list does: "Hotel" in "Permitted uses. - (MU) DISTRICT".]'
    )


def test_apartments_are_found_as_multiple_dwelling_units() -> None:
    """San Diego (#463): without this note the model called apartments allowed in CC-2-3, where they're prohibited."""
    own, r8, other = _prose_lists()
    banned = own.model_copy(update={"title": "Uses not permitted. - (C-3) DISTRICT", "chunk_text": "Multiple Dwelling Units"})
    assert _closing_note("Build an apartment building with 24 multifamily dwelling units.", [banned, r8, other]) == (
        '[Found by word match in C-3\'s own lists: "Uses not permitted. - (C-3) DISTRICT" contains "Multiple Dwelling Units".]'
    )


def test_a_use_with_a_long_description_and_a_single_dwelling_are_found() -> None:
    """San Diego (#463): both answers flipped between runs without the note."""
    own, r8, other = _prose_lists()
    described = "Distribution Facilities - Uses engaged in the commercial storage and distribution of goods."
    lists = [own.model_copy(update={"title": "Uses permitted. - (C-3) DISTRICT", "chunk_text": f"{described}\nSingle Dwelling Units - Dwelling units where no more than one unit is located on a lot"}),
             own.model_copy(update={"title": "Uses not permitted. - (C-3) DISTRICT", "chunk_id": "c3-no",
                                    "chunk_text": "Multiple Dwelling Units\nEnergy Generation and Distribution Facilities"}), r8, other]
    assert 'Uses permitted. - (C-3) DISTRICT" contains "Distribution Facilities' in _closing_note(
        "Build a warehouse for a distribution facility that stores and ships goods.", lists)
    assert 'Uses permitted. - (C-3) DISTRICT" contains "Single Dwelling Units"' in _closing_note(
        "Build a new single-family detached house.", lists)


def test_a_bare_multi_family_line_names_apartments() -> None:
    """San Diego's Marina district (#471): the note said no line of its lists named apartments."""
    own, r8, other = _prose_lists()
    marina = own.model_copy(update={"title": "Uses permitted. - (C-3) DISTRICT", "chunk_text": "Multi-family"})
    assert _closing_note("Build an apartment building with 24 multifamily dwelling units.", [marina, r8, other]) == (
        '[Found by word match in C-3\'s own lists: "Uses permitted. - (C-3) DISTRICT" contains "Multi-family".]'
    )


def test_no_closing_note_when_word_match_cannot_tell() -> None:
    own, r8, other = _prose_lists()
    bare = own.chunk_text.replace("\nHotel;", "")
    # Prince George's M-1 allows "All B-1 general business district uses" by special exception.
    takes_in = own.model_copy(update={"chunk_text": f"{bare}\nAll MU mixed use district uses;"})
    assert _closing_note("Build an 80-room hotel.", [takes_in, r8, other]) is None
    # A second list of the parcel's own uses the word too: which one decides needs reading.
    permit = own.model_copy(update={"chunk_id": "c3-permit", "title": "Special uses. - (C-3) DISTRICT", "chunk_text": "Hotel over 60 rooms;"})
    assert _closing_note("Build an 80-room hotel.", [own, permit, r8, other]) is None
    # "Business/trade schools" and "Vehicle sales (new)" don't name a home business with new sales.
    vague = other.model_copy(update={"chunk_text": "Business/trade schools;\nVehicle sales (new);\nServices, general;"})
    no_hotel = own.model_copy(update={"chunk_text": bare})
    assert _closing_note("Run a new home business with services and sales.", [no_hotel, r8, vague]) is None


def test_apartments_find_the_list_that_runs_its_uses_into_one_sentence() -> None:
    """Germantown (#383): "30 rental units" brought SC-1's "rental and leasing services", and
    R-T's "multifamily dwellings" was lost in one long sentence."""
    from app.ai.hybrid_local_retriever import _TABLE_KEY_PATTERN, _ensure_use_named_elsewhere

    def listed(code: str, family: str, text: str) -> SourceChunk:
        return _chunk(code, text, f"Use regulations. - DISTRICT ({code})", ["general", "principal_uses"], [family, code])

    lead, tail = "Within these districts, the following are permitted: ", "; accessory uses customarily incidental to such use."
    lists = [
        listed("OG", "mixed-use-core", "Single-family detached dwellings; two-family dwellings;\nGeneral offices;"),
        listed("SC-1", "commercial-employment", "Business services such as advertising firms, rental and leasing services;"),
        listed("R-T", "residential-low-density", f"{lead}Single-family detached dwellings; two-family dwellings; multifamily dwellings; townhouses{tail}"),
    ]
    request = RetrievalProviderRequest(
        district="mixed-use-core", inferred_use="general", project_description="Build an apartment building with 30 rental units.",
        jurisdiction_id="testville", district_code="OG",
    )  # fmt: skip
    assert [c.chunk_id for _, c in _ensure_use_named_elsewhere([], lists, request)] == ["R-T"]
    # Its SmartCode table marks uses with squares, and the key is the table's last row.
    assert _TABLE_KEY_PATTERN.search("| ■ Permitted by right □ Permitted by Justifiable Design Alternative —Prohibited |")


def test_squares_are_spelled_out_and_an_other_than_section_says_what_it_leaves_out() -> None:
    """Germantown (#383): a T5 theater's "■" was read as "□", and apartments were held to the
    one-building limit in "Uses other than townhouses, multifamily structures ..."."""
    from app.models import SourceCitation
    from app.tools.compliance_tool import _excerpts_for_analysis

    def sent(*pairs: tuple[str, str]) -> list[str]:
        return _excerpts_for_analysis(
            [SourceCitation(source_id=str(i), title=title, excerpt=text, section_ref="1") for i, (title, text) in enumerate(pairs)], "T5"
        )

    rows = ("Permitted uses.", "USE TYPE | T3 | T4 | T5 |\nMovie Theater | — | — | ■ |\nMuseum | — | — | □ |\nCottage | ■ | ■ | — |")
    key = ("Permitted uses.", "| ■ Permitted by right □ Permitted by Justifiable Design Alternative —Prohibited |")
    marks = [line.rpartition("[")[2] for line in sent(rows, key)[0].splitlines()[1:]]
    assert marks == ["T5 = ■, permitted by right]", "T5 = □, permitted by justifiable design alternative]", "T5 = —, prohibited]"]
    assert sent(rows)[0].splitlines()[1].endswith("[T5 = ■]")  # no key, no meaning

    other = ("Sec. 23-333. - Uses other than townhouses, multifamily structures. - R-T", "a.\nOne principal building per lot.")
    assert sent(other) == ["a.\nOne principal building per lot. [does not apply to townhouses, multifamily structures]"]


def test_a_list_the_parcels_own_list_takes_in_is_labelled_as_applying() -> None:
    """Culpeper County CS restaurant (#374): CS takes in VC's uses, and the model saw both
    lists but answered 'restricted' because only VC's names restaurants."""
    from app.ai.hybrid_local_retriever import _mark_lists_taken_in
    from app.models import SourceCitation
    from app.tools.compliance_tool import _excerpts_for_analysis

    def listed(cid: str, title: str, text: str, *codes: str):  # noqa: ANN202
        chunk = _chunk(cid, text, title, ["general", "principal_uses"])
        return chunk.model_copy(update={"title": title, "districts": ["commercial-employment", *codes]})

    vc = listed("vc", "Principal uses - VILLAGE DISTRICT VC", "Restaurant.\nBakery.", "VC", "CS", "LI")
    vc_permit = listed("vc2", "Conditional uses - VILLAGE DISTRICT VC", "Theater or cinema.", "VC", "CS", "LI")
    cs = listed("cs", "Principal uses - SERVICES DISTRICT CS", "Principal uses in the VC District.\nHotel.", "CS", "LI")
    li = listed("li", "Permitted uses - LIGHT INDUSTRY DISTRICT LI", "All principal uses permitted in the CS District, except homes.", "LI")
    hi = listed("hi", "Permitted uses - INDUSTRIAL DISTRICT HI",
                "Accessory uses are the same as for the LI district.\nAny conditional use permitted in the LI district.", "HI")  # fmt: skip
    lists = [vc, vc_permit, cs, li, hi, li.model_copy(update={"chunk_id": "li-hi", "districts": ["LI", "HI"]})]

    def marks(code: str) -> dict[str, str]:
        request = RetrievalProviderRequest(
            district="commercial-employment", inferred_use="general", project_description="Open a restaurant.",
            jurisdiction_id="testville", district_code=code,
        )  # fmt: skip
        out = _mark_lists_taken_in([(1.0, c) for c in lists], lists, request)
        return {c.chunk_id: c.metadata["taken_in_by"] for _, c in out if c.metadata.get("taken_in_by")}

    assert marks("CS") == dict.fromkeys(["vc", "vc2"], "Principal uses in the VC District.")
    # Through CS, with every sentence on the way, so an exception is not lost.
    assert marks("LI")["vc"] == "All principal uses permitted in the CS District, except homes. / Principal uses in the VC District."
    assert marks("VC") == {}  # nothing taken in: its own list needs no label
    assert marks("HI") == {}  # accessory and conditional sentences don't bring in a by-right list

    # Hanover County: OS allows B-2's by-right uses as conditional uses, so say so.
    b2 = listed("b2", "Permitted uses - B-2 Community Business District", "Hotels or motels.", "B-2", "OS")
    os_own = listed("os", "Permitted uses - OS, Office/Service District", "Drafting services.", "OS")
    os_permit = listed("os2", "Conditional uses - OS, Office/Service District",
                       "Any B-2 or B-3 use not already specifically allowed in this district.", "OS")  # fmt: skip
    lists = [b2, os_own, os_permit]
    assert marks("OS")["b2"].startswith("As conditional uses only: Any B-2 or B-3 use")

    # Campbell County: I-G names the group, not the codes. A-1 is not a business district.
    sentence = "Any principal use permitted by right in any Business (B) district."
    b_gc = listed("bgc", "By-right uses - General Commercial District B-GC", "Restaurants.", "B-GC", "I-G")
    a_1 = listed("a1", "By-right uses - Agricultural District A-1", "Horse stables.", "A-1", "I-G")
    lists = [b_gc, a_1, listed("ig", "By-right uses - Industrial District I-G", sentence, "I-G")]
    assert marks("I-G") == {"bgc": sentence}

    cited = SourceCitation(source_id="vc", title=vc.title, excerpt=vc.chunk_text, section_ref="1",
                           metadata={"taken_in_by": "Principal uses in the VC District."})  # fmt: skip
    assert _excerpts_for_analysis([cited], "CS")[0].startswith(f"{vc.chunk_text}\n[This list applies to CS too:")
    assert _excerpts_for_analysis([cited], None) == [vc.chunk_text]


def test_unknown_with_another_districts_list_is_restricted() -> None:
    """Danville S-R auto repair (#324): about 1 live run in 4 the model still answered
    'unknown' though TW-C's list named the use. Retrieval adds such a list only when the
    parcel's own lists leave the use out, so that answer is 'restricted'."""
    from app.ai.interfaces import AnalysisProviderResult
    from app.models import SourceCitation
    from app.orchestrator.pipeline_context import PipelineContext
    from app.tools.compliance_tool import ComplianceTool

    class Model:
        name = "groq"

        def __init__(self, decision: str) -> None:
            self.decision = decision

        def generate_analysis(self, request):  # noqa: ANN001
            return AnalysisProviderResult(decision=self.decision, summary="No excerpt names the use.", confidence=0.1)

    own = SourceCitation(chunk_id="sr", jurisdiction_id="danville-va", url="https://x.test", source_id="danville", title="S-R uses", excerpt="B. - Permitted Uses. Dwellings.", section_ref="3.C.B")
    other = SourceCitation(
        chunk_id="twc", jurisdiction_id="danville-va", url="https://x.test", source_id="danville", title="TW-C uses", excerpt="Automobile and light vehicle repair establishments.",
        section_ref="3.L.B", metadata={"other_district_list": True},
    )  # fmt: skip
    context = PipelineContext(
        project_description="Auto repair shop", combined_description="Auto repair shop", district="residential",
        zoning_code="S-R",
    )  # fmt: skip

    result = ComplianceTool().analyze(context, Model("unknown"), [own, other])
    assert result.decision == "restricted" and result.compliance.feasibility != "unknown"
    assert "3.L.B" in result.summary
    assert result.confidence == 0.6  # the model's 0.1 was for "unknown"; no reader confirmed this one
    # A stray shared word is not enough (#548).
    weak = other.model_copy(update={"metadata": {"other_district_list": True, "names_use": False}})
    assert ComplianceTool().analyze(context, Model("unknown"), [own, weak]).decision == "unknown"
    # Left alone: an answer that isn't unknown, no other district's list, or no trusted district code.
    assert ComplianceTool().analyze(context, Model("conditional"), [own, other]).decision == "conditional"
    assert ComplianceTool().analyze(context, Model("unknown"), [own]).decision == "unknown"
    context.district = "unknown"
    assert ComplianceTool().analyze(context, Model("unknown"), [own, other]).decision == "unknown"


def test_a_bare_use_name_is_not_lost_to_long_lines_of_conditions():
    """New York's C1 lists: two theater and parking lines shared more words than "Warehouses" (#466)."""
    from app.ai.hybrid_local_retriever import _lines_naming_the_use

    wordy = "(no facility may ship goods nearer to a side yard than the district requires, unless a high wall screens the residences)"
    own = [
        (1.0, _chunk("theater", f"Theaters {wordy}", "Sec. 1", ["principal_uses"])),
        (1.0, _chunk("parking", f"Public parking lots {wordy}", "Sec. 1", ["principal_uses"])),
        (1.0, _chunk("bare", "Trucking terminals\nWarehouses\nLumber yard", "Sec. 2", ["principal_uses"])),
    ]
    request = replace(_request(), project_description="Build a warehouse for a distribution facility that stores and ships goods")

    picked = [chunk.chunk_id for _, chunk in _lines_naming_the_use(request, own)]
    assert picked[:2] == ["theater", "parking"]
    assert "bare" in picked


def test_other_districts_lists_are_dropped_once_the_parcels_own_names_the_use():
    """New York's C3A bans clothing stores, but seven other lists allowing them outweighed it (#466)."""
    from app.ai.hybrid_local_retriever import _note_lines_naming_the_use

    own, r8, other = _prose_lists()
    lists = [own, r8, other]
    taken_in = other.model_copy(update={"districts": [*other.districts, "C-3"]})

    def kept(description: str, lists: list[SourceChunk]) -> list[str]:
        request = replace(_request(), project_description=description, district_code="C-3")
        return [c.chunk_id for _, c in _note_lines_naming_the_use([(1.0, c) for c in lists], lists, request)]

    hotel = "Build an 80-room hotel for overnight guests."
    assert kept(hotel, lists) == [own.chunk_id]
    assert kept(hotel, [own, taken_in]) == [own.chunk_id, taken_in.chunk_id]
    assert kept("Open a falconry school.", lists) == [c.chunk_id for c in lists]  # not named: keep them all


def test_special_district_parcel_reads_base_lists_and_its_own_rules() -> None:
    inside = "C-1 in the Special Midtown District"
    corpus = [
        _chunk("list", "Automotive service stations", "Sec. 32. Uses allowed - C-1", ["general", "principal_uses"], ["commercial-employment", "C-1"]),
        _chunk("rule", "No special permits for automotive service stations.", "Sec. 81-13", ["general", "use_standards"], [inside]),
        _chunk("other", "Community facility uses need an authorization.", "Sec. 81-14", ["general", "use_standards"], [inside]),
    ]

    class Store:
        def list_source_chunks_filtered(self, *, jurisdiction_id, district=None, use=None, use_tag=None):
            return [c for c in corpus if (not district or district in c.districts) and (not use_tag or use_tag in c.uses)]

    def refs(code: str) -> list[str]:
        request = RetrievalProviderRequest(
            jurisdiction_id="testville", district="commercial-employment", district_code=code,
            inferred_use="general", project_description="Build an automotive service station",
        )
        chunks = Store().list_source_chunks_filtered(jurisdiction_id="testville", district=request.district)
        result = HybridLocalRetrievalProvider(source_store=Store())._sql_keyword_retrieve(request, chunks, start=0.0)
        return [c.section_ref for c in result.citations]

    assert refs(inside) == ["Sec. 32. Uses allowed - C-1", "Sec. 81-13", "Sec. 81-14"]
    assert refs("C-1") == ["Sec. 32. Uses allowed - C-1"]


def test_manufacturing_listed_by_product_reaches_the_model_whole() -> None:
    """#539: Lynchburg's I-2 allows ten kinds of manufacturing but has no row called that, and the
    model, shown one or two of them, called a factory an unlisted use."""
    from app.ai.hybrid_local_retriever import _ensure_use_table_rows
    from app.models import SourceCitation
    from app.tools.compliance_tool import _excerpts_for_analysis

    def part(number: int, rows: str) -> SourceChunk:
        text = f"Land Use | Description | Approval Type |\n{rows}"
        return _chunk(f"i2-{number}", text, "Authorized uses. - I-2 District", ["general", "principal_uses"], ["industrial-zone", "I-2"])

    table = [
        part(1, "Food and beverages | Ice manufacturing; dairies | P |\nTobacco manufacturing | | P |"),
        part(2, "Chemicals; primary metal manufacturing | Manufactures plastics | P |"),
        part(3, "Signs | Manufacturing of signs | P |"),
        part(4, "Office and warehousing | Storage of goods | P |"),
    ]

    def sent(description: str, parts: list[SourceChunk]) -> list[str]:
        request = RetrievalProviderRequest(
            district="industrial-zone", inferred_use="general", project_description=description,
            jurisdiction_id="testville", district_code="I-2",
        )  # fmt: skip
        top = _ensure_use_table_rows([], [(1.0, c) for c in parts], request=request)
        return _excerpts_for_analysis(
            [SourceCitation(source_id=c.source_id, title=c.title, excerpt=c.chunk_text, section_ref="1", metadata=c.metadata) for _, c in top], "I-2"
        )

    factory = sent("Open a manufacturing plant with an office.", table)
    assert all(any(name in text for text in factory) for name in ("Tobacco", "Chemicals", "Signs"))
    assert factory[-1].startswith("[Note: I-2's own use table lists manufacturing by what is made")
    assert "lists manufacturing by" not in sent("Open a warehouse with an office.", table)[-1]
    rental = part(6, "Equipment rental | Machinery for uses such as manufacturing | P |")
    assert "lists manufacturing by" not in sent("Open a manufacturing plant.", [rental, table[2], table[3]])[-1]
    # A table with a row for it needs no help.
    general = part(5, "Light manufacturing | | C |")
    assert "lists manufacturing by" not in sent("Open a manufacturing plant.", [*table, general])[-1]


def test_hamptons_pdf_use_table_answers_everyday_projects() -> None:
    """Hampton publishes its use table only as a PDF, read into the pack by hand (#542)."""
    import json
    from pathlib import Path

    from app.ai.use_table import resolve_use_column

    pack = Path(__file__).parents[1] / "app/data/source_packs/va/hampton-va/manifest.json"
    parts = {
        source["section_ref"][-1]: source["full_text"]
        for source in json.loads(pack.read_text(encoding="utf-8"))["sources"]
        if source["section_ref"].startswith("Sec. 3-2, Part")
    }
    for part, code, row, mark in (
        ("A", "R-22", "freight containers", "blank"),
        ("A", "M-1", "freight containers", "P*"),
        ("A", "R-22", "1-family detached dwelling", "P*"),
        ("A", "C-1", "retail sales, general (A)", "P"),
        ("A", "C-1", "restaurant 2", "ZA*"),
        ("A", "M-1", "appliances, food", "P"),
        ("A", "M-2", "paint, paper, plastic]", "P"),
        ("B", "DT-3", "restaurant 1", "blank"),
        ("B", "RT-1", "restaurant 1", "P*"),
    ):
        lines = resolve_use_column(parts[part], code).split("\n")
        assert any(row in line and line.endswith(f"[{code} = {mark}]") for line in lines), (code, row)


def test_only_words_that_name_the_use_count_toward_another_districts_list():
    """Richmond (#548): "two employees" matched "Two-family dwellings", and "diesel generators" a diesel engine shop."""
    from app.ai.hybrid_local_retriever import _ensure_use_named_elsewhere

    def use_list(code: str, text: str) -> SourceChunk:
        chunk = _chunk(code, f"[Uses - {code} DISTRICT] {text}", code, ["general", "principal_uses"])
        return chunk.model_copy(update={"districts": [code], "title": f"Uses - {code} DISTRICT"})

    lists = [
        use_list("R-1", "Single-family detached dwellings"),
        use_list("R-6", "Two-family dwellings"),
        use_list("R-8", "Dwelling, multiple-family"),
        use_list("B-2", "13. Hotels and motels."),
        use_list("B-4", "6.1B-2-1.34 Restaurant."),
        use_list("R-T", "Dwelling, townhouse | — | P | P |"),
        use_list("M-1", "Repair and servicing of diesel engines"),
        use_list("B-3", "Auto, truck and boat sales, rental, service and general repair"),
    ]

    def found(text: str, code: str = "R-1") -> dict[str, bool]:
        request = replace(_request(), project_description=text, district_code=code)
        return {c.chunk_id: c.metadata["names_use"] for _, c in _ensure_use_named_elsewhere([], lists, request)}

    assert found("Build a data center with diesel generators") == {"M-1": False}
    repair = found("Open a motor vehicle repair shop. Two employees.")
    assert repair["B-3"] and "R-6" not in repair
    # One word, or words too general alone, can still be the whole name.
    assert found("Open a hotel")["B-2"]
    assert found("Open a restaurant with 60 seats")["B-4"]
    assert found("Build 20 townhouses")["R-T"]
    assert found("Construct a multi-family building", "B-3")["R-8"]  # "multiple-family"
    assert found("Build a 30-unit apartment building", "B-3")["R-8"]
    assert found("Build a single-family house", "B-3")["R-1"]
    assert found("Build a duplex", "B-3")["R-6"]


def test_a_long_line_names_the_use_when_it_starts_with_it():
    """Richmond TOD-1 lists restaurants, but live answers overlooked the line 2 times in 5 (#552)."""
    from app.ai.hybrid_local_retriever import _note_lines_naming_the_use

    conditions = "Such establishments may include areas outside an enclosed building, provided that a deck or patio is 100 feet from any dwelling."

    def noted(line: str, project: str = "Open a restaurant") -> list[str]:
        own = _chunk("own", f"{line} {conditions}", "Sec. 1", ["principal_uses"]).model_copy(update={"districts": ["TOD-1"]})
        request = replace(_request(), project_description=project, district_code="TOD-1")
        return _note_lines_naming_the_use([(1.0, own)], [own], request)[0][1].metadata.get("lines_naming_use", [])

    assert noted("Restaurants, tearooms, cafes and similar establishments.")[0].startswith("Restaurants, tearooms")
    assert noted("Parking areas serving restaurants, cafes and shops.") == []
    assert noted("Hotels, but not motels.", "Build a motel or hotel") == []
    assert noted("Dwelling units, other than a two-family dwelling.", "Build a two-family dwelling with two units") == []
    assert noted("Car, motorcycle or RV dealer.", "Open a car wash") == []
    own = _chunk("own", f"Restaurants, cafeterias | 2510 | {conditions} | C |", "Sec. 1", ["principal_uses"]).model_copy(update={"districts": ["I-1"]})
    request = replace(_request(), project_description="Open a restaurant", district_code="I-1")
    marked = _note_lines_naming_the_use([(1.0, own)], [own], request)[0][1]
    assert marked.metadata["lines_naming_use"][0].endswith("... | C")


def test_the_definition_after_a_chunks_title_names_its_row():
    # Every stored chunk opens with its section's title, which hid Henrico's "Retail sales establishment" (#556).
    # Two names on one chunk take one of the places: Bedford's car repairs had pushed out shoe repair.
    from app.ai.hybrid_local_retriever import _ensure_defined_use_row

    tagged = ["general", "principal_uses"]
    rows = [
        _chunk("cars", "Use | B-1 | B-2 |\nCar repair, major | | R |\nCar repair, minor | | R |", "4205", tagged),
        _chunk("shoes", "Use | B-1 | B-2 |\nConsumer repair | | R |", "4205", tagged),
        _chunk("other", "Use | B-1 | B-2 |\nAirport | | |", "4205", tagged),
    ]
    definitions = [
        _chunk("d1", "[Sec. 8405. - Uses.] Consumer repair. A shop for the repair of watches and much else that people own at home.", "8405", ["general", "use_definitions"]),
        _chunk("d2", "[Sec. 8405. - Uses.] Car repair, major. The repair of engines.\nCar repair, minor. The repair of tires.\nAirport. Land for aircraft to take off and land on.", "8405", ["general", "use_definitions"]),
    ]
    request = RetrievalProviderRequest(
        district="x", inferred_use="general", project_description="Open a repair business.", jurisdiction_id="testville", district_code="B-2"
    )

    top = _ensure_defined_use_row([], [(4.0, row) for row in rows], definitions, request)

    assert {chunk.chunk_id for _, chunk in top} == {"cars", "shoes"}


def test_auto_repair_finds_the_automotive_row():
    from app.ai.hybrid_local_retriever import _table_row_fit

    rows = [
        _chunk(name, f"Use | B-1 | B-3 |\n{label} | | R |", "4205", ["general", "principal_uses"])
        for name, label in (("auto", "Automotive repair"), ("any", "Repair establishment"), ("wash", "Auto detailing"))
    ]
    request = RetrievalProviderRequest(
        district="x", inferred_use="general", project_description="Open an auto repair shop.", jurisdiction_id="testville", district_code="B-3"
    )
    fit = _table_row_fit(request, rows)
    assert fit(rows[0]) > max(fit(rows[1]), fit(rows[2]))


def test_a_vet_clinic_gets_the_animal_care_row_after_two_other_clinics():
    # Knoxville: "Medical/dental clinic" and "drug treatment clinic" share more words (#556).
    from app.ai.hybrid_local_retriever import _ensure_defined_use_row

    names = ["Medical clinic", "Drug treatment clinic", "Animal care facility", "Airport"]
    rows = [_chunk(name, f"Use | B-1 | B-2 |\n{name} | | P |", "9.2", ["general", "principal_uses"]) for name in names]
    definitions = _chunk(
        "defs",
        "Medical clinic. A clinic, or any other clinic for people who are ill.\n"
        "Drug treatment clinic. A clinic, or any other clinic that treats people.\n"
        "Animal care facility. An establishment which provides care for domestic pets, including grooming, boarding, training, "
        "day care, adoption and medical treatment by a licensed professional in a clinic, with overnight stays, indoor runs, "
        "fenced yards, retail sales of supplies, and rooms where owners wait during each appointment.\n"
        "Airport. Land where aircraft take off and land each day.\n",
        "2.3",
        ["general", "use_definitions"],
    )
    request = RetrievalProviderRequest(
        district="x", inferred_use="general", project_description="Open a veterinary clinic.", jurisdiction_id="testville", district_code="B-2"
    )
    top = _ensure_defined_use_row([], [(4.0, row) for row in rows], [definitions], request)
    assert "Animal care facility" in {chunk.chunk_id for _, chunk in top}


def test_a_short_vehicle_line_names_the_use_only_with_its_own_word():
    from app.ai.hybrid_local_retriever import _note_lines_naming_the_use

    def noted(line: str, project: str) -> list[str]:
        own = _chunk("own", line, "Sec. 1", ["principal_uses"]).model_copy(update={"districts": ["B-3"]})
        request = replace(_request(), project_description=project, district_code="B-3")
        return _note_lines_naming_the_use([(1.0, own)], [own], request)[0][1].metadata.get("lines_naming_use", [])

    assert noted("Car or Truck Wash", "Open a car wash") == ["Car or Truck Wash"]
    assert noted("Automobile, truck and bicycle assembly.", "Open an auto repair shop") == []
