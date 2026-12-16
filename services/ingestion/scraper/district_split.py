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
