from __future__ import annotations

import json

import pytest

from services.ingestion.scraper.fetchers.municode import (
    DeepLinker,
    MunicodeFetcher,
    _as_dict,
    _section_ref_from_title,
    _slugify_product,
    find_zoning_node,
    null_content_section_doc_ids,
    parse_client_id,
    parse_code_product_id,
    parse_content_sections,
    parse_job,
    parse_toc_children,
    select_zoning_product,
)

from .conftest import load_fixture


def test_parse_client_id():
    assert parse_client_id(load_fixture("municode_client.json")) == 8130


def test_parse_client_id_from_state_listing():
    listing = [
        {"ClientName": "Brentwood", "ClientID": 12055},
        {"ClientName": "Nolensville", "ClientID": 20633},
    ]
    assert parse_client_id(listing, "nolensville") == 20633
    with pytest.raises(ValueError, match="No Municode client named 'Nolensvill'"):
        parse_client_id(listing, "Nolensvill")


def test_parse_code_product_id():
    assert parse_code_product_id(load_fixture("municode_clientcontent.json")) == 10159


def test_select_zoning_product_prefers_dedicated_zoning_code():
    # Chesapeake-style: separate "Code of Ordinances" + "Zoning" products.
    product_id, name, is_dedicated = select_zoning_product(
        load_fixture("municode_clientcontent_dual.json")
    )
    assert product_id == 12653
    assert name == "Zoning"
    assert is_dedicated is True


def test_select_zoning_product_falls_back_to_combined_code():
    # Blacksburg-style: a single combined Code of Ordinances product (zoning
    # lives inside it as an appendix).
    product_id, name, is_dedicated = select_zoning_product(
        load_fixture("municode_clientcontent.json")
    )
    assert product_id == 10159
    assert is_dedicated is False


def test_slugify_product_matches_municode_url_convention():
    assert _slugify_product("Zoning") == "zoning"
    assert _slugify_product("Code of Ordinances") == "code_of_ordinances"
    assert (
        _slugify_product("Unified Development Ordinance")
        == "unified_development_ordinance"
    )
    assert _slugify_product("") == "code_of_ordinances"


def test_section_ref_from_title_handles_both_numbering_styles():
    # Blacksburg-style "Sec." numbering.
    assert _section_ref_from_title("Sec. 4211 - Home occupations.") == "Sec. 4211"
    assert _section_ref_from_title("Sec 4211 - Home occupations.") == "Sec. 4211"
    # Chesapeake-style "§" numbering (dedicated Zoning product); trailing
    # punctuation from "§ 6-100. - Intent." is dropped.
    assert _section_ref_from_title("§ 6-100. - Intent.") == "§ 6-100"
    assert _section_ref_from_title("§ 6-301. - Description.") == "§ 6-301"
    # Alexandria-style bare numbering (no "Sec."/"§" prefix).
    assert _section_ref_from_title("3-101 - Purpose.") == "3-101"
    assert _section_ref_from_title("3-102.1 - Administrative special uses.") == "3-102.1"
    assert _section_ref_from_title("40.2-100 - Title.") == "40.2-100"
    # Culpeper County letters its articles; Hanover County spells out "Section" (#366).
    assert _section_ref_from_title("4A-2. - Use regulations.") == "4A-2"
    assert _section_ref_from_title("Section 26-6. - Definitions.") == "Sec. 26-6"
    # Structural / non-section headings parse to None.
    assert _section_ref_from_title("ARTICLE 6. - RESIDENTIAL DISTRICTS") is None
    assert _section_ref_from_title("ARTICLE III. - RESIDENTIAL ZONE REGULATIONS") is None


def test_section_ref_from_title_handles_appendix_letter_numbering():
    """Springfield, TN publishes its zoning ordinance as "Appendix A" with sections
    numbered A-501, so a digit-leading pattern extracts nothing and the whole
    ordinance scrapes to zero sections."""
    assert _section_ref_from_title("A-501. - Statement of Purpose.") == "A-501"
    assert _section_ref_from_title("A-504. - R40 Low Density Residential Districts.") == "A-504"
    assert _section_ref_from_title("AB-12 - Something.") == "AB-12"

    # District labels are letter + a single digit and appear as ordinary body
    # headings; they are not citable sections and must not be captured.
    assert _section_ref_from_title("R-1 Residential District") is None
    assert _section_ref_from_title("B-2 General Business District") is None
    assert _section_ref_from_title("M-1 Light Industrial") is None


def test_as_dict_reports_empty_municode_response_as_missing_content():
    """Municode answers "registered but nothing published" with HTTP 204 and an empty
    body (Lebanon, TN). Raw json.loads turns that into "Expecting value: line 1
    column 1", which reads like a parser bug instead of absent content."""
    with pytest.raises(ValueError, match="HTTP 204"):
        _as_dict("")
    with pytest.raises(ValueError, match="HTTP 204"):
        _as_dict("   ")


def test_deep_linker_uses_dedicated_code_slug():
    deep_link = DeepLinker(state="VA", city_slug="chesapeake", code_slug="zoning")
    assert deep_link.home_url == "https://library.municode.com/va/chesapeake/codes/zoning"
    assert deep_link("ZO_ART6REDI") == (
        "https://library.municode.com/va/chesapeake/codes/zoning?nodeId=ZO_ART6REDI"
    )


def test_parse_job_extracts_effective_date_from_banner():
    job_id, effective = parse_job(load_fixture("municode_job.json"))
    assert job_id == 485152
    # Banner: "...Ordinance No. 2104, enacted December 9, 2025."
    assert effective == "2025-12-09"


def test_find_zoning_node_picks_zoning_not_subdivision():
    node_id, heading = find_zoning_node(load_fixture("municode_toc_root.json"))
    assert node_id == "CO_APXAORNO1137BLZOOR"
    assert "ZONING" in heading.upper()
    assert "SUBDIVISION" not in heading.upper()


def test_parse_toc_children_shape():
    children = parse_toc_children(load_fixture("municode_toc_zoning_children.json"))
    assert children
    headings = {c["heading"] for c in children}
    assert any("ARTICLE" in h.upper() for h in headings)
    assert all(set(c) == {"id", "heading", "has_children", "pdf_only"} for c in children)


def test_parse_content_sections_emits_one_per_section_with_real_text():
    deep_link = DeepLinker(state="VA", city_slug="blacksburg")
    records = parse_content_sections(
        load_fixture("municode_content_homeocc.json"),
        deep_link=deep_link,
        breadcrumb=["ARTICLE IV. - USE AND DESIGN STANDARDS"],
        effective_date="2025-12-09",
    )
    # Reserved + structural docs are skipped; substantive sections remain.
    assert len(records) >= 6
    by_ref = {r.section_ref: r for r in records}

    # Home occupations section is present, citable, with deep link and real text.
    assert "Sec. 4211" in by_ref
    home_occ = by_ref["Sec. 4211"]
    assert home_occ.heading.startswith("Sec. 4211")
    assert "nodeId=CO_APXAORNO1137BLZOOR_ARTIVUSDEST_DIV2REUS_S4211HOOC" in home_occ.url
    assert "home occupation" in home_occ.text.lower()
    assert home_occ.source_type == "zoning_ordinance"
    assert home_occ.effective_date == "2025-12-09"
    assert home_occ.breadcrumb == ["ARTICLE IV. - USE AND DESIGN STANDARDS"]

    # Reserved placeholder sections must be excluded.
    assert all("reserved" not in r.heading.lower() for r in records)
    # No empty text records.
    assert all(r.text.strip() for r in records)


def test_deep_linker_home_url():
    deep_link = DeepLinker(state="VA", city_slug="blacksburg")
    assert deep_link.home_url == (
        "https://library.municode.com/va/blacksburg/codes/code_of_ordinances"
    )


def test_parse_content_sections_letter_outline_qualified_by_article():
    # Danville, VA (Ch. 41) organizes Article -> lettered sections ("A. -
    # Purpose and Intent.") with no "Sec. N" numbering.  The letters must be
    # emitted as sections with refs qualified by the article number.
    deep_link = DeepLinker(state="VA", city_slug="danville", code_slug="zoning")
    records = parse_content_sections(
        load_fixture("municode_content_danville_art7.json"),
        deep_link=deep_link,
        breadcrumb=["Chapter 41 - ZONING ORDINANCE"],
        effective_date="2025-06-03",
    )
    by_ref = {r.section_ref: r for r in records}
    assert "7.A" in by_ref
    purpose = by_ref["7.A"]
    assert purpose.heading == "A. - Purpose and Intent."
    assert "nodeId=CH41ZOOR_ART7NOUS_APUIN" in purpose.url
    assert purpose.text.strip()
    # The structural article doc itself must not become a record.
    assert not any(r.heading.startswith("ARTICLE") for r in records)


def test_parse_content_sections_letter_outline_article_from_breadcrumb():
    # A chunk that starts mid-article carries no article doc; the enclosing
    # article number is seeded from the breadcrumb.  Letter-suffixed article
    # numbers ("ARTICLE 3.N:") qualify as "3.N.C".
    deep_link = DeepLinker(state="VA", city_slug="danville", code_slug="zoning")
    payload = {
        "Docs": [
            {
                "Id": "CH41ZOOR_ART3.NPLSHCECOPLSHCEDI._C",
                "Title": "C. - Uses Permitted by Special Use Permit.",
                "Content": "<p>Uses permitted by special use permit.</p>",
            }
        ]
    }
    records = parse_content_sections(
        payload,
        deep_link=deep_link,
        breadcrumb=[
            "Chapter 41 - ZONING ORDINANCE",
            "ARTICLE 3.N: - PS-C, PLANNED SHOPPING CENTER COMMERCIAL",
        ],
    )
    assert [r.section_ref for r in records] == ["3.N.C"]


def test_parse_content_sections_letter_outline_without_article_is_skipped():
    # A bare letter heading with no article context anywhere is not citable.
    deep_link = DeepLinker(state="VA", city_slug="danville", code_slug="zoning")
    payload = {
        "Docs": [
            {
                "Id": "SOME_NODE",
                "Title": "A. - Orphan.",
                "Content": "<p>text</p>",
            }
        ]
    }
    assert parse_content_sections(payload, deep_link=deep_link) == []


def test_null_content_section_doc_ids_flags_only_empty_substantive_sections():
    # Municode serves some oversized chunk groups (e.g. Alexandria Articles
    # II—IV) with Content=null on every doc; those sections must be re-fetched
    # per doc.  Structural, reserved, and content-bearing docs are not flagged.
    payload = {
        "Docs": [
            {
                "Id": "ARTIIIREZORE",
                "Title": "ARTICLE III. - RESIDENTIAL ZONE REGULATIONS",
                "Content": None,
            },
            {
                "Id": "ARTIIIREZORE_3-101PU",
                "Title": "3-101 - Purpose.",
                "Content": None,
            },
            {
                "Id": "ARTIIIREZORE_S3-100R-REZO",
                "Title": "Sec. 3-100 - R-20 Residential zone.",
                "Content": "",
            },
            {
                "Id": "ARTIIIREZORE_3-103RE",
                "Title": "3-103 - Reserved.",
                "Content": None,
            },
            {
                "Id": "ARTIIIREZORE_3-102PEUS",
                "Title": "3-102 - Permitted uses.",
                "Content": "<p>The following uses are permitted.</p>",
            },
        ]
    }
    assert null_content_section_doc_ids(payload) == [
        "ARTIIIREZORE_3-101PU",
        "ARTIIIREZORE_S3-100R-REZO",
    ]


def test_find_zoning_node_in_volumes_prefers_chapter_over_charter_section():
    # Roanoke City pattern: no zoning heading at the TOC root; chapters live
    # under intermediate volume nodes, and the charter volume contains an
    # incidental "Sec. 62 - Zoning." powers section that must NOT win over
    # "Chapter 36.2 - ZONING".
    import json as _json

    from services.ingestion.scraper.fetchers.municode import MunicodeFetcher

    toc_root = {
        "Children": [
            {"Id": "CH", "Heading": "CHARTER", "HasChildren": True},
            {"Id": "VOL2", "Heading": "CODE OF THE CITY OF ROANOKE (1979)", "HasChildren": True},
        ]
    }
    children_by_node = {
        "CH": [
            {"Id": "CH_S62ZO", "Heading": "Sec. 62 - Zoning.", "HasChildren": False},
        ],
        "VOL2": [
            {"Id": "CORO1979_CH35WA", "Heading": "Chapter 35 - WATER", "HasChildren": True},
            {"Id": "CORO1979_CH36.2ZO", "Heading": "Chapter 36.2 - ZONING", "HasChildren": True},
        ],
    }

    class _FakeClient:
        def get_text(self, url, cache_suffix=None):
            node_id = url.rsplit("nodeId=", 1)[1]
            return _json.dumps(children_by_node[node_id])

    fetcher = MunicodeFetcher()
    node_id, heading = fetcher._find_zoning_node_in_volumes(
        _FakeClient(), job_id=1, product_id=2, toc_root=toc_root
    )
    assert node_id == "CORO1979_CH36.2ZO"
    assert heading == "Chapter 36.2 - ZONING"


def test_parse_job_treats_dotnet_min_date_as_no_date():
    """Municode serves DateTime.MinValue when it has no publish date.

    Laundering it through puts "0001-01-01" on every source in the pack, which
    then displays as the ordinance's effective date.
    """
    from services.ingestion.scraper.fetchers.municode import parse_job

    job_id, effective = parse_job({"Id": 7, "PublishDate": "0001-01-01T00:00:00"})
    assert job_id == 7
    assert effective is None

    _, real = parse_job({"Id": 7, "PublishDate": "2025-06-10T00:00:00"})
    assert real == "2025-06-10"


def test_collect_sections_prefers_the_deepest_breadcrumb(monkeypatch):
    # A parent chunk group's CodesContent can return its whole subtree, so the
    # same section arrives twice: once under the shallow ARTICLE breadcrumb and
    # once under the DIVISION one.  Dedupe is first-wins, so without a
    # deepest-first ordering the DIVISION level is silently lost -- which
    # unhooks every `division_contains` classification rule for the pack.
    fetcher = MunicodeFetcher(request_delay=0)
    content = json.dumps(
        {"Docs": [{"Id": "SEC3020", "Title": "Sec. 3020. - Permitted uses.",
                   "Content": "<p>Single-family dwellings are permitted.</p>"}]}
    )
    monkeypatch.setattr(
        MunicodeFetcher,
        "_find_chunk_group_nodes",
        lambda *a, **k: [
            ("ARTIII", ["APPENDIX A", "ARTICLE III. - DISTRICT STANDARDS"]),
            ("DIV2", ["APPENDIX A", "ARTICLE III. - DISTRICT STANDARDS",
                      "DIVISION 2. - RURAL RESIDENTIAL 1"]),
        ],
    )

    class _StubClient:
        def get_text(self, url, cache_suffix=None):
            return content

    records = fetcher._collect_sections(
        client=_StubClient(),
        job_id=1,
        product_id=2,
        zoning_node_id="ROOT",
        zoning_heading="APPENDIX A",
        deep_link=DeepLinker(state="VA", city_slug="blacksburg"),
        effective_date="2026-01-01",
    )

    assert len(records) == 1
    assert records[0].breadcrumb[-1] == "DIVISION 2. - RURAL RESIDENTIAL 1"


def test_fetch_with_known_product_id_skips_retired_client_content(monkeypatch):
    # Municode retired /ClientContent (404, 2026-12) and fronted the API with a
    # Cloudflare challenge; a rescrape reuses the manifest's product id instead.
    from services.ingestion.scraper.fetchers import municode

    seen: dict = {"urls": []}

    class _FakeClient:
        def __init__(self, config):
            seen["impersonate"] = config.impersonate

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get_text(self, url, cache_suffix=None):
            seen["urls"].append(url)
            assert "/ClientContent/" not in url
            if "/Clients/stateAbbr" in url:
                return json.dumps([{"ClientID": 8130, "ClientName": "Blacksburg"}])
            if "/Jobs/latest/" in url:
                return json.dumps({"Id": 9, "PublishDate": "2026-05-12T00:00:00"})
            return json.dumps(
                {"Children": [{"Id": "Z", "Heading": "APPENDIX A - ZONING ORDINANCE"}]}
            )

    monkeypatch.setattr(municode, "PoliteHttpClient", _FakeClient)
    monkeypatch.setattr(MunicodeFetcher, "_collect_sections", lambda self, **k: [])

    result = MunicodeFetcher(impersonate="chrome", product_id=10159).fetch(
        city="Blacksburg", state="VA"
    )

    assert seen["impersonate"] == "chrome"
    assert any("/Jobs/latest/10159" in u for u in seen["urls"])
    assert result.provenance["product_id"] == 10159
    assert result.provenance["code_slug"] == "code_of_ordinances"


def test_new_city_finds_its_product_by_name_when_client_content_is_gone(monkeypatch):
    # A new city has no product id to reuse, so it asks /Products/name for each
    # zoning hint, then the combined Code of Ordinances (Chesterfield, 2026-12).
    from urllib.error import HTTPError

    from services.ingestion.scraper.fetchers import municode

    asked: list[str] = []

    class _FakeClient:
        def __init__(self, config):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get_text(self, url, cache_suffix=None):
            if "/ClientContent/" in url:
                raise HTTPError(url, 404, "", {}, None)
            if "/Clients/stateAbbr" in url:
                return json.dumps([{"ClientID": 5284, "ClientName": "Chesterfield County"}])
            if "/Products/name" in url:
                asked.append(url.split("productName=")[1])
                if url.endswith("code%20of%20ordinances"):
                    return json.dumps({"IsSuccess": True, "Model": {"ProductID": 10531, "ProductName": "Code of Ordinances"}})
                return json.dumps({"IsSuccess": False, "Model": None})
            if "/Jobs/latest/" in url:
                return json.dumps({"Id": 9, "PublishDate": "2026-05-12T00:00:00"})
            return json.dumps({"Children": [{"Id": "Z", "Heading": "Chapter 19.1 - ZONING"}]})

    monkeypatch.setattr(municode, "PoliteHttpClient", _FakeClient)
    monkeypatch.setattr(MunicodeFetcher, "_collect_sections", lambda self, **k: [])

    result = MunicodeFetcher().fetch(city="Chesterfield County", state="VA")

    assert asked[0] == "unified%20development%20ordinance" and asked[-1] == "code%20of%20ordinances"
    assert "land%20development%20code" in asked  # Mt. Juliet's, matched by whole name (#385)
    assert result.provenance["product_id"] == 10531
    assert result.provenance["code_slug"] == "code_of_ordinances"


def test_walk_records_sections_published_only_as_a_pdf():
    """Chattanooga's Article VI is an uploaded PDF (DocType 2) with no text (#286)."""
    import json as _json

    from services.ingestion.scraper.fetchers.municode import MunicodeFetcher

    children = [
        {"Id": "CH38_ARTI", "Heading": "ARTICLE I. - GENERAL", "HasChildren": False, "Data": {"DocType": 1}},
        {"Id": "DC", "Heading": "ARTICLE VI. - DOWNTOWN", "HasChildren": False, "Data": {"DocType": 2}},
    ]

    class _FakeClient:
        def get_text(self, url, cache_suffix=None):
            return _json.dumps(children)

    fetcher = MunicodeFetcher()
    fetcher._find_chunk_group_nodes(_FakeClient(), 1, 2, "CH38", [])
    assert fetcher._pdf_only == ["ARTICLE VI. - DOWNTOWN"]


def test_numbered_headings_the_parser_drops_are_reported():
    from services.ingestion.scraper.fetchers.municode import unparsed_section_titles

    titles = [
        "4AB-2. - Use regulations.", "Sect. 9 - Signs.",  # lost
        "4A-2. - Use regulations.", "Section 26-6. - Definitions.", "A-501. - Purpose.",  # parsed
        "ARTICLE 3. - AGRICULTURAL DISTRICT A-1", "SUPPLEMENT HISTORY TABLE", "7. - Reserved.",  # not sections
    ]
    assert unparsed_section_titles({"Docs": [{"Title": t} for t in titles]}) == titles[:2]


def test_article_with_no_sections_becomes_one_record():
    # Johnson City's definitions are 120k characters directly under "ARTICLE II".
    link = DeepLinker(state="tn", city_slug="johnson_city")
    body = "<p>" + "DWELLING: a building used for residence. " * 20 + "</p>"
    article = {"Id": "ARTII", "Title": "ARTICLE II - DEFINITION OF TERMS", "Content": body}
    records = parse_content_sections({"Docs": [article]}, deep_link=link)
    assert [r.section_ref for r in records] == ["Article II"]

    # Beside real sections, or as a short pointer, an article doc is still structural.
    section = {"Id": "S1", "Title": "6.1 - R-1 DISTRICT", "Content": "<p>Uses.</p>"}
    assert [r.section_ref for r in parse_content_sections({"Docs": [article, section]}, deep_link=link)] == ["6.1"]
    note = {"Id": "ARTV", "Title": "ARTICLE V - SIGNS", "Content": "<p>See Chapter 9.</p>"}
    assert parse_content_sections({"Docs": [note]}, deep_link=link) == []


def test_a_development_code_split_into_parts_gives_only_its_zoning_part(monkeypatch):
    """Mt. Juliet's subdivision, zoning and stormwater parts reuse section numbers (#385)."""
    from services.ingestion.scraper.fetchers import municode

    headings: list[str] = []
    walked: list[list[str]] = []

    class _FakeClient:
        def __init__(self, config):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get_text(self, url, cache_suffix=None):
            if "/ClientContent/" in url:
                return json.dumps({"codes": [{"productName": "Land Development Code", "productId": 14839}]})
            if "/Clients/stateAbbr" in url:
                return json.dumps([{"ClientID": 3423, "ClientName": "Mt. Juliet"}])
            if "/Jobs/latest/" in url:
                return json.dumps({"Id": 9, "PublishDate": "2026-01-12T00:00:00"})
            return json.dumps({"Id": "14839", "Children": [{"Id": h, "Heading": h} for h in headings]})

    monkeypatch.setattr(municode, "PoliteHttpClient", _FakeClient)
    monkeypatch.setattr(
        MunicodeFetcher, "_collect_sections",
        lambda self, **k: walked.append([c["Heading"] for c in k["dedicated_children"]]) or [],
    )
    for headings in (
        ["Part A - SUBDIVISION REGULATIONS", "Part B - ZONING REGULATIONS", "Part C - STORMWATER ORDINANCE"],
        ["ARTICLE 1. - GENERAL", "ARTICLE 2. - ZONING DISTRICTS"],  # no parts: the whole code
    ):
        MunicodeFetcher().fetch(city="Mt. Juliet", state="TN")
    assert walked == [["Part B - ZONING REGULATIONS"], ["ARTICLE 1. - GENERAL", "ARTICLE 2. - ZONING DISTRICTS"]]
