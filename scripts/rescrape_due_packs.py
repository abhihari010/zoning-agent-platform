#!/usr/bin/env python3
"""Rescrape the live Municode packs closest to CI's 90-day freshness limit (#266).

For each due pack, oldest first: re-run the Municode scraper from the pack's own
``scrape_provenance`` into a draft tree, then merge the draft back with
``refresh_source_pack.py`` (URL-matched, curation kept, jurisdiction untouched).

Only ``municode`` packs (25 of 33 live) are automated. The other fetchers each
need per-city flags that no manifest records, so those stay manual.

    python scripts/rescrape_due_packs.py [--min-age-days 45] [--max-packs 8] [--summary out.md]
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlparse

REPO_ROOT = Path(__file__).resolve().parents[1]
PACKS = REPO_ROOT / "apps" / "api" / "app" / "data" / "source_packs"
JURISDICTIONS = REPO_ROOT / "apps" / "api" / "app" / "data" / "jurisdictions.json"


def due_packs(min_age_days: int, today: date) -> list[tuple[str, Path, dict]]:
    """(oldest retrieved_at, manifest path, provenance) for due live Municode packs, oldest first."""
    live = {
        j["jurisdiction_id"]
        for j in json.loads(JURISDICTIONS.read_text(encoding="utf-8"))
        if j.get("coverage_status") == "public_supported"
    }
    cutoff = (today - timedelta(days=min_age_days)).isoformat()
    due = []
    for manifest in sorted(PACKS.glob("*/*/manifest.json")):
        if manifest.parent.name not in live:
            continue
        data = json.loads(manifest.read_text(encoding="utf-8"))
        provenance = data.get("scrape_provenance") or {}
        if provenance.get("fetcher") != "municode" or not provenance.get("product_id"):
            continue
        # Only sources with text expire; reference links are re-dated by hand.
        dates = [s["retrieved_at"][:10] for s in data.get("sources", []) if s.get("full_text") and s.get("retrieved_at")]
        if dates and min(dates) <= cutoff:
            due.append((min(dates), manifest, provenance))
    return sorted(due, key=lambda row: row[0])


def scrape_args(manifest: Path, provenance: dict, output_root: Path, max_sections: int | None) -> list[str]:
    # The city slug must be the one in the pack's existing URLs: refresh_source_pack
    # pairs sections by URL, and the fetcher builds every URL from this slug. With a
    # product id, a slug that is not Municode's client name is tolerated.
    state, city_slug = urlparse(provenance["source_home_url"]).path.strip("/").split("/")[:2]
    args = [
        sys.executable, str(REPO_ROOT / "services" / "ingestion" / "scraper" / "run_scrape.py"),
        "--city", city_slug,
        "--state", state.upper(),
        "--jurisdiction-id", manifest.parent.name,
        "--fetcher", "municode",
        "--product-id", str(provenance["product_id"]),
        "--output-root", str(output_root),
    ]
    if provenance.get("code_slug"):
        args += ["--code-slug", provenance["code_slug"]]
    if provenance.get("split_districts"):
        args += ["--split-districts", provenance["split_districts"]]
    if provenance.get("name_districts"):
        args.append("--name-districts")
    if max_sections:
        args += ["--max-sections", str(max_sections)]
    return args


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--min-age-days", type=int, default=45)
    parser.add_argument("--max-packs", type=int, default=8, help="With a weekly run, fewer let packs expire (#529).")
    parser.add_argument("--max-sections", type=int, default=None, help="Smoke test: scrape only N sections, merge nothing.")
    parser.add_argument("--output-root", type=Path, default=REPO_ROOT / ".tmp" / "rescrape_drafts")
    parser.add_argument("--summary", type=Path, default=None, help="Write a markdown summary here (PR body).")
    args = parser.parse_args()

    due = due_packs(args.min_age_days, date.today())
    print(f"{len(due)} live Municode pack(s) have text older than {args.min_age_days} days.")
    lines = []
    for oldest, manifest, provenance in due[: args.max_packs]:
        rel = manifest.parent.relative_to(PACKS).as_posix()
        print(f"--- {rel} (oldest {oldest})", flush=True)
        scraped = subprocess.run(scrape_args(manifest, provenance, args.output_root, args.max_sections))
        if scraped.returncode != 0:
            lines.append(f"| {rel} | {oldest} | **scrape failed** (exit {scraped.returncode}) |")
            continue
        if args.max_sections:
            lines.append(f"| {rel} | {oldest} | smoke scrape ok, not merged |")
            continue
        merged = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "refresh_source_pack.py"), "--drafts", str(args.output_root), rel],
            capture_output=True, text=True,
        )
        print(merged.stdout + merged.stderr)
        result = "refreshed" if merged.returncode == 0 else f"**merge failed** (exit {merged.returncode})"
        gone = [line.split(": ", 1)[1] for line in merged.stdout.splitlines() if line.startswith("  kept_unscraped: ")]
        if gone:
            # Still citable, with their old date: repealed or renamed, so a person has to look.
            result += f"; **{len(gone)} not found in this scrape, remove if repealed:** {', '.join(gone)}"
        lines.append(f"| {rel} | {oldest} | {result} |")

    summary = "| pack | oldest text | result |\n|---|---|---|\n" + "\n".join(lines) if lines else "Nothing due."
    print(summary)
    if args.summary:
        args.summary.write_text(summary + "\n", encoding="utf-8")
    return 1 if any("failed" in line for line in lines) else 0


if __name__ == "__main__":
    sys.exit(main())
