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


def resolve_use_column(excerpt: str, code: str | None) -> str:
    """Append ``[C-N = P]`` to each row under a header naming the parcel's district.

    The table itself is left alone. A row is skipped when its cell count differs from
    the header's (a merged cell would shift the columns) or when no district has a mark
    (a heading, or marks lost in extraction), and the whole table when the district
    heads two columns or the code is one character ("C" is also a mark).
    """
    if not code or len(fold(code)) < 2:
        return excerpt
    lines = excerpt.split("\n")
    rows = [[cell.strip() for cell in line.split("|")] for line in lines]
    for name in column_names(code):
        column, districts, width, found = None, [], 0, False
        out = []
        for line, cells in zip(lines, rows):
            folded = [fold(cell) for cell in cells]
            if len(cells) > 3 and name in folded[1:]:
                # A header, possibly of a later band; a repeated column can't be resolved.
                column = folded.index(name, 1) if folded.count(name) == 1 else None
                districts = [i for i, c in enumerate(cells) if c and c == c.upper() and "USE" not in c] or [column or 1]
                width, found = len(cells), True
            elif _is_header(folded):
                column = None
            elif column is not None and len(cells) == width and any(cells[: districts[0]]) and any(cells[i] for i in districts):
                value = re.sub(r"\s+", " ", cells[column]) or "blank"
                line = f"{line.rstrip()} [{code} = {value}]"
            out.append(line)
        if found:
            return "\n".join(out)
    return excerpt
