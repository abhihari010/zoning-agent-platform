"""CLI entry point for the WS1 ingestion scraper.

Example::

    python services/ingestion/scraper/run_scrape.py --city "Blacksburg" --state VA

This:
1. Selects a fetcher (Municode by default; ``--fetcher generic_html`` with
   ``--url`` for the fallback).
2. Fetches real ordinance sections, caching raw responses under the pack's
   ``raw/`` directory.
3. Builds a schema-valid ``source-pack/v1`` manifest (one source per section).
4. Writes it to ``<output-root>/{state}/{jurisdiction-id}/manifest.json``.

The default output root is ``.tmp/source_pack_drafts`` so a real scrape never
overwrites the curated ``apps/api/app/data/source_packs`` manifests.  Validate
the result with::

    python scripts/validate_source_packs.py --source-packs-dir <output-root>
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# Allow running as a script (``python services/ingestion/scraper/run_scrape.py``)
# as well as a module (``python -m services.ingestion.scraper.run_scrape``).
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from services.ingestion.scraper.district_split import name_districts, split_sections
    from services.ingestion.scraper.fetchers import (
        AmericanLegalFetcher,
        ECode360Fetcher,
        EncodePlusFetcher,
        FlippingBookFetcher,
        GenericHtmlFetcher,
        MadCapFlareFetcher,
        MunicipalCodeOnlineFetcher,
        MunicodeFetcher,
        PdfFetcher,
    )
    from services.ingestion.scraper.fetchers.base import Fetcher
    from services.ingestion.scraper.http_client import FetchBlockedError
    from services.ingestion.scraper.manifest_builder import build_manifest, slugify
else:  # pragma: no cover - exercised via module execution
    from .district_split import name_districts, split_sections
    from .fetchers import (
        AmericanLegalFetcher,
        ECode360Fetcher,
        EncodePlusFetcher,
        FlippingBookFetcher,
        GenericHtmlFetcher,
        MadCapFlareFetcher,
        MunicipalCodeOnlineFetcher,
        MunicodeFetcher,
        PdfFetcher,
    )
    from .fetchers.base import Fetcher
    from .http_client import FetchBlockedError
    from .manifest_builder import build_manifest, slugify


def default_output_root() -> Path:
    return Path(__file__).resolve().parents[3] / ".tmp" / "source_pack_drafts"


def _pack_dir(output_root: Path, state: str, jurisdiction_id: str) -> Path:
    return output_root / state.lower() / jurisdiction_id


def _build_fetcher(args: argparse.Namespace, *, raw_dir: Path) -> Fetcher:
    if args.fetcher == "municode":
        return MunicodeFetcher(
            cache_dir=raw_dir,
            request_delay=args.delay,
            max_sections=args.max_sections,
            impersonate=None
            if str(args.impersonate).strip().lower() in {"none", "off", ""}
            else args.impersonate,
            product_id=args.product_id,
            code_slug=args.code_slug,
        )
    if args.fetcher == "generic_html":
        if not args.url:
            raise SystemExit("--fetcher generic_html requires at least one --url.")
        return GenericHtmlFetcher(
            args.url,
            cache_dir=raw_dir,
            request_delay=args.delay,
        )
    if args.fetcher == "flippingbook":
        if not args.url or len(args.url) != 1:
            raise SystemExit("--fetcher flippingbook requires exactly one --url (the publication root).")
        return FlippingBookFetcher(
            args.url[0],
            cache_dir=raw_dir,
            request_delay=args.delay,
            max_sections=args.max_sections,
        )
    if args.fetcher == "municipalcodeonline":
        return MunicipalCodeOnlineFetcher(
            cache_dir=raw_dir,
            request_delay=args.delay,
            max_sections=args.max_sections,
            host_slug=args.host_slug,
            chapters=args.chapters or None,
        )
    if args.fetcher == "ecode360":
        impersonate = (
            None
            if str(args.impersonate).strip().lower() in {"none", "off", ""}
            else args.impersonate
        )
        return ECode360Fetcher(
            cache_dir=raw_dir,
            request_delay=args.delay,
            max_sections=args.max_sections,
            code_id=args.code_id,
            impersonate=impersonate,
        )
    if args.fetcher == "amlegal":
        impersonate = (
            None
            if str(args.impersonate).strip().lower() in {"none", "off", ""}
            else args.impersonate
        )
        return AmericanLegalFetcher(
            cache_dir=raw_dir,
            request_delay=args.delay,
            max_sections=args.max_sections,
            client_slug=args.client_slug,
            code_slug=args.code_slug,
            impersonate=impersonate,
        )
    if args.fetcher == "encodeplus":
        impersonate = (
            None
            if str(args.impersonate).strip().lower() in {"none", "off", ""}
            else args.impersonate
        )
        return EncodePlusFetcher(
            cache_dir=raw_dir,
            request_delay=args.delay,
            max_sections=args.max_sections,
            regs_slug=args.regs_slug,
            impersonate=impersonate,
        )
    if args.fetcher == "madcapflare":
        if not args.url or len(args.url) != 1:
            raise SystemExit(
                "--fetcher madcapflare requires exactly one --url "
                "(the TriPane export root, e.g. "
                "https://www.norfolkva.gov/norfolkzoningordinance/)."
            )
        impersonate = (
            None
            if str(args.impersonate).strip().lower() in {"none", "off", ""}
            else args.impersonate
        )
        return MadCapFlareFetcher(
            cache_dir=raw_dir,
            request_delay=args.delay,
            max_sections=args.max_sections,
            site_url=args.url[0],
            impersonate=impersonate,
        )
    if args.fetcher == "pdf":
        if not args.url or len(args.url) != 1:
            raise SystemExit("--fetcher pdf requires exactly one --url (the ordinance PDF).")
        impersonate = (
            None
            if str(args.impersonate).strip().lower() in {"none", "off", ""}
            else args.impersonate
        )
        return PdfFetcher(
            args.url[0],
            cache_dir=raw_dir,
            request_delay=args.delay,
            max_sections=args.max_sections,
            impersonate=impersonate,
        )
    raise SystemExit(f"Unknown fetcher: {args.fetcher}")


def run(args: argparse.Namespace) -> int:
    state = args.state.upper()
    jurisdiction_id = args.jurisdiction_id or f"{slugify(args.city)}-{state.lower()}"
    output_root = args.output_root or default_output_root()
    pack_dir = _pack_dir(output_root, state, jurisdiction_id)
    raw_dir = pack_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)

    fetcher = _build_fetcher(args, raw_dir=raw_dir)

    print(f"[ws1] fetching {args.city}, {state} via {fetcher.name} ...", file=sys.stderr)
    try:
        result = fetcher.fetch(city=args.city, state=state)
    except FetchBlockedError as exc:
        print(f"[ws1] BLOCKED: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - surface a clear message, don't hammer
        print(f"[ws1] fetch failed: {exc}", file=sys.stderr)
        return 1

    if not result.sections:
        print("[ws1] no sections extracted; nothing to write.", file=sys.stderr)
        return 1

    provenance = {**result.provenance, "source_home_url": result.source_home_url}
    if args.split_districts:
        try:
            result.sections = split_sections(result.sections, args.split_districts)
        except ValueError as exc:
            print(f"[ws1] --split-districts: {exc}", file=sys.stderr)
            return 1
        provenance["split_districts"] = args.split_districts
    if args.name_districts:
        try:
            result.sections = name_districts(result.sections)
        except ValueError as exc:
            print(f"[ws1] --name-districts: {exc}", file=sys.stderr)
            return 1
        provenance["name_districts"] = True
    manifest = build_manifest(
        city=args.city,
        state=state,
        records=result.sections,
        jurisdiction_type=args.jurisdiction_type,
        county=args.county,
        jurisdiction_id=args.jurisdiction_id,
        official_source_urls=args.url or None,
        coverage_status=args.coverage_status,
        effective_date=result.effective_date or args.effective_date,
        effective_date_source=(
            None if result.effective_date else "operator_supplied" if args.effective_date else None
        ),
        provenance=provenance,
        county_fips=args.county_fips,
        place_fips=args.place_fips,
        county_name=args.county_name,
    )

    manifest_path = pack_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    print(
        f"[ws1] wrote {len(result.sections)} section source(s) -> {manifest_path}",
        file=sys.stderr,
    )
    if provenance.get("pdf_only_sections"):
        print(f"[ws1] MISSING, published only as a PDF: {provenance['pdf_only_sections']}", file=sys.stderr)
    if provenance.get("unparsed_sections"):
        print(f"[ws1] MISSING, unrecognised section numbers: {provenance['unparsed_sections']}", file=sys.stderr)
    print(
        f"[ws1] validate with: python scripts/validate_source_packs.py "
        f"--source-packs-dir {output_root}",
        file=sys.stderr,
    )
    print(str(manifest_path))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Scrape real zoning ordinance text into a source pack.")
    parser.add_argument("--city", required=True, help='Jurisdiction name, e.g. "Blacksburg".')
    parser.add_argument("--state", required=True, help="Two-letter state code, e.g. VA.")
    parser.add_argument(
        "--fetcher",
        choices=[
            "municode",
            "generic_html",
            "flippingbook",
            "municipalcodeonline",
            "ecode360",
            "amlegal",
            "encodeplus",
            "madcapflare",
            "pdf",
        ],
        default="municode",
        help="Which fetcher to use (default: municode).",
    )
    parser.add_argument(
        "--host-slug",
        default=None,
        help="municipalcodeonline subdomain slug (default: first word of --city).",
    )
    parser.add_argument(
        "--code-id",
        default=None,
        help="eCode360 customer code, e.g. MI2395; "
        "default resolves via /ajax/code/info.",
    )
    parser.add_argument(
        "--client-slug",
        default=None,
        help="amlegal client slug, e.g. plaincity; "
        "default resolves via /api/clients-search.",
    )
    parser.add_argument(
        "--code-slug",
        default=None,
        help="amlegal code slug, e.g. plaincity_oh; "
        "default resolves from the client landing page.",
    )
    parser.add_argument(
        "--regs-slug",
        default=None,
        help="enCodePlus regulation slug, e.g. loudouncounty-va-zo "
        "(the /regs/{slug}/ path segment). Required for --fetcher encodeplus.",
    )
    parser.add_argument(
        "--product-id",
        type=int,
        help="Municode product id (from a pack's scrape_provenance); skips the retired "
        "/ClientContent lookup. Pair with --code-slug for a dedicated zoning product.",
    )
    parser.add_argument(
        "--impersonate",
        default="chrome",
        help="eCode360/amlegal TLS-impersonation profile via curl_cffi "
        "(e.g. chrome, chrome131, safari); 'none' disables (falls back to httpx, "
        "which these Cloudflare-fronted hosts block with HTTP 403). Default: chrome.",
    )
    parser.add_argument(
        "--chapters",
        action="append",
        default=[],
        help="municipalcodeonline chapter node id(s) to fetch, e.g. 10_ZONING "
        "(repeatable). Default: the zoning chapter, found by heading.",
    )
    parser.add_argument(
        "--url",
        action="append",
        default=[],
        help="Official URL(s); required for generic_html, optional override otherwise.",
    )
    parser.add_argument("--county", help="Parent county name (sets parent_jurisdiction_id).")
    parser.add_argument("--jurisdiction-id", help="Override the derived jurisdiction id.")
    parser.add_argument("--jurisdiction-type", default="municipality")
    parser.add_argument(
        "--coverage-status",
        default="source_indexed",
        help="Coverage status for the pack (default: source_indexed).",
    )
    parser.add_argument("--county-fips", default=None, help="3-digit county FIPS code.")
    parser.add_argument("--place-fips", default=None, help="5-digit Census place FIPS code.")
    parser.add_argument("--county-name", default=None, help="County name (sets county_name without deriving parent_jurisdiction_id).")
    parser.add_argument("--delay", type=float, default=1.0, help="Min seconds between requests.")
    parser.add_argument(
        "--effective-date",
        default=None,
        help=(
            "ISO date to use when the source publishes none. On a rescrape, pass the "
            "existing pack's effective_date: a publisher dropping the date does not "
            "mean the ordinance stopped being in effect."
        ),
    )
    parser.add_argument(
        "--split-districts",
        default=None,
        help='Section listing every district\'s uses as prose, e.g. "Sec. 28-35"; '
        "becomes one source per district and subsection. A pattern (\"6.*\") names sections "
        "that each hold one district, split at their numbered parts.",
    )
    parser.add_argument(
        "--name-districts",
        action="store_true",
        help="Append the parent district heading to section titles that lack it, for codes "
        'whose lists are titled only "Permitted uses."',
    )
    parser.add_argument(
        "--max-sections",
        type=int,
        default=None,
        help="Cap the number of sections (useful for smoke tests).",
    )
    parser.add_argument(
        "--output-root",
        type=Path,
        default=None,
        help="Root for draft packs (default: .tmp/source_pack_drafts).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
