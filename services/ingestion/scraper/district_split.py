"""Split a section that lists every district's uses as prose (Stafford County, #300).

Stafford's Sec. 28-35 holds "Uses permitted by right:" and "Conditional use permit:"
lists for 24 districts in one 92k-character section. Chunked whole, a list loses the
district and permission type it belongs to. One record per district and lettered
subsection puts both in the record's heading, which ingestion stamps on every chunk.
Opt-in per section, via ``run_scrape.py --split-districts``.
"""

from __future__ import annotations

import re
from dataclasses import replace
from fnmatch import fnmatchcase

from .fetchers.base import SectionRecord
from .manifest_builder import _collapse_keeping_lines

_USES = re.compile(r"Uses permitted by[ -]right", re.IGNORECASE)
# "Table 3.1(a) Standards for Transfer ..." on its own line: the lists under it are
# not the districts' ordinary uses, so their headings must say so.
_TABLE = re.compile(r"Table \d[\w.]*(?:\(\w\))?\.? [A-Z][^,.]{3,90}$")


def _code(heading: str) -> str:
    in_parens = re.search(r"\(([A-Z]{2,6})\)", heading)
    return in_parens.group(1) if in_parens else heading.split()[0]


def split_by_district(record: SectionRecord) -> list[SectionRecord]:
    lines = _collapse_keeping_lines(record.text).splitlines()
    starts = []
    for i in range(1, len(lines) - 1):
        if lines[i].strip() == "(a)" and _USES.match(lines[i + 1]):
            starts.append(i - 2 if lines[i - 1].startswith("The purpose of") else i - 1)
    if not starts:
        raise ValueError(f"{record.section_ref}: no per-district use lists to split")

    records = [replace(record, text="\n".join(lines[: starts[0]]))]
    tables = [(i, line.strip()) for i, line in enumerate(lines) if _TABLE.match(line.strip())]
    for start, end in zip(starts, [*starts[1:], len(lines)]):
        name = lines[start].strip().rstrip(".:")
        above = [table for i, table in tables if i < start]
        table = above[-1] if len(above) > 1 else ""  # the first table is the ordinary case
        cuts, letter = [], "a"
        for i in range(start + 1, end):
            # Only the next letter in sequence opens a subsection; (a)-(d) nested
            # under "(d) Requirements" restart the alphabet.
            if lines[i].strip() == f"({letter})":
                cuts.append((i, letter))
                letter = chr(ord(letter) + 1)
        cuts[0] = (start, "a")  # the district's name and purpose lead its first list
        for (begin, letter), stop in zip(cuts, [*(i for i, _ in cuts[1:]), end]):
            body = lines[begin:stop]
            topic = re.split(r"[:.]", body[body.index(f"({letter})") + 1])[0].strip()
            ref = ", ".join(filter(None, [record.section_ref, " ".join(table.split()[:2]), f"{_code(name)}({letter})"]))
            records.append(replace(
                record,
                section_ref=ref,
                heading=" - ".join(filter(None, [record.section_ref, table, name, topic])),
                text="\n".join(body),
                # Distinct, and stable across rescrapes: refresh_source_pack pairs by URL.
                url=f"{record.url}#{re.sub(r'[^A-Za-z0-9]+', '-', ref).strip('-')}",
            ))
    return [r for r in records if not r.is_empty]


def split_by_part(record: SectionRecord) -> list[SectionRecord]:
    """One record per numbered part of a single-district section (Johnson City, #308).

    "6.17 - B-4 ..." runs 6.17.2 PERMITTED USES, 6.17.3 USES PERMITTED BY ... SPECIAL
    EXCEPTION, then setbacks. Chunked whole, a special exception reads like a permitted
    use. Culpeper County (#371) puts number and topic on one line: "3-2-2 Conditional
    uses: ...". A section with no permitted-uses part is left as it is.
    """
    lines = _collapse_keeping_lines(record.text).splitlines()
    cuts: list[int] = []
    topics: list[str] = []
    sep = "."
    for i, line in enumerate(lines[:-1]):
        number = len(cuts) + 1
        inline = re.match(rf"{re.escape(record.section_ref)}-{number}\.? ([A-Z][^:.]*)", line)
        if inline or line.strip().rstrip(".") == f"{record.section_ref}.{number}":
            sep = "-" if inline else "."
            cuts.append(i)
            topics.append(inline.group(1).strip() if inline else lines[i + 1].strip().rstrip(":."))
    if not any(re.match(r"(?:PERMITTED (?:PRINCIPAL )?|PRINCIPAL )USES", t, re.IGNORECASE) for t in topics):
        return [record]
    pieces = []
    for n, (begin, stop) in enumerate(zip([0, *cuts[1:]], [*cuts[1:], len(lines)]), start=1):
        ref = f"{record.section_ref}{sep}{n}"
        url = f"{record.url}#{ref.replace('.', '-')}"
        if sep == "-" and n == 1:
            # Prod reindex never deletes a source, so an already indexed section must be
            # overwritten by its first part, not left behind unsplit under its old id.
            ref, url = record.section_ref, record.url
        pieces.append(replace(
            record, section_ref=ref, heading=f"{record.heading} - {topics[n - 1]}",
            text="\n".join(lines[begin:stop]), url=url,
        ))
    return pieces


# "R-2 District purpose", "SC District boundaries"
_NAMED = re.compile(r"\b([A-Z]{1,3}-[A-Z0-9]+|[A-Z]{2,3}) District\b", re.IGNORECASE)


def _group(record: SectionRecord) -> str:
    """"Sec. 35.2-42" for "Sec. 35.2-42.1."; "" for "Sec. 114-251", which has no subsection."""
    group = record.section_ref.rstrip(".").rpartition(".")[0]
    return group if re.search(r"\d$", group) else ""


def _codes_by_group(records: list[SectionRecord]) -> dict[str, set[str]]:
    groups: dict[str, set[str]] = {}
    for record in records:
        found = {code for code in _NAMED.findall(record.heading) if code == code.upper()}
        groups.setdefault(_group(record), set()).update(found)
    return groups


def name_districts(records: list[SectionRecord]) -> list[SectionRecord]:
    """Append the district to headings that leave it to the division above them.

    Spotsylvania (#304) titles every list just "Permitted uses." under "DIVISION 17. -
    COMMERCIAL 1 (C-1) DISTRICT". Ingestion stamps the heading on each chunk, so the
    later pieces of a long list never said whose they were.

    Lynchburg (#527) has no such division: "35.2-42.2 Authorized uses." follows
    "35.2-42.1 R-2 District purpose.", so the sections beside it give the name.
    """
    groups = _codes_by_group(records)
    named = []
    for record in records:
        parent = record.breadcrumb[-1] if record.breadcrumb else ""
        name = re.sub(r"^(?:DIVISION|ARTICLE|PART)\s+[\w.]+[\s:-]+", "", parent, flags=re.IGNORECASE).strip()
        if re.search(r"\bDISTRICT\b", name, re.IGNORECASE) and name.lower() not in record.heading.lower():
            record = replace(record, heading=f"{record.heading.strip()} - {name}")
        elif _group(record) and not re.search(r"\bDISTRICT\b", name, re.IGNORECASE):
            codes = groups[_group(record)]
            if len(codes) == 1 and not _NAMED.search(record.heading):
                record = replace(record, heading=f"{record.heading.strip()} - {next(iter(codes))} District")
        named.append(record)
    if named == records:
        raise ValueError("no section sits directly under a district heading")
    return named


def split_sections(records: list[SectionRecord], target: str) -> list[SectionRecord]:
    """``target`` is one section holding every district ("Sec. 28-35"), or a pattern
    ("6.*") naming sections that each hold one district. Raises if nothing splits."""
    if "*" in target:
        pieces = [p for r in records for p in (split_by_part(r) if fnmatchcase(r.section_ref, target) else [r])]
        if len(pieces) == len(records):
            raise ValueError(f"no section matching {target!r} has a permitted-uses part")
        return pieces
    if target not in {r.section_ref for r in records}:
        raise ValueError(f"no section {target!r}")
    return [p for r in records for p in (split_by_district(r) if r.section_ref == target else [r])]
