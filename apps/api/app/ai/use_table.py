"""Read a use table's column for the parcel's district, so the model needn't count pipes (#293)."""
from __future__ import annotations

import re

# Status marks, never districts: the parent of "SC-1" is not the mark "SC".
_MARKS = {"SC", "SE", "SZ", "SP", "SU", "CU"}


def fold(code: str) -> str:
    """Fold separators so a GIS ``R1`` matches an ordinance ``R-1``, but not ``RM1``."""
    return "".join(ch for ch in code.upper() if ch.isalnum())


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


def resolve_use_column(excerpt: str, code: str | None) -> str:
    """Append ``[C-N = P]`` to each row under a header naming the parcel's district.

    The table itself is left alone. A row is skipped when its cell count differs from
    the header's (a merged cell would shift the columns), when the columns under a
    merged header naming the district disagree, or when no district has a mark
    (a heading, or marks lost in extraction), and the whole table when the district
    heads two columns or the code is one character ("C" is also a mark).
    """
    if not code or len(fold(code)) < 2:
        return excerpt
    lines = excerpt.split("\n")
    rows = [[cell.strip() for cell in line.split("|")] for line in lines]
    for name in column_names(code):
        columns, districts, width, found = [], [], 0, False
        out = []
        for i, (line, cells) in enumerate(zip(lines, rows)):
            folded = [fold(cell) for cell in cells]
            if len(cells) > 3 and name in folded[1:]:
                # A header, possibly of a later band; a repeated column can't be resolved.
                columns = [folded.index(name, 1)] if folded.count(name) == 1 else []
                districts = [k for k, c in enumerate(cells) if c and c == c.upper() and "USE" not in c] or [*columns, 1][:1]
                width, found = len(cells), True
            elif (merged := _merged_columns(rows, i, name))[0]:
                columns, width = merged
                districts, found = [k for k, c in enumerate(cells) if c and c == c.upper() and "USE" not in c], True
            elif _is_header(folded):
                columns = []
            elif columns and len(cells) == width and any(cells[: districts[0]]) and any(cells[k] for k in districts):
                values = {re.sub(r"\s+", " ", cells[k]) or "blank" for k in columns}
                if len(values) == 1:
                    line = f"{line.rstrip()} [{code} = {values.pop()}]"
            out.append(line)
        if found:
            return "\n".join(out)
    return excerpt
