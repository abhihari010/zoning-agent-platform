"""Read a use table's column for the parcel's district, so the model needn't count pipes (#293)."""
from __future__ import annotations

import re

# Status marks, never districts: the parent of "SC-1" is not the mark "SC".
_MARKS = {"SC", "SE", "SZ", "SP", "SU", "CU", "CUP", "SUP"}
_WORD = re.compile(r"[a-z]{3}")
_FOOTNOTE = re.compile(r"\s*\(\d+\)\s*$|(?<=\d)\s+\d\s*$")


def fold(code: str) -> str:
    """Fold separators so a GIS ``R1`` matches an ordinance ``R-1``, but not ``RM1``.

    A header's footnote is not part of its code: Mt. Juliet prints ``RM-8(1)`` (#385),
    Manassas ``B-2 1``.
    """
    return "".join(ch for ch in _FOOTNOTE.sub("", code).upper() if ch.isalnum())


def column_names(code: str) -> list[str]:
    """The folded headers that can serve ``code``, best first: itself, then its parent.

    A column can cover a family: Chattanooga's U-IX serves U-IX-3 (the number is the
    height limit). Short parents are ignored -- "P-1" would match every P mark.
    """
    parent = fold(code.rpartition("-")[0])
    return [fold(code), *([parent] if len(parent) >= 2 and parent not in _MARKS else [])]


def _is_header(folded: list[str]) -> bool:
    """A row of distinct names and no status marks. Manassas lists R-1..R-7 in one band
    and B-1..I-2 in the next; the first band's columns mean nothing in the second."""
    names = [cell for cell in folded[1:] if cell]
    return len(names) >= 3 and len(set(names)) == len(names) and all(len(n) > 1 and n not in _MARKS for n in names)


_CODE = re.compile(r"[A-Z]{1,4}-?\d+[A-Z]?")


def _merged_columns(rows: list[list[str]], i: int, name: str) -> tuple[list[int], int]:
    """(columns, row width) under a merged "MU-4, MU-5" header cell naming ``name`` (#304).

    The cells the header is short of belong to its one merged cell. Which of them is
    whose is not knowable here, so the caller reads a row only when they all agree.
    """
    merged = [k for k, cell in enumerate(rows[i]) if "," in cell and all(_CODE.fullmatch(p.strip()) for p in cell.split(","))]
    # Two plain codes beside it make the row a header, not a cell that mentions districts.
    if len(merged) != 1 or sum(bool(_CODE.fullmatch(cell)) for cell in rows[i]) < 2 or name not in {fold(part) for part in rows[i][merged[0]].split(",")}:
        return [], 0
    width = next((len(row) for row in rows[i + 1 : i + 4] if len(row) > 3), 0)
    if width <= len(rows[i]):
        return [], 0
    return list(range(merged[0], merged[0] + width - len(rows[i]) + 1)), width


_LISTED = re.compile(r"([A-Z]{1,4})(\d+(?:\.\d+)?)?([a-z]?(?:-[A-Z]+)*)")
_NAMED = re.compile(r"([A-Z]{1,3}-?\d+) [A-Z]{2}")
# What stands in a district's cell: "", "P", "P/C", "PC***", "P 3". Never a section number or words.
_MARK_CELL = re.compile(r"(?:[A-Z]{1,3}(?:/[A-Z]{1,3})*)?[\s*\d]{0,4}")
_SECTION = re.compile(r"\d+(?:\.\w+){2}")


def _spelled_out(cell: str) -> list[tuple[re.Match, re.Match]]:
    """The code ranges a header cell spells out: "R80 through R6-A", "RN1 and RN2" (Nashville)."""
    ranges = []
    for part in re.split(r",\s*(?:and\s+)?|\s+and\s+", cell.strip(" *")):
        ends = [_LISTED.fullmatch(end) for end in part.split(" through ")]
        if len(ends) > 2 or not all(ends):
            return []
        ranges.append((ends[0], ends[-1]))
    return ranges


def _covers(cell: str, code: str) -> bool:
    wanted = _LISTED.fullmatch(code)
    for low, high in _spelled_out(cell):
        if fold(code) in (fold(low.group()), fold(high.group())):
            return True
        if low is not high and wanted and wanted[2] and low[2] and high[2] and wanted[1] == low[1] == high[1]:
            # The range's last name carries every suffix it covers: "RM2 through RM20-A-NS".
            suffixes = set(high[3].split("-"))
            if min(float(low[2]), float(high[2])) <= float(wanted[2]) <= max(float(low[2]), float(high[2])):
                return set(wanted[3].split("-")) <= suffixes | {""}
    return False


def _worded_columns(cells: list[str], code: str) -> tuple[list[int], list[int]]:
    """(the code's columns, every district's column) in a header that words its codes."""
    named = [k for k, cell in enumerate(cells) if _NAMED.match(cell)]
    if len(named) >= 3:  # Newport News: "R1 SINGLE-FAMILY"
        return [k for k in named if fold(_NAMED.match(cells[k])[1]) == fold(code)], named
    listed = [k for k, cell in enumerate(cells) if _spelled_out(cell)]
    if sum(" through " in cells[k] for k in listed) >= 2:
        return [k for k in listed if _covers(cells[k], code)], listed
    return [], []


def _label_shift(cells: list[str], width: int, first: int) -> int | None:
    """How far right of the header's columns this row's columns sit, or None if unknowable.

    Extra cells are only outline numbers when the use's name is right beside the first
    district and only marks follow it; anywhere else (an extra "Standards" cell, a merged
    header, Nashville's second header row) they shift marks.
    """
    shift = len(cells) - width
    if shift == 0:
        return 0 if any(cells[:first]) else None
    if shift < 0 or not _WORD.search(cells[first + shift - 1]) or any(map(_WORD.search, cells[first + shift :])):
        return None
    return shift


def _district_cells(cells: list[str]) -> list[int]:
    """The header cells that can be districts: capitals, but not "USE" or "PERFORMANCE STANDARDS".

    The first cell is a label, unless it is a number or a code: then this is a data row that
    names a district ("M-1 | Light Industrial | L-I"), and counting its first cell keeps the
    rows below from being read by it.
    """
    return [
        k
        for k, c in enumerate(cells)
        if (k or re.search(r"[\d-]", c)) and c and c == c.upper() and "USE" not in c and "STANDARD" not in c
    ]


def _worded_after(cells: list[str], districts: list[int]) -> bool:
    """A heading such as "References" stands right of the districts."""
    return any(_WORD.search(cell.lower()) for cell in cells[districts[-1] + 1 :])


def _bare_header(rows: list[list[str]], i: int) -> bool:
    """Loudoun County's header holds only districts; its rows put three cells before them."""
    return bool(rows[i][0]) and any(
        len(row) == len(rows[i]) + 3 and row[0].isdigit() and _WORD.search(row[1]) for row in rows[i + 1 : i + 8]
    )


def _row_shift(cells: list[str], width: int, districts: list[int], tail: bool) -> int | None:
    first, last = districts[0], districts[-1]
    extra = len(cells) - width
    if first == 0:
        # "2 | Dwelling, Live/Work | 4.02.03 | P | ...": number, name, standard, then the marks.
        marks = cells[extra:]
        ok = extra == 3 and _WORD.search(cells[1]) and (not cells[2] or re.match(r"\d+\.\d", cells[2]))
        return extra if ok and all(_MARK_CELL.fullmatch(cell) for cell in marks) else None
    if tail and extra == 1 and _WORD.search(cells[first - 1].lower()) and all(_MARK_CELL.fullmatch(cell) for cell in cells[first : last + 1]):
        # The last heading covers two cells, right of the marks: Norfolk's "Performance
        # standards", Newport News's "References". A mark out there means something else moved.
        if not any(cell and _MARK_CELL.fullmatch(cell) and not cell.isdigit() for cell in cells[last + 1 :]):
            return 0
    return _label_shift(cells, width, first)


def resolve_use_column(excerpt: str, code: str | None) -> str:
    """Append ``[C-N = P]`` to each row under a header naming the parcel's district.

    The other districts' marks are dropped from that row: with all 18 of Fauquier County's
    in view the model counted columns anyway, and read SP as P about half the time (#413).
    A merged header's rows keep theirs. A row is skipped when its cell count differs from
    the header's (a merged cell would shift the columns), unless the extra cells are
    all to the left of its label (Mt. Juliet's "| | 1. | Duplex dwelling |" under a
    one-cell "Uses" heading, #385), when the columns under a
    merged or repeated header naming the district disagree, or when no district has a mark
    (a heading, or marks lost in extraction), and the whole table when the code is one character that is also a mark ("C").
    A one-letter code is safe when its header is the only such cell (Chesterfield's "A", #396).
    """
    if not code or not fold(code):
        return excerpt
    lines = excerpt.split("\n")
    rows = [[cell.strip() for cell in line.split("|")] for line in lines]
    if len(fold(code)) < 2:
        holders = [cells for cells in rows for cell in cells if fold(cell) == fold(code)]
        # The row must also name three longer codes, or a lone "C" mark would pass for a header.
        if len(holders) != 1 or sum(len(fold(cell)) > 1 for cell in holders[0][1:]) < 3:
            return excerpt
    for name in column_names(code):
        columns, districts, width, found, tail = [], [], 0, False, False
        out = []
        for i, (line, cells) in enumerate(zip(lines, rows)):
            folded = [fold(cell) for cell in cells]
            bare = len(cells) > 3 and _bare_header(rows, i)
            if len(cells) > 3 and name in folded[0 if bare else 1 :]:
                # A header, possibly of a later band. Chesapeake repeats its codes under Rural,
                # Suburban and Urban: a row is read only when every one of them agrees.
                columns = [k for k, cell in enumerate(folded) if cell == name and (k or bare)]
                districts = _district_cells(cells) or [*columns, 1][:1]
                width, found = len(cells), True
                if bare:
                    districts = [k for k, c in enumerate(cells) if c]
                tail = _worded_after(cells, districts)
            elif name == fold(code) and (worded := _worded_columns(cells, code))[1]:
                columns, districts = worded
                width, found = len(cells), found or bool(columns)
                tail = _worded_after(cells, districts)
            elif (merged := _merged_columns(rows, i, name))[0]:
                columns, width = merged
                districts, found = _district_cells(cells), True
            # A section number marks a row: Norfolk's "Cemetery | P/C | 4.2.3.C(2)(c)".
            elif _is_header(folded) and not any(map(_SECTION.match, cells[1:])):
                columns = []
            elif columns and (shift := _row_shift(cells, width, districts, tail)) is not None and any(cells[k + shift] for k in districts):
                values = {re.sub(r"\s+", " ", cells[k + shift]) or "blank" for k in columns}
                if len(values) == 1:
                    if len(columns) == 1:
                        marks = {k + shift for k in districts}
                        line = "|".join(part for k, part in enumerate(line.split("|")) if k not in marks)
                    line = f"{line.rstrip()} [{code} = {values.pop()}]"
            out.append(line)
        if found:
            return "\n".join(out)
    return excerpt
