#!/usr/bin/env python3
"""Scrape the next uncovered city in ``new_city_queue.json`` into a draft (#272).

Run daily by ``local_daily_new_city.ps1``. Tries queue entries in order --
skipping cities already in ``jurisdictions.json`` or already in the ledger --
until one scrapes and validates or ``--attempts`` runs out. Every attempt is
appended to the ledger, so a city is never tried twice (delete its line to
retry). A good draft gets a "New city scraped" issue: the hand-off for the GIS,
district mapping and labelled eval dataset that a human/Claude session adds. A
run where every attempt fails gets an issue too, naming each reason.

Stops at drafts, like ``batch_scrape.py``: never promotes, commits or reindexes.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from batch_scrape import SCRAPE_OK, run_batch  # noqa: E402

QUEUE = ROOT / "scripts" / "new_city_queue.json"
JURISDICTIONS = ROOT / "apps" / "api" / "app" / "data" / "jurisdictions.json"


def pending(queue: list[dict], covered: set[str], tried: set[str]) -> list[dict]:
    return [e for e in queue if e["jurisdiction_id"] not in covered | tried]


def looks_like_zoning(manifest: Path) -> bool:
    """A Municode code with no zoning chapter still yields a draft (Chesterfield's
    is "Chapter 19 - RESERVED", so the fetcher took the Charter's "Planning and
    Zoning"). Every live pack has 360k+ characters and "district" in 12%+ of its
    sections (section counts vary too much: Franklin is 25 long ones). California codes
    say "zone" where Virginia's say "district" (San Diego, #461)."""
    texts = [s.get("full_text") or "" for s in json.loads(manifest.read_text(encoding="utf-8"))["sources"]]
    return sum(map(len, texts)) >= 150_000 and sum(bool(re.search(r"district|\bzones?\b", t.lower())) for t in texts) >= 0.1 * len(texts)


def missing_sections(manifest: Path) -> str:
    """Why a draft lacks sections, or "": published only as a PDF (#286: all of Chattanooga's
    downtown code), or numbered in a style the scraper can't parse (#366)."""
    provenance = json.loads(manifest.read_text(encoding="utf-8")).get("scrape_provenance") or {}
    reasons = {"pdf_only_sections": "Published only as a PDF", "unparsed_sections": "Unrecognised section numbers"}
    return " ".join(
        f"{why}, so {len(provenance[key])} not scraped: {'; '.join(provenance[key])}."
        for key, why in reasons.items() if provenance.get(key)
    )


def covered_ids() -> set[str]:
    data = json.loads(JURISDICTIONS.read_text(encoding="utf-8"))
    items = data["jurisdictions"] if isinstance(data, dict) else data
    return {item["jurisdiction_id"] for item in items}


def notify(title: str, body: str) -> None:
    """Open the issue as github-actions[bot]: GitHub doesn't notify you of your own."""
    subprocess.run(
        ["gh", "workflow", "run", "notify-owner.yml", "--repo", "abhihari010/zoning-agent-platform",
         "-f", f"title={title}", "-f", f"body={body}"],
        check=True,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--attempts", type=int, default=3, help="max cities to try this run")
    parser.add_argument("--output-root", type=Path, default=ROOT / ".tmp" / "new_city_drafts")
    parser.add_argument("--ledger", type=Path, default=ROOT / ".tmp" / "new_city_ledger.jsonl")
    parser.add_argument("--no-issue", action="store_true", help="don't open a GitHub issue")
    args = parser.parse_args(argv)

    tried = set()
    if args.ledger.exists():
        tried = {json.loads(line)["jurisdiction_id"] for line in args.ledger.read_text(encoding="utf-8").splitlines() if line}
    todo = pending(json.loads(QUEUE.read_text(encoding="utf-8")), covered_ids(), tried)
    if not todo:
        print("Queue exhausted: every city is covered or already tried.")
        return 0

    args.ledger.parent.mkdir(parents=True, exist_ok=True)
    failures = []
    for entry in todo[: args.attempts]:
        result = run_batch([entry], output_root=args.output_root).cities[0]
        ok = result.status == SCRAPE_OK and result.validation_ok
        if ok and not looks_like_zoning(Path(result.output_path)):
            ok, result.status = False, "not_zoning"
        if ok and (missing := missing_sections(Path(result.output_path))):
            ok, result.status = False, "incomplete"
            result.error_detail = missing
        with args.ledger.open("a", encoding="utf-8") as ledger:
            ledger.write(json.dumps({
                "date": date.today().isoformat(), "jurisdiction_id": result.jurisdiction_id,
                "status": result.status, "validation_ok": result.validation_ok,
                "sections": result.section_count, "detail": result.error_detail[:300],
            }) + "\n")
        print(f"{result.jurisdiction_id}: {result.status}, {result.section_count} sections, "
              f"validation {'ok' if result.validation_ok else 'FAILED'} {result.error_detail[:200]}")
        if not ok:
            failures.append(f"- **{entry['city']}, {entry['state']}**: {result.status}. {result.error_detail[:300]}")
            continue
        if not args.no_issue:
            body = (
                f"The daily new-city job scraped **{entry['city']}, {entry['state']}**: "
                f"{result.section_count} sections, validation passed "
                f"({result.validation_warnings} warnings).\n\nDraft: `{result.output_path}` (local to the owner's machine).\n\n"
                "An unattended session now follows `docs/runbooks/add-a-city.md` to finish it. A second issue "
                "reports how that went; if none arrives within 6 hours, the computer was turned off or slept."
            )
            if failures:
                body += "\n\nTried first, and not usable:\n" + "\n".join(failures)
            notify(f"New city scraped: {entry['city']}, {entry['state']}", body)
        return 0
    print("No city scraped cleanly this run; the next run moves on down the queue.")
    if not args.no_issue:
        notify(
            f"New-city scrape failed: {', '.join(e['city'] for e in todo[: args.attempts])}",
            "No city scraped cleanly today. Nothing to do unless you want one retried (delete its line in "
            "`.tmp/new_city_ledger.jsonl`); tomorrow's run moves on down the queue.\n\n" + "\n".join(failures),
        )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
