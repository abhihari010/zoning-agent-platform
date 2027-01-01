from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.models import SourceChunk, SourceRegistryEntry
from app.source_classifier import classify_source, load_classification_rules


def _resolve_default_docs_path() -> Path:
    here = Path(__file__).resolve()
    if len(here.parents) >= 4:
        return here.parents[3] / "services" / "ingestion" / "documents"
    return here.parent / "data" / "documents"


DEFAULT_INGESTION_DOCS_PATH = _resolve_default_docs_path()


def _resolve_default_source_packs_path() -> Path:
    """Source packs ship *inside* the API package (``app/data/source_packs``).

    Keeping them under ``app/`` means ``COPY app ./app`` carries them into the
    Docker image — the build context is ``apps/api`` (see ``render.yaml``), so
    anything outside it (e.g. the old ``services/ingestion/source_packs``) never
    reaches the container and ``import_source_packs`` silently finds nothing.
    A legacy repo-root location is kept as a fallback for older checkouts.
    """
    in_package = Path(__file__).resolve().parent / "data" / "source_packs"
    if in_package.exists():
        return in_package
    here = Path(__file__).resolve()
    if len(here.parents) >= 4:
        legacy = here.parents[3] / "services" / "ingestion" / "source_packs"
        if legacy.exists():
            return legacy
    return in_package


DEFAULT_SOURCE_PACKS_PATH = _resolve_default_source_packs_path()
SUPPORTED_FILE_SUFFIXES = {".md", ".txt", ".json"}
DEFAULT_CHUNK_MAX_CHARS = 900
MIN_CHUNK_CHARS = 50


class SourcePackManifest:
    def __init__(self, path: Path, payload: dict) -> None:
        self.path = path
        self.payload = payload
        jurisdiction = payload.get("jurisdiction") if isinstance(payload.get("jurisdiction"), dict) else {}
        self.jurisdiction_id = str(
            payload.get("jurisdiction_id") or jurisdiction.get("jurisdiction_id") or ""
        ).strip()
        self.name = str(jurisdiction.get("name") or self.jurisdiction_id).strip()


def _slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _parse_csv_field(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def _extract_excerpt(body: str) -> str:
    normalized = " ".join(body.split())
    return normalized[:500]


def _wrap_line(line: str, max_chars: int) -> list[str]:
    """Greedily word-wrap one line that is itself longer than ``max_chars``."""
    parts: list[str] = []
    current: list[str] = []
    for word in line.split():
        if current and len(" ".join([*current, word])) > max_chars:
            parts.append(" ".join(current))
            current = [word]
        else:
            current.append(word)
    if current:
        parts.append(" ".join(current))
    return parts


def _table_header_by_line(lines: list[str]) -> list[str | None]:
    """Map each table row to the header row that gives its columns meaning.

    A "table line" carries at least two ``|`` delimiters.  The first line of a
    contiguous run of table lines is that run's header; every later line in the
    run maps back to it.  Non-table lines, and the header itself, map to
    ``None``.

    Runs are tracked per band, so an ordinance that repeats its header part-way
    through a long use table (clarksville's ``3.4`` restates the 27-column
    header for each of its use categories) attributes each row to the header
    actually above it rather than to the first header in the section.

    A header can take two lines: a row of column groups ("Residential Districts |
    Commercial Districts") over the row that names each column ("R-1 | ... | C-6").
    When the run's second line has more cells than its first, it is that column
    row and joins the header. Re-seeding only the group row left fairfax and
    nashville chunks with ~30 values under ~5 labels, and the model answered
    "restricted" for districts whose column it could no longer find.

    A line with a single ``|`` inside a run is a category banner spanning the table
    ("Agricultural and Related Uses |" in fairfax): it continues the run rather than
    ending it, or every later band would lose the header naming its columns.

    A later row of nothing but district codes starts a new table of the same width:
    Manassas lists its residential districts, then its commercial ones, with only a
    "TABLE 2 |" line between, and the second table was read by the first one's columns (#515).
    """
    headers: list[str | None] = []
    run_header: str | None = None
    header_open = False  # the run's header may still take its column row
    for line in lines:
        pipes = line.count("|")
        if pipes >= 2:
            # A row at least twice the header's width is a new, wider table that
            # follows without prose between (nashville's 3-column key, then its
            # 35-column use table).
            if run_header is not None and not header_open \
                    and pipes >= 2 * run_header.split("\n")[-1].count("|"):
                run_header = None
            if run_header is not None and not header_open and _is_code_row(line):
                headers.append(None)
                run_header = _seed_line(line)
            elif run_header is None:
                # This line opens the run, so it *is* the header.
                headers.append(None)
                run_header = _seed_line(line)
                header_open = True
            elif header_open and pipes > run_header.count("|"):
                headers.append(None)
                run_header = f"{run_header}\n{_seed_line(line)}"
                header_open = False
            else:
                headers.append(run_header)
                header_open = False
        elif pipes == 1 and run_header is not None:
            headers.append(run_header)
            header_open = False
        else:
            headers.append(None)
            run_header = None
    return headers


# A cell that may sit in a row of district codes: "R-1", "B-3.5", "PMD", "B-2 1" (a footnote).
_CODE_CELL = re.compile(r"[A-Z]{1,4}(?:-[A-Z0-9.]+)*\d*(?:\.\d+)?(?: \d)?")
_NUMBERED_CODE = re.compile(r"[A-Z]+(?:-[A-Z]+)*-?\d")


def _is_code_row(line: str) -> bool:
    """An empty label, then only different district codes, three or more of them numbered.

    The numbers tell "| R-1 | R-2 | PMD |" from marks ("| P | SUP | PC |"), and the empty
    label tells it from a use's footnoted marks (Fairfax's "Hotel or Motel | P1 | P2 | P3 |").
    """
    label, *rest = (cell.strip() for cell in line.split("|"))
    cells = [cell for cell in rest if cell]
    return (
        not label
        and len(set(cells)) == len(cells)
        and sum(bool(_NUMBERED_CODE.match(cell)) for cell in cells) >= 3
        and all(_CODE_CELL.fullmatch(cell) for cell in cells)
    )


def _seed_line(line: str) -> str:
    """A header line as re-seeded into later chunks.

    The first cell titles the row-label column; nashville's holds the whole
    permission key (~150 chars), which pushed its header past the chunk size so
    no chunk got one. Past 60 characters that title is dropped from the copy.
    """
    cells = line.split("|")
    lead = 1 if cells and not cells[0].strip() else 0
    if len(cells) > lead and len(cells[lead].strip()) > 60:
        cells[lead] = " "
    return "|".join(cells)


def _chunk_text(text: str, max_chars: int = DEFAULT_CHUNK_MAX_CHARS) -> list[str]:
    # Line breaks are load-bearing: one row of a use table is one line, and
    # flattening them runs every row into its neighbours, which destroys the
    # use -> district mapping the row encodes.  Collapse spaces within a line,
    # never across lines.
    lines = [" ".join(line.split()) for line in text.split("\n") if line.strip()]
    if not lines:
        return []
    normalized = "\n".join(lines)
    if len(normalized) <= max_chars:
        return [normalized]

    # A use table splits across several chunks, but only the first one contains
    # the header row.  Every later chunk is then a grid of P/CU/blank cells with
    # nothing naming the columns, so the district a cell belongs to is
    # unrecoverable -- the same loss of district attribution the scraper fix
    # addressed, reintroduced at chunk boundaries.  Re-seed each new chunk with
    # the header of the table run it continues.
    headers = _table_header_by_line(lines)

    chunks: list[str] = []
    current = ""
    for line, header in zip(lines, headers):
        for piece in _wrap_line(line, max_chars):
            candidate = f"{current}\n{piece}" if current else piece
            if current and len(candidate) > max_chars:
                chunks.append(current)
                # Seed only when the header still leaves room for the row, so a
                # pathologically wide header cannot starve the chunk. A two-line
                # header that will not fit falls back to its column row.
                seed = next((h for h in (header, (header or "").split("\n")[-1])
                             if h and len(h) + 1 + len(piece) <= max_chars), None)
                current = f"{seed}\n{piece}" if seed else piece
            else:
                current = candidate
    if current:
        chunks.append(current)
    return chunks


def _apply_header_stamp(title: str | None, chunk_text: str) -> str:
    """Prepend a ``[title]`` header stamp to a chunk's text.

    Generic across all jurisdictions: the stamp is derived purely from the
    source's own ``title`` metadata (e.g. ``"Sec. 10-24 - R-1 Residential
    District"``), so the section/district label is embedded alongside the
    numbers in every chunk — including fragments that were split off the middle
    of a long district section and would otherwise contain no district token.

    Skipped when ``title`` is empty or when the chunk already begins with the
    title (avoids double-stamping the first chunk of a section-led source).
    """
    stamp = (title or "").strip()
    if not stamp:
        return chunk_text
    if chunk_text.lstrip().startswith(stamp):
        return chunk_text
    return f"[{stamp}] {chunk_text}"


def _split_markdown_by_sections(text: str) -> list[tuple[str, str]]:
    """Split markdown text on ## and ### headings.

    Returns a list of (section_heading, section_body) tuples.  The text
    before the first heading is returned under the empty heading ``""``.
    """
    # Pattern: heading at start of a line (## or ###, not ####+)
    heading_pattern = re.compile(r"^(#{2,3}\s+.+)$", re.MULTILINE)
    matches = list(heading_pattern.finditer(text))
    if not matches:
        return [("", text)]

    sections: list[tuple[str, str]] = []
    # Text before the first heading
    preamble = text[: matches[0].start()].strip()
    if preamble:
        sections.append(("", preamble))

    for i, match in enumerate(matches):
        heading = match.group(1).lstrip("#").strip()
        body_start = match.end()
        body_end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[body_start:body_end].strip()
        sections.append((heading, body))

    return sections


def build_source_chunks(sources: list[SourceRegistryEntry]) -> list[SourceChunk]:
    chunks: list[SourceChunk] = []

    for source in sorted(sources, key=lambda item: item.source_id):
        raw_text = source.full_text or source.excerpt
        # Keep line breaks: chunking is line-aware because one use-table row is
        # one line.  Collapsing them here (the previous " ".join(split())) fed
        # _chunk_text a single line, which silently disabled both its row
        # handling and the header re-seeding below for every non-markdown
        # source -- i.e. for every scraped source pack.  The hash is taken over
        # the same text we chunk so that changing this actually marks existing
        # chunks stale; hashing the flattened form would leave them looking
        # current forever.
        source_text = "\n".join(
            " ".join(line.split()) for line in raw_text.split("\n") if line.strip()
        )
        source_text_hash = hashlib.sha256(source_text.encode("utf-8")).hexdigest()
        source_version = source.source_version or source_text_hash[:16]

        # Use section-aware splitting only when the source was imported from a .md file.
        # This preserves heading structure without breaking sources created programmatically
        # that happen to have a zoning_ordinance source_type.
        imported_from: str = source.metadata.get("imported_from", "")
        is_markdown = imported_from.lower().endswith(".md")

        enriched_metadata = _source_chunk_metadata(source)

        # Build (section_ref, chunk_text) pairs
        section_chunks: list[tuple[str, str]] = []
        if is_markdown and raw_text:
            for heading, body in _split_markdown_by_sections(raw_text):
                section_ref = heading or source.section_ref
                for part in _chunk_text(body):
                    section_chunks.append((section_ref, part))
        else:
            for part in _chunk_text(source_text):
                section_chunks.append((source.section_ref, part))

        non_empty_section_chunks = [
            (section_ref, chunk_text)
            for section_ref, chunk_text in section_chunks
            if chunk_text.strip()
        ]
        useful_section_chunks = [
            (section_ref, chunk_text)
            for section_ref, chunk_text in non_empty_section_chunks
            if len(chunk_text.strip()) >= MIN_CHUNK_CHARS
        ]
        selected_section_chunks = useful_section_chunks
        if not selected_section_chunks and len(non_empty_section_chunks) == 1:
            # Preserve a single short source so existing manually entered source
            # records do not disappear from the index entirely.
            selected_section_chunks = non_empty_section_chunks

        chunk_index = 0
        for section_ref, chunk_text in selected_section_chunks:
            # Header-stamp every chunk with the source's own title so the
            # section/district label co-occurs with number-bearing text even
            # when a long district section is split mid-list (the number-bearing
            # fragment otherwise carries no district token and bleeds across
            # districts at retrieval time). Derived generically from
            # ``source.title`` — no per-city/section logic. Skip when the chunk
            # already starts with the title to avoid double-stamping the first
            # chunk of a section-led source.
            chunk_text = _apply_header_stamp(source.title, chunk_text)

            stable_key = f"{source.source_id}|{section_ref}|{chunk_index}|{source_text_hash[:16]}"
            digest = hashlib.sha256(stable_key.encode("utf-8")).hexdigest()[:16]
            chunks.append(
                SourceChunk(
                    chunk_id=f"{source.source_id}:chunk:{chunk_index}:{source_text_hash[:12]}:{digest[:8]}",
                    source_id=source.source_id,
                    title=source.title,
                    chunk_text=chunk_text,
                    chunk_index=chunk_index,
                    source_text_hash=source_text_hash,
                    section_ref=section_ref,
                    jurisdiction_id=source.jurisdiction_id,
                    url=source.url,
                    effective_date=source.effective_date,
                    districts=source.districts,
                    uses=source.uses,
                    source_type=source.source_type,
                    retrieved_at=source.retrieved_at,
                    source_version=source_version,
                    token_count=len(chunk_text.split()),
                    metadata={
                        **enriched_metadata,
                        "source_version": source_version,
                        "content_hash": source_text_hash,
                    },
                )
            )
            chunk_index += 1

    return chunks



def _parse_text_document(path: Path) -> SourceRegistryEntry:
    raw = path.read_text(encoding="utf-8")
    lines = raw.splitlines()
    metadata: dict[str, str] = {}
    body_lines: list[str] = []
    in_metadata = True

    for line in lines:
        if in_metadata and ":" in line:
            key, value = line.split(":", 1)
            key_normalized = key.strip().lower()
            if key_normalized in {
                "source_id",
                "title",
                "section_ref",
                "jurisdiction_id",
                "url",
                "effective_date",
                "source_type",
                "retrieved_at",
                "source_version",
                "districts",
                "uses",
            }:
                metadata[key_normalized] = value.strip()
                continue

        if line.strip() == "" and in_metadata:
            in_metadata = False
            continue

        in_metadata = False
        body_lines.append(line)

    title = metadata.get("title")
    if not title:
        for line in lines:
            stripped = line.strip()
            if stripped.startswith("#"):
                title = stripped.lstrip("#").strip()
                break
        if not title:
            title = path.stem.replace("-", " ").replace("_", " ").title()

    body = "\n".join(body_lines).strip()
    normalized_body = " ".join((body or title or path.stem).split())
    content_hash = hashlib.sha256(normalized_body.encode("utf-8")).hexdigest()
    retrieved_at = metadata.get("retrieved_at") or datetime.now(timezone.utc).isoformat()
    section_ref = metadata.get("section_ref") or "Document excerpt"
    excerpt = _extract_excerpt(body or title)

    return SourceRegistryEntry(
        source_id=metadata.get("source_id") or _slugify(path.stem),
        title=title,
        excerpt=excerpt,
        section_ref=section_ref,
        jurisdiction_id=metadata.get("jurisdiction_id"),
        url=metadata.get("url"),
        effective_date=metadata.get("effective_date"),
        districts=_parse_csv_field(metadata.get("districts", "general")) or ["general"],
        uses=_parse_csv_field(metadata.get("uses", "general")) or ["general"],
        source_type=metadata.get("source_type") or "zoning_ordinance",
        retrieved_at=retrieved_at,
        source_version=metadata.get("source_version") or content_hash[:16],
        content_hash=content_hash,
        full_text=body or title,
        metadata={"imported_from": str(path.name)},
    )


def _parse_json_document(path: Path) -> list[SourceRegistryEntry]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(payload, list):
        return [SourceRegistryEntry.model_validate(_normalize_json_source_payload(item)) for item in payload]
    if isinstance(payload, dict):
        return [SourceRegistryEntry.model_validate(_normalize_json_source_payload(payload))]
    raise ValueError(f"Unsupported JSON structure in {path}")


def _normalize_json_source_payload(payload: dict) -> dict:
    normalized = dict(payload)
    if not normalized.get("excerpt") and normalized.get("full_text"):
        normalized["excerpt"] = _extract_excerpt(str(normalized["full_text"]))
    return normalized


def parse_source_file(path: Path) -> list[SourceRegistryEntry]:
    if path.suffix.lower() not in SUPPORTED_FILE_SUFFIXES:
        return []
    if path.suffix.lower() == ".json":
        return _parse_json_document(path)
    return [_parse_text_document(path)]


def import_source_documents(directory: str | Path | None = None) -> list[SourceRegistryEntry]:
    base_path = Path(directory) if directory else DEFAULT_INGESTION_DOCS_PATH
    if not base_path.exists():
        raise FileNotFoundError(f"Ingestion directory not found: {base_path}")
    if not base_path.is_dir():
        raise ValueError(f"Ingestion path must be a directory: {base_path}")

    entries: dict[str, SourceRegistryEntry] = {}
    for path in sorted(base_path.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in SUPPORTED_FILE_SUFFIXES:
            continue
        for entry in parse_source_file(path):
            entries[entry.source_id] = entry
    return list(entries.values())


def list_source_packs(directory: str | Path | None = None) -> list[SourcePackManifest]:
    base_path = Path(directory) if directory else DEFAULT_SOURCE_PACKS_PATH
    if not base_path.exists():
        return []
    if not base_path.is_dir():
        raise ValueError(f"Source pack path must be a directory: {base_path}")

    packs: list[SourcePackManifest] = []
    for manifest_path in sorted(base_path.rglob("manifest.json")):
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError(f"Source pack manifest must be an object: {manifest_path}")
        packs.append(SourcePackManifest(manifest_path, payload))
    return packs


def import_source_packs(directory: str | Path | None = None) -> list[SourceRegistryEntry]:
    entries: dict[str, SourceRegistryEntry] = {}
    for pack in list_source_packs(directory):
        for entry in _sources_from_pack(pack):
            entries[entry.source_id] = entry
    return list(entries.values())


def _sources_from_pack(pack: SourcePackManifest) -> list[SourceRegistryEntry]:
    sources_payload = pack.payload.get("sources")
    if not isinstance(sources_payload, list):
        raise ValueError(f"Source pack is missing a sources list: {pack.path}")
    if not pack.jurisdiction_id:
        raise ValueError(f"Source pack is missing jurisdiction_id: {pack.path}")

    entries: list[SourceRegistryEntry] = []
    classification_rules = load_classification_rules(pack.path)
    for raw_source in sources_payload:
        if not isinstance(raw_source, dict):
            raise ValueError(f"Source pack source must be an object: {pack.path}")
        source = dict(raw_source)
        source.setdefault("jurisdiction_id", pack.jurisdiction_id)
        metadata = source.get("metadata") if isinstance(source.get("metadata"), dict) else {}
        curated_fallback = bool(metadata.get("curated_local_fallback"))
        missing = [
            key
            for key in ["source_id", "title", "section_ref", "jurisdiction_id", "url", "effective_date"]
            if not str(source.get(key) or "").strip()
        ]
        if missing and not curated_fallback:
            raise ValueError(
                f"Source pack {pack.path} source is missing required fields: {', '.join(missing)}"
            )
        source.setdefault("retrieved_at", datetime.now(timezone.utc).date().isoformat())
        source["metadata"] = {
            **_source_pack_jurisdiction_metadata(pack, source),
            **metadata,
            "source_pack": pack.jurisdiction_id,
            "source_pack_manifest": str(pack.path),
        }
        entry = SourceRegistryEntry.model_validate(source)
        if classification_rules:
            classified_districts, classified_uses = classify_source(entry, classification_rules)
            updates: dict[str, Any] = {}
            if entry.districts == ["unknown"]:
                updates["districts"] = classified_districts
            if entry.uses == ["general"]:
                updates["uses"] = classified_uses
            if updates:
                entry = entry.model_copy(update=updates)
        entries.append(entry)
    return entries


def _source_chunk_metadata(source: SourceRegistryEntry) -> dict[str, Any]:
    metadata: dict[str, Any] = {}
    metadata.update(_metadata_from_registered_jurisdiction(source.jurisdiction_id))
    metadata.update(source.metadata)
    if not metadata.get("state") and source.jurisdiction_id == "*":
        applies_to_states = metadata.get("applies_to_states")
        if isinstance(applies_to_states, list) and len(applies_to_states) == 1:
            metadata["state"] = str(applies_to_states[0])
    metadata.setdefault("jurisdiction_scope", "global" if source.jurisdiction_id == "*" else "local")
    metadata.setdefault("coverage_status", "")
    metadata.setdefault("state", "")
    metadata.setdefault("county", "")
    metadata.setdefault("municipality", "")
    return metadata


def _metadata_from_registered_jurisdiction(jurisdiction_id: str | None) -> dict[str, str]:
    if not jurisdiction_id or jurisdiction_id == "*":
        return {}
    try:
        from app.jurisdictions import load_jurisdictions
    except Exception:
        return {}

    for jurisdiction in load_jurisdictions():
        if jurisdiction.jurisdiction_id == jurisdiction_id:
            return {
                "jurisdiction_scope": "local",
                "state": jurisdiction.state or "",
                "county": next(iter(jurisdiction.county_names), ""),
                "municipality": next(iter(jurisdiction.locality_names), ""),
                "coverage_status": jurisdiction.coverage_status,
            }
    return {}


def _source_pack_jurisdiction_metadata(pack: SourcePackManifest, source: dict) -> dict[str, Any]:
    jurisdiction = pack.payload.get("jurisdiction") if isinstance(pack.payload.get("jurisdiction"), dict) else {}
    metadata: dict[str, Any] = {
        "coverage_status": str(jurisdiction.get("coverage_status") or ""),
        "state": str(jurisdiction.get("state") or ""),
        "county": str(jurisdiction.get("county") or jurisdiction.get("county_name") or ""),
        "municipality": str(jurisdiction.get("locality") or jurisdiction.get("name") or ""),
    }
    jurisdiction_id = str(source.get("jurisdiction_id") or pack.jurisdiction_id)
    if jurisdiction_id == "*":
        metadata["jurisdiction_scope"] = "global"
    elif jurisdiction_id != pack.jurisdiction_id:
        metadata["jurisdiction_scope"] = "parent"
    else:
        metadata["jurisdiction_scope"] = "local"
    return {key: value for key, value in metadata.items() if value != ""}
